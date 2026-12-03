"""Startup reconciliation: making the database agree with reality again.

Git owns the code and SQLite owns orchestration state, and that seam desyncs
(README section 18.2). If the orchestrator dies while four agents are running, the
database still claims four tasks are RUNNING while reality holds four orphaned
processes, or none. Nothing downstream can work that out for itself: a scheduler
reading `RUNNING` will not start the task, and `pegasus continue` will refuse it,
so a crashed orchestrator silently strands every task it was supervising.

The questions section 18.2 asks, and where each answer comes from:

    is the process still alive?      the run's heartbeat, not its pid
    does the worktree still exist?   the filesystem, via WorktreeManager
    does the branch still exist?     git, via gitutil
    -> correct the record, or mark INTERRUPTED and checkpoint what survived

Five rules shape it:

**Liveness is the heartbeat.** Pids are reused, probing one portably is awkward,
and on Windows `os.kill(pid, 0)` *terminates* the process rather than testing it.
The heartbeat is a fact this system wrote about itself, which is why the runner
beats every second. `checkpoint.agent_is_gone` is the single place that decides.

**A beating run is left completely alone.** Reconciliation must be safe to run
while agents are working - an orchestrator restarting is not evidence that the
agents it launched have died, and closing a live run would orphan a real process
and then commit its half-finished worktree.

**Nothing is deleted.** Reconciliation corrects records. It never removes a
branch, a worktree directory or a commit: Git owns the code, and a repair step
that destroys work it does not own is worse than the desync it was fixing.

**A stranded task goes to INTERRUPTED, not FAILED.** Nothing about the work was
wrong; the orchestrator supervising it stopped. INTERRUPTED is resumable, so the
next run picks it up from the checkpoint this pass writes.

**A task whose branch has vanished stops rather than restarting.** Its checkpoint
points at commits that no longer exist, so resuming would quietly begin again from
nothing while claiming to continue. That is a human's call, so it escalates to
NEEDS_HUMAN with the branch named.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from . import checkpoint as checkpoint_mod
from . import gitutil, obslog, proc
from .db.store import Store
from .enums import (
    LIVE_TASK_STATES,
    STOP_INTENT_EXIT,
    STOP_INTENT_STATE,
    TERMINAL_TASK_STATES,
    ExitClass,
    RunState,
    TaskState,
)
from .lifecycle import can_transition
from .models import Project, Run, Task
from .worktree import WorktreeManager


@dataclass(frozen=True)
class Repair:
    """One disagreement found, and what was done about it.

    Always reported, never silent: a repair that nobody sees is indistinguishable
    from a bug, and the operator needs to know their tasks moved while they were
    not looking.
    """

    kind: str      # workspace | run | task | branch
    subject: str   # T-001, run #2, a path
    action: str
    detail: str = ""

    def __str__(self) -> str:
        tail = f" [{self.detail}]" if self.detail else ""
        return f"{self.subject}: {self.action}{tail}"


@dataclass
class ReconcileReport:
    repairs: list[Repair] = field(default_factory=list)
    live: list[Run] = field(default_factory=list)
    tasks_checked: int = 0
    runs_checked: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.repairs)

    def of_kind(self, kind: str) -> list[Repair]:
        return [r for r in self.repairs if r.kind == kind]


class Reconciler:
    """Reconciles one project. Safe to run at any time, including mid-flight."""

    def __init__(self, store: Store, project: Project) -> None:
        self.store = store
        self.project = project
        self.worktrees = WorktreeManager(store, project)
        self.repo = Path(project.repo_path)

    def run(self) -> ReconcileReport:
        """The whole pass, in the order the answers depend on each other.

        Workspaces first, because whether a task still has a directory changes what
        can be said about the task. Runs next, because closing an abandoned run is
        what routes its task. Tasks last, so they are judged after the runs beneath
        them have told the truth.
        """
        report = ReconcileReport()
        self._workspaces(report)
        self._runs(report)
        self._tasks(report)
        self._dependencies(report)
        return report

    # ---- workspaces -------------------------------------------------------

    def _workspaces(self, report: ReconcileReport) -> None:
        """Delegated whole: `WorktreeManager.reconcile` already owns this seam, and
        a second implementation would be a second set of rules about when a
        directory may be adopted or written off."""
        for message in self.worktrees.reconcile():
            path, _, action = message.partition(": ")
            report.repairs.append(Repair("workspace", path, action or message))

    # ---- runs -------------------------------------------------------------

    def _runs(self, report: ReconcileReport) -> None:
        for run in self.store.live_runs(self.project.id):
            report.runs_checked += 1
            if not checkpoint_mod.agent_is_gone(run):
                # Still beating. Left exactly as it is - see the module docstring.
                report.live.append(run)
                continue

            task = self.store.get_task_by_id(run.task_id)
            # A stop somebody asked for outranks the assumption that this was a
            # crash. Without this, the sequence "pause -> backend dies before the
            # run winds down -> restart" would report INTERRUPTED: the user's own
            # deliberate act, recorded as a fault, on a task they would then be
            # told had stopped unexpectedly. The request is durable precisely so
            # this pass can finish the job the supervision loop did not get to.
            stop = self.store.stop_request(task.id)
            if stop is not None:
                exit_class = STOP_INTENT_EXIT[stop]
                detail = (
                    f"{stop.value} requested; the orchestrator stopped before the "
                    "run closed itself"
                )
            else:
                exit_class = ExitClass.CRASH
                detail = "orchestrator restarted; the agent behind this run was gone"
            closed = self.store.finish_run(run.id, exit_class, detail)
            if stop is not None:
                self.store.clear_stop_request(task.id)
            report.repairs.append(
                Repair(
                    "run",
                    f"{task.ref} run #{closed.attempt}",
                    f"closed as {closed.exit_class.value if closed.exit_class else 'CRASH'}",
                    f"last heartbeat {run.heartbeat_at or 'never'}",
                )
            )
            # Fold what survived. Everything the fold reads is already durable, so
            # this works precisely because the agent is not around to ask.
            task = self.store.get_task_by_id(run.task_id)
            written = checkpoint_mod.fold(self.store, task, closed, phase=task.state.value)
            report.repairs.append(
                Repair("run", task.ref, f"checkpoint {written.id} written", written.summary)
            )

    # ---- tasks ------------------------------------------------------------

    def _tasks(self, report: ReconcileReport) -> None:
        for task in self.store.list_tasks(self.project.id):
            if task.state in TERMINAL_TASK_STATES:
                continue
            report.tasks_checked += 1
            task = self._check_branch(task, report)
            if task.state in LIVE_TASK_STATES:
                self._check_stranded(task, report)

    def _check_branch(self, task: Task, report: ReconcileReport) -> Task:
        """Git is the source of truth for code, so it is asked rather than assumed.

        A branch that is gone is not repaired here - recreating it would invent a
        starting point - it is escalated, because a task resumed onto a branch that
        no longer holds its commits would restart from nothing while reporting that
        it continued.
        """
        if not task.branch:
            return task
        if gitutil.branch_exists(self.repo, task.branch):
            return task

        report.repairs.append(
            Repair(
                "branch",
                task.ref,
                "recorded branch no longer exists",
                task.branch,
            )
        )
        if can_transition(task.state, TaskState.NEEDS_HUMAN):
            self.store.set_task_state(task.id, TaskState.NEEDS_HUMAN)
            report.repairs.append(
                Repair("task", task.ref, "escalated to NEEDS_HUMAN", "its work cannot be located")
            )
        return self.store.get_task_by_id(task.id)

    def _check_stranded(self, task: Task, report: ReconcileReport) -> None:
        """A task the database believes is in flight, with nothing behind it.

        ASSIGNED, RUNNING or VERIFYING with no open run means the process that was
        holding it is gone - either it never started, or `_runs` above just closed
        it and the exit routing did not move the task out of a live state.
        """
        run = self.store.latest_run(task.id)
        if run is not None and run.state in (RunState.STARTING, RunState.RUNNING, RunState.TERMINATING):
            return  # still open, and `_runs` decided it was alive

        # Same rule one level up: a task claimed but never spawned, with a stop
        # already asked for, is stopped - not stranded. This is the ASSIGNED
        # window, where there was never a run for the request to reach.
        stop = self.store.stop_request(task.id)
        if stop is not None:
            target = STOP_INTENT_STATE[stop]
            if can_transition(task.state, target):
                self.store.set_task_state(task.id, target)
                self.store.clear_stop_request(task.id)
                report.repairs.append(
                    Repair(
                        "task",
                        task.ref,
                        f"was {task.state.value} with a pending {stop.value}, now {target.value}",
                        "the request was honoured after the interruption",
                    )
                )
                return

        target = TaskState.INTERRUPTED if run is not None else TaskState.READY
        if not can_transition(task.state, target):
            # The lifecycle does not connect these, which means the task did not
            # arrive here by a path this system knows about. Say so rather than
            # forcing a write that would make the state machine stop being one.
            report.repairs.append(
                Repair(
                    "task",
                    task.ref,
                    f"is {task.state.value} with no live run and no legal repair",
                    "needs a human decision",
                )
            )
            return

        self.store.set_task_state(task.id, target)
        report.repairs.append(
            Repair(
                "task",
                task.ref,
                f"was {task.state.value} with no live run, now {target.value}",
                "resumable from its checkpoint" if run is not None else "never started",
            )
        )

    # ---- graph ------------------------------------------------------------

    def _dependencies(self, report: ReconcileReport) -> None:
        """A BLOCKED task whose dependencies all completed is a stale record.

        This starts nothing - scheduling is step 19. It only stops the graph
        claiming a task is waiting for work that has already finished, which is the
        same class of desync as a run that claims to be alive.
        """
        for task in self.store.list_tasks(self.project.id, [TaskState.BLOCKED]):
            if self.store.unmet_dependencies(task.id):
                continue
            if not can_transition(task.state, TaskState.READY):
                continue
            self.store.set_task_state(task.id, TaskState.READY)
            report.repairs.append(
                Repair("task", task.ref, "unblocked", "every dependency is COMPLETED")
            )


def reconcile(store: Store, project: Project) -> ReconcileReport:
    return Reconciler(store, project).run()


# ---------------------------------------------------------------------------
# The pause watchdog
# ---------------------------------------------------------------------------

#: How long a stop request may sit unhonoured before it is escalated.
#:
#: Deliberately longer than `checkpoint.STALE_HEARTBEAT_SECONDS`, not equal to
#: it. A run that is still beating is *working on* the stop - it has to finish
#: the tool call in flight, stop the agent's tree with the agent grace period,
#: commit what is in scope and fold a checkpoint - and cutting that short is how
#: a pause loses the work it was supposed to preserve. Escalation is for a runner
#: that has stopped beating entirely, which is a different fact.
STOP_ESCALATION_SECONDS = 90


@dataclass(frozen=True)
class Escalation:
    """One stop request that had to be finished by somebody other than its run."""

    task_ref: str
    intent: str
    action: str
    killed_pid: int | None = None


def watchdog(store: Store, project: Project, kill: bool = True) -> list[Escalation]:
    """Finish deliberate stops whose runner stopped beating.

    Pause is cooperative by design: `request_stop` writes a durable flag and the
    run's own supervision loop acts on it, which is what makes it correct
    regardless of where the worker lives. The failure that design does not cover
    is the loop never beating again - the supervisor was killed, the machine
    slept, the process wedged - and then the request is held forever while the
    task sits in RUNNING. A pause that never completes is worse than no pause:
    the person believes the agent stopped, and the record agrees with them.

    So this is the escalation, and it is deliberately narrow:

        a beating run              left completely alone, even with a stop pending
        a stale run, stop pending  its tree is stopped, the run is closed as
                                   PAUSED or CANCELLED, and a checkpoint is folded
        a stale run, no stop       not this function's business; `reconcile`
                                   calls that INTERRUPTED, which is a fault and
                                   routes differently

    Nothing new is invented for the result state. The run closes through the same
    `STOP_INTENT_EXIT` routing every other stop uses, so a watchdog-completed
    pause is indistinguishable downstream from one the runner completed itself -
    which is the point, because the person asked for a pause either way.
    """
    log = obslog.get_logger("watchdog", project_id=project.id)
    escalations: list[Escalation] = []

    for run in store.live_runs(project.id):
        task = store.get_task_by_id(run.task_id)
        intent = store.stop_request(task.id)
        if intent is None:
            continue
        if not checkpoint_mod.agent_is_gone(run):
            # Still beating: it is winding the agent down, and interrupting that
            # is how a pause loses the checkpoint it exists to write.
            log.debug(
                "STOP_PENDING",
                f"{task.ref} is still winding down a {intent.value}",
                task_ref=task.ref, run_id=run.id, task_id=task.id,
            )
            continue

        killed: int | None = None
        if kill and run.pid:
            # Best-effort, and only ever for a run whose supervisor is already
            # gone. A pid is not proof of identity - pids are reused, which is
            # why liveness is the heartbeat everywhere else - so a failure to
            # stop it is not an error, and the record is corrected regardless.
            if proc.terminate_pid_tree(run.pid):
                killed = run.pid

        exit_class = STOP_INTENT_EXIT[intent]
        closed = store.finish_run(
            run.id,
            exit_class,
            f"{intent.value} requested; the runner stopped beating before it "
            f"completed, so the watchdog finished it",
        )
        store.clear_stop_request(task.id)
        task = store.get_task_by_id(task.id)
        checkpoint_mod.fold(store, task, closed, phase=task.state.value)

        log.warning(
            "STOP_ESCALATED",
            f"{task.ref}: a pending {intent.value} was completed by the watchdog "
            f"after its runner stopped beating",
            task_ref=task.ref, task_id=task.id, run_id=run.id,
            intent=intent.value, exit_class=exit_class.value,
            task_state=task.state.value, killed_pid=killed,
            last_heartbeat=run.heartbeat_at,
        )
        escalations.append(
            Escalation(task.ref, intent.value, f"closed as {exit_class.value}", killed)
        )

    return escalations
