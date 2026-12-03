"""Safe parallelism, computed rather than guessed (README sections 9.2, 10).

This is the last build step on purpose. Every input it needs was recorded by an
earlier one - the graph's dependencies and conflicts, each provider's concurrency
cap, measured provisioning cost, the global breaker - and computing any part of the
answer earlier would have meant deciding it in pieces, in the places that recorded
the inputs, where the trade-offs between them are invisible.

The goal is **safe** parallelism, not maximum parallelism (section 10). Four agents
on one account hit the same wall four times faster, and two agents editing one file
lose one of the two changes. So the frontier is the intersection of five limits:

    dependencies      a task whose predecessors are unfinished is not READY
    file conflicts    two tasks that could write the same path must serialize
    provider capacity per *account*, because that is where quota lives (10.2)
    machine limits    a cap on how many worktrees are active at once
    the breaker       a systemic failure halts everything (18.1)

Two things this deliberately does not do:

**It does not decide orderings.** Where two tasks conflict, one is deferred and the
plan says which and why - it does not invent a dependency edge. Orienting a conflict
is a judgement about risk and size that belongs to a person (section 9.2), and
`pegasus graph resolve` is where it is made.

**It does not run agents in-process.** `execute` launches each slot as its own
`pegasus run`, because that is what the architecture already is: state lives in
SQLite, each run is a separate process with its own worktree and its own
connection. Threading agents inside one process would share a connection and a
signal handler between four supervised subprocess trees, which is how a stuck agent
takes the orchestrator with it.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import obslog, proc
from .budget import scheduling_halted
from .db.store import Store
from .enums import EdgeKind, RunState, TaskState
from .graph import TaskGraph
from .models import Agent, Project, Task

#: States a task can be picked up from without a human deciding something first.
#: READY only: everything resumable (INTERRUPTED, QUOTA_EXHAUSTED, ...) goes
#: through `pegasus continue`, which is a different decision - it names the agent
#: taking over, and that choice is the whole point of a handoff. Nothing a person
#: has not promoted is READY, so nothing unreviewed can start on its own.
SCHEDULABLE: frozenset[TaskState] = frozenset({TaskState.READY})

#: Also *examined*, so the plan can say why they are not running. A blocked task
#: is the most common answer to "why has nothing started?", and a plan that simply
#: omitted it would leave the question unanswered.
#:
#: PAUSED is examined for the same reason and started for none: it is not in
#: SCHEDULABLE, so no tick can restart work a person deliberately stopped, but a
#: plan that silently omitted it would answer "why has nothing started?" by
#: pretending the task is not there.
EXPLAINED: frozenset[TaskState] = SCHEDULABLE | {TaskState.BLOCKED, TaskState.PAUSED}

#: Tasks whose worktrees are live enough to collide with a new one.
OCCUPYING: frozenset[TaskState] = frozenset(
    {TaskState.ASSIGNED, TaskState.RUNNING, TaskState.VERIFYING}
)

#: Default cap on concurrently active tasks on one machine. Not a quota - a
#: worktree is a full checkout plus its own installed dependencies, and the cost
#: that actually binds first is usually disk and IO rather than provider limits
#: (section 11.1).
DEFAULT_MAX_PARALLEL = 4


class SchedulerError(Exception):
    pass


log = obslog.get_logger("scheduler")


@dataclass(frozen=True)
class Slot:
    """One task that may start now, and the agent it may start on."""

    task: Task
    agent: Agent
    reason: str = ""


@dataclass
class Plan:
    """What may run, what may not, and why in both cases.

    The skipped list is the useful half. "Nothing started" with no explanation is
    the failure mode that makes an orchestrator impossible to trust.
    """

    slots: list[Slot] = field(default_factory=list)
    skipped: list[tuple[Task, str]] = field(default_factory=list)
    halted: bool = False
    halt_reason: str = ""
    notes: list[str] = field(default_factory=list)

    @property
    def refs(self) -> list[str]:
        return [slot.task.ref for slot in self.slots]

    def as_dict(self) -> dict[str, Any]:
        return {
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "slots": [
                {"task": s.task.ref, "agent": s.agent.name, "reason": s.reason}
                for s in self.slots
            ],
            "skipped": [{"task": t.ref, "reason": why} for t, why in self.skipped],
            "notes": self.notes,
        }


@dataclass
class Execution:
    """What actually happened when a plan was run."""

    plan: Plan
    results: list[tuple[str, int]] = field(default_factory=list)  # (ref, exit code)

    @property
    def ok(self) -> bool:
        return all(code == 0 for _ref, code in self.results)


class Scheduler:
    """Computes the safe frontier for one project."""

    def __init__(self, store: Store, project: Project, max_parallel: int | None = None) -> None:
        self.store = store
        self.project = project
        self.graph = TaskGraph(store, project)
        self.max_parallel = (
            max_parallel
            if max_parallel is not None
            else int(store.get_setting("max_parallel_tasks", DEFAULT_MAX_PARALLEL))
        )

    # ---- the limits -------------------------------------------------------

    def active(self) -> list[Task]:
        """Tasks already holding a worktree and an agent."""
        return [t for t in self.store.list_tasks(self.project.id) if t.state in OCCUPYING]

    def capacity(self) -> dict[int, int]:
        """Free slots per provider *account*.

        Per account rather than per vendor: that is where a quota lives, and
        spreading work across accounts is only meaningful if the cap is counted
        there (section 10.2).
        """
        live: dict[int, int] = {}
        for run in self.store.live_runs():
            agent = self.store.conn.execute(
                "SELECT provider_id FROM agent WHERE id = ?", (run.agent_id,)
            ).fetchone()
            if agent is not None:
                key = int(agent["provider_id"])
                live[key] = live.get(key, 0) + 1
        return {
            provider.id: max(0, provider.max_concurrent - live.get(provider.id, 0))
            for provider in self.store.list_providers()
        }

    def usable_agents(self) -> list[Agent]:
        """Enabled agents, those that can enforce scope first.

        Capability, not preference: an agent that cannot be asked before it writes
        makes parallelism unsafe, and `AgentRunner.preflight` will refuse it. Trying
        it first would mean every plan led with a slot that cannot legally start.
        """
        agents = [a for a in self.store.list_agents() if a.enabled]
        return sorted(agents, key=lambda a: (not a.capabilities.get("permission_hook"), a.name))

    # ---- the frontier -----------------------------------------------------

    def frontier(self, limit: int | None = None) -> Plan:
        """The set of tasks that may safely start right now."""
        plan = Plan()

        halted = scheduling_halted(self.store, self.project.id)
        if not halted.ok:
            # A systemic fault is the one thing no agent can fix, so nothing new
            # starts until a run succeeds or an operator intervenes.
            plan.halted = True
            plan.halt_reason = halted.reason
            log.warning(
                "SCHEDULING_HALTED",
                f"scheduling is halted: {halted.reason}",
                project_id=self.project.id,
                reason=halted.reason,
            )
            return plan

        capacity = self.capacity()
        active = self.active()
        claimed: set[int] = {t.id for t in active}
        room = self.max_parallel - len(active)
        if room <= 0:
            plan.notes.append(
                f"{len(active)} task(s) already active, at the machine cap of {self.max_parallel}"
            )

        agents = self.usable_agents()
        if not agents:
            plan.notes.append("no enabled agents are registered")

        # Deterministic order: dependencies first, ties by ref. A scheduler whose
        # answer depends on dictionary iteration order cannot be reasoned about.
        try:
            candidates = [t for t in self.graph.topological_order() if t.state in EXPLAINED]
        except Exception as exc:  # a cycle - the graph says so, and nothing is safe
            plan.halted = True
            plan.halt_reason = str(exc)
            return plan

        for task in candidates:
            if limit is not None and len(plan.slots) >= limit:
                plan.skipped.append((task, "beyond the requested limit"))
                continue
            if len(plan.slots) >= room:
                plan.skipped.append(
                    (task, f"machine cap: {self.max_parallel} concurrent task(s)")
                )
                continue

            unmet = self.store.unmet_dependencies(task.id)
            if unmet:
                plan.skipped.append(
                    (task, f"waits for {', '.join(t.ref for t in unmet)}")
                )
                continue
            if task.state not in SCHEDULABLE:
                # BLOCKED with nothing left to wait for. The record is stale, and
                # correcting it belongs to reconciliation - a scheduler that
                # re-routed states on the way past would be a second place
                # lifecycle decisions are made.
                if task.state is TaskState.PAUSED:
                    plan.skipped.append(
                        (task, "paused by you; resume it to put it back in the queue")
                    )
                else:
                    plan.skipped.append(
                        (task, "its dependencies are met; `pegasus reconcile` will unblock it")
                    )
                continue

            blocking = self._conflicting_with(task, claimed)
            if blocking:
                # Deferred, not reordered: which of two conflicting tasks goes
                # first is a human judgement (section 9.2).
                plan.skipped.append(
                    (
                        task,
                        f"file conflict with {', '.join(blocking)}; "
                        f"resolve it with `pegasus graph resolve`",
                    )
                )
                continue

            if not self.store.list_scope(task.id):
                plan.skipped.append((task, "declares no file scope; every write would be denied"))
                continue

            agent = self._pick_agent(agents, capacity)
            if agent is None:
                plan.skipped.append((task, "no provider account has free capacity"))
                continue

            capacity[agent.provider_id] -= 1
            claimed.add(task.id)
            plan.slots.append(Slot(task=task, agent=agent, reason="ready, in scope, no conflicts"))

        usage = self.store.get_setting("last_provision_seconds", None)
        if usage:
            plan.notes.append(f"a fresh worktree costs about {usage}s here")
        # Both halves, always. "Nothing started" without the reasons is the
        # failure that makes an orchestrator impossible to trust, and that is as
        # true of a log as it is of the plan itself.
        log.info(
            "FRONTIER_COMPUTED",
            f"{len(plan.slots)} slot(s) may start, {len(plan.skipped)} skipped",
            project_id=self.project.id,
            slots=[{"task": s.task.ref, "agent": s.agent.name} for s in plan.slots],
            skipped=[{"task": t.ref, "reason": why} for t, why in plan.skipped][:20],
            halted=plan.halted,
            halt_reason=plan.halt_reason,
            max_parallel=self.max_parallel,
        )
        return plan

    def _conflicting_with(self, task: Task, claimed: set[int]) -> list[str]:
        """Refs of already-claimed tasks this one may not run beside.

        Both directions of the edge, because a conflict is symmetric and its row is
        not, and `blocked_by` would also count dependencies - which are handled
        separately and get a different message.
        """
        others = {
            e.to_task_id for e in self.store.edges_from(task.id, EdgeKind.CONFLICTS_WITH)
        } | {e.from_task_id for e in self.store.edges_to(task.id, EdgeKind.CONFLICTS_WITH)}
        return [
            self.store.get_task_by_id(other).ref for other in sorted(others & claimed)
        ]

    @staticmethod
    def _pick_agent(agents: list[Agent], capacity: dict[int, int]) -> Agent | None:
        """The agent on the account with the most room left.

        Spreading rather than filling. Loading one account to its cap while another
        sits idle concentrates exactly the quota risk that having two accounts is
        meant to spread (section 10.2) - and when a provider does hit its wall, the
        work already running on it is lost together.

        Ties fall back to the `usable_agents` order, so a scope-enforcing agent
        still wins between two equally free accounts.
        """
        free = [a for a in agents if capacity.get(a.provider_id, 0) > 0]
        if not free:
            return None
        return min(
            free,
            key=lambda a: (-capacity[a.provider_id], agents.index(a)),
        )

    # ---- running it -------------------------------------------------------

    def execute(self, plan: Plan, timeout: int | None = None) -> Execution:
        """Launch every slot as its own `pegasus run`, in parallel, and wait.

        A separate process per run, deliberately. That is what the architecture
        already is - state in SQLite, one worktree and one supervised process tree
        per run - and it is what makes the parallelism real: four agents genuinely
        run at once, each with its own connection, and one of them wedging cannot
        take the scheduler down with it.
        """
        execution = Execution(plan=plan)
        if not plan.slots:
            return execution

        started: list[tuple[str, Any]] = []
        for slot in plan.slots:
            command = [
                sys.executable, "-m", "pegasus", "run", slot.task.ref,
                "--agent", slot.agent.name,
                "--project", self.project.name,
            ]
            # Through `proc.popen` like every other child, so a deadline stops the
            # agent's whole tree rather than just the shell in front of it.
            started.append((slot.task.ref, proc.popen(command, cwd=Path.cwd())))

        for ref, process in started:
            try:
                execution.results.append((ref, process.wait(timeout=timeout)))
            except Exception:
                proc.terminate_tree(process, proc.DEFAULT_GRACE)
                execution.results.append((ref, -1))
        return execution
