"""Decomposition: the planner runs as a task (README sections 8, 8.1).

Section 8.1 makes one structural claim and everything here follows from it: **the
planner is not privileged machinery, it is a task**. It gets a worktree, a budget,
a run, an event log and a checkpoint like any other work, which means planning is
inspectable, interruptible, resumable, and chargeable to a provider account. A
planner living outside the lifecycle would be the one piece of the system nobody
could see into - and it is the piece whose mistakes are most expensive, because a
bad decomposition wastes every agent downstream of it (Risk 1).

The contract with the agent is a file, not a stream:

    the planning task writes  <workspace>/pegasus-plan.json
    this module reads it, validates it, and proposes the tasks it names

A file rather than parsed prose, because a proposal has structure the orchestrator
must enforce - scope, dependencies, risk - and guessing that from paragraphs is
where a decomposition quietly becomes wrong. A file rather than the event stream,
because the plan has to survive the run that produced it, and be re-readable by a
human who wants to check it before anything acts on it.

Three rules the ingestion enforces, and each is a place a plan can be wrong in a way
that would cost real work:

  * **A proposed task with no write scope is refused.** An unscoped task can write
    nothing (section 10.1), so accepting one would create work that is guaranteed
    to fail at its first edit.
  * **Proposals enter DISCOVERED and need promotion** (section 9.1). Planning is a
    suggestion; scheduling it is a decision. `pegasus task promote` is where the
    second one is made.
  * **A plan that describes a cycle is refused as a whole.** Half-applying it would
    leave a graph nobody asked for, and the error names the closing path so the
    plan can be corrected rather than re-guessed.

Conflict analysis runs over the result, so overlapping scopes are visible before
anything is promoted - which is the cheapest possible moment to find out the work
was split along the wrong line.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .db.store import Store
from .enums import RiskTier, ScopeMode, TaskState
from .graph import CycleError, GraphError, TaskGraph
from .models import Project, Task

#: Where a planning agent leaves its proposal, inside its own worktree.
PLAN_FILENAME = "pegasus-plan.json"

#: What a planning task may touch. Read-only over the repository: a planner that
#: could edit the code would be doing the work it is supposed to be decomposing,
#: and the first thing lost would be the record of who changed what.
PLANNER_READ_SCOPE = "**"

#: A ceiling on one plan. Twenty tasks is already a large decomposition to review;
#: past that the planner is not decomposing, it is enumerating.
MAX_PROPOSALS = 40


class PlanError(Exception):
    pass


@dataclass
class Proposal:
    """One task a planner suggests, before anything has been created."""

    title: str
    objective: str = ""
    scope: list[str] = field(default_factory=list)
    read: list[str] = field(default_factory=list)
    risk: RiskTier = RiskTier.LOW
    depends_on: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, raw: dict[str, Any], index: int) -> Proposal:
        title = str(raw.get("title") or "").strip()
        if not title:
            raise PlanError(f"proposal {index} has no title")
        scope = [str(p) for p in (raw.get("scope") or []) if str(p).strip()]
        if not scope:
            # An unscoped task can write nothing, so this would be work that is
            # guaranteed to fail at its first edit.
            raise PlanError(f"proposal {index} ({title!r}) declares no write scope")
        try:
            risk = RiskTier(str(raw.get("risk", "LOW")).upper())
        except ValueError:
            raise PlanError(f"proposal {index} ({title!r}) has an unknown risk tier") from None
        return cls(
            title=title,
            objective=str(raw.get("objective") or ""),
            scope=scope,
            read=[str(p) for p in (raw.get("read") or []) if str(p).strip()],
            risk=risk,
            depends_on=[str(d) for d in (raw.get("depends_on") or [])],
        )


@dataclass
class Plan:
    """A parsed, validated proposal set. Nothing has been created yet."""

    proposals: list[Proposal] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def titles(self) -> list[str]:
        return [p.title for p in self.proposals]


@dataclass
class Ingested:
    """What a plan became once it reached the graph."""

    tasks: list[Task] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Creating the planning task
# ---------------------------------------------------------------------------


def planning_prompt(objective: str, constraints: list[str] | None = None) -> str:
    """What a planning agent is told.

    Notably it is told the *shape* of a good decomposition rather than being asked
    for a plan in prose: non-overlapping write scopes, honest dependencies, and no
    task without a scope. Those are the properties the orchestrator has to enforce
    anyway, and asking for them directly is cheaper than rejecting plans that miss
    them.
    """
    lines = [
        "You are decomposing a piece of work into tasks that other agents will run",
        "in parallel, each in its own Git worktree. You are not making the change",
        "yourself: this repository is read-only to you.",
        "",
        "# Objective",
        objective,
        "",
    ]
    if constraints:
        lines += ["# Constraints", *(f"  - {c}" for c in constraints), ""]
    lines += [
        "# What to produce",
        f"Write a JSON file at {PLAN_FILENAME} in your working directory:",
        "",
        '  {"tasks": [',
        '    {"title": "...", "objective": "what done looks like",',
        '     "scope": ["src/reports/api.py"], "read": ["src/reports/**"],',
        '     "risk": "LOW", "depends_on": ["title of another task"]}',
        "  ]}",
        "",
        "# What makes a plan good here",
        "  - Every task declares the files it will WRITE. A task with no write scope",
        "    can write nothing and will fail at its first edit.",
        "  - Two tasks that could write the same file cannot run at the same time.",
        "    Split the work so their write scopes do not overlap, or say that one",
        "    depends on the other.",
        "  - Declare a dependency only where one really exists. A dependency that is",
        "    not real serializes work for no reason.",
        "  - Read scope is separate and may overlap freely; reads cannot collide.",
        "  - Prefer a small number of substantial tasks over many trivial ones.",
        "",
        "Do not create branches, commit, or edit any file other than the plan.",
    ]
    return "\n".join(lines)


def create_planning_task(
    store: Store,
    project: Project,
    objective: str,
    title: str | None = None,
    max_tokens: int | None = None,
    max_wall_seconds: int | None = None,
) -> Task:
    """Create the planner's own task (section 8.1).

    Its write scope is the plan file and nothing else, and its read scope is the
    repository. That asymmetry is the whole safety property: a planner can look at
    everything and change nothing except its own output.
    """
    return store.create_task(
        project_id=project.id,
        title=title or f"Plan: {objective[:60]}",
        objective=objective,
        risk_tier=RiskTier.LOW,
        max_tokens=max_tokens,
        max_wall_seconds=max_wall_seconds,
        scope=[(PLAN_FILENAME, ScopeMode.WRITE), (PLANNER_READ_SCOPE, ScopeMode.READ)],
    )


# ---------------------------------------------------------------------------
# Reading what it produced
# ---------------------------------------------------------------------------


def read_plan(workspace: Path | str) -> Plan:
    """Parse and validate the plan file the planning task wrote.

    Every failure here is reported rather than worked around. A plan that cannot be
    read is a planning run that did not succeed, and inventing a decomposition to
    paper over it would be the most expensive possible guess.
    """
    path = Path(workspace) / PLAN_FILENAME
    if not path.exists():
        raise PlanError(f"the planning task wrote no {PLAN_FILENAME} in {workspace}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PlanError(f"{PLAN_FILENAME} is not valid JSON: {exc}") from exc

    entries = raw.get("tasks") if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or not entries:
        raise PlanError(f"{PLAN_FILENAME} names no tasks")
    if len(entries) > MAX_PROPOSALS:
        raise PlanError(
            f"{PLAN_FILENAME} proposes {len(entries)} tasks, over the cap of {MAX_PROPOSALS}; "
            "a plan nobody can review is not a plan"
        )

    plan = Plan()
    seen: set[str] = set()
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            raise PlanError(f"proposal {index} is not an object")
        proposal = Proposal.parse(entry, index)
        if proposal.title in seen:
            raise PlanError(f"two proposals share the title {proposal.title!r}")
        seen.add(proposal.title)
        plan.proposals.append(proposal)

    known = {p.title for p in plan.proposals}
    for proposal in plan.proposals:
        for dependency in proposal.depends_on:
            if dependency not in known:
                raise PlanError(
                    f"{proposal.title!r} depends on {dependency!r}, which the plan does not define"
                )
    return plan


def ingest(
    store: Store,
    project: Project,
    plan: Plan,
    parent: Task | None = None,
) -> Ingested:
    """Turn a validated plan into DISCOVERED tasks and graph edges.

    Proposals, not schedulable work (section 9.1): each task enters DISCOVERED and
    waits for `pegasus task promote`. Planning is a suggestion; scheduling it is a
    decision, and keeping those separate is what makes a bad decomposition cheap to
    catch.

    Dependencies are added after every task exists, because a plan may name a
    predecessor that comes later in the file, and a cycle is refused as a whole -
    a half-applied plan is a graph nobody asked for.
    """
    graph = TaskGraph(store, project)
    created: dict[str, Task] = {}
    result = Ingested()

    for proposal in plan.proposals:
        scope = [(g, ScopeMode.WRITE) for g in proposal.scope]
        scope += [(g, ScopeMode.READ) for g in proposal.read]
        task = store.create_task(
            project_id=project.id,
            title=proposal.title,
            objective=proposal.objective,
            risk_tier=proposal.risk,
            scope=scope,
        )
        created[proposal.title] = task
        result.tasks.append(task)
        if parent is not None:
            graph.spawn(parent, task, reason=f"proposed by {parent.ref}")

    for proposal in plan.proposals:
        for dependency in proposal.depends_on:
            try:
                graph.add_dependency(
                    created[proposal.title], created[dependency], reason="from the plan"
                )
            except CycleError as exc:
                raise PlanError(
                    f"the plan describes a cycle: {' -> '.join(exc.path)}"
                ) from exc
            except GraphError as exc:
                raise PlanError(str(exc)) from exc

    # The cheapest possible moment to discover the work was split along the wrong
    # line: before anything has been promoted, let alone run.
    sync = graph.refresh_conflicts()
    for conflict in sync.recorded:
        result.conflicts.append(
            f"{conflict.left.ref} <-> {conflict.right.ref}: {conflict.reason}"
        )
    if result.conflicts:
        result.notes.append(
            "overlapping write scopes were found; resolve them with `pegasus graph resolve` "
            "or narrow the scopes before promoting"
        )
    return result


def promote_all(store: Store, tasks: list[Task]) -> list[Task]:
    """Promote proposals a person has accepted.

    Promotion lands a task in READY, or BLOCKED when its dependencies are not yet
    met - the scheduler must not have to re-derive which of the two it is. That is
    also the whole boundary the scheduler works to: it picks up READY tasks, so
    nothing a person has not promoted can start on its own.
    """
    promoted: list[Task] = []
    for task in tasks:
        current = store.get_task_by_id(task.id)
        if current.state is not TaskState.DISCOVERED:
            continue
        store.set_task_state(current.id, TaskState.PLANNED)
        target = (
            TaskState.BLOCKED if store.unmet_dependencies(current.id) else TaskState.READY
        )
        store.set_task_state(current.id, target)
        promoted.append(store.get_task_by_id(current.id))
    return promoted
