"""Legal task state transitions (README section 18).

The lifecycle is enforced rather than documented: an illegal transition is a bug in
the orchestrator, and silently allowing it produces states that reconciliation and
scheduling cannot reason about.
"""

from __future__ import annotations

from .enums import TERMINAL_TASK_STATES, TaskState as T

#: Allowed successor states. Read as "from -> what may come next".
TRANSITIONS: dict[T, frozenset[T]] = {
    T.DISCOVERED: frozenset({T.PLANNED, T.BLOCKED, T.CANCELLED, T.SUPERSEDED, T.NEEDS_HUMAN}),
    # VERIFYING is the door for work that arrived *already written*: changes a
    # person adopted from a conversation's working tree (pegasus/adopt.py). There
    # is no agent run to verify, and walking it through ASSIGNED and RUNNING with
    # no run behind it would hand reconciliation a RUNNING task with nothing in
    # it. READY -> VERIFYING stays illegal, so nothing the scheduler can start
    # skips the run.
    T.PLANNED: frozenset(
        {T.READY, T.VERIFYING, T.BLOCKED, T.CANCELLED, T.SUPERSEDED, T.NEEDS_HUMAN}
    ),
    T.READY: frozenset({T.ASSIGNED, T.BLOCKED, T.CONFLICT, T.CANCELLED, T.SUPERSEDED, T.NEEDS_HUMAN}),
    # PAUSED is reachable here as well as from RUNNING: a task can be claimed and
    # a stop asked for before the agent's process exists, and refusing that would
    # make Pause depend on winning a race with process startup.
    T.ASSIGNED: frozenset(
        {
            T.RUNNING,
            T.READY,
            T.BLOCKED,
            T.CANCELLED,
            T.PAUSED,
            T.AUTH_ERROR,
            T.QUOTA_EXHAUSTED,
            T.NEEDS_HUMAN,
        }
    ),
    # A run can end in any of the classified exits, so RUNNING fans out widest.
    T.RUNNING: frozenset(
        {
            T.CHECKPOINTED,
            T.VERIFYING,
            T.INTERRUPTED,
            T.QUOTA_EXHAUSTED,
            T.AUTH_ERROR,
            T.BUDGET_EXCEEDED,
            T.CONFLICT,
            T.FAILED,
            T.CANCELLED,
            T.PAUSED,
            T.NEEDS_HUMAN,
        }
    ),
    # A checkpoint is where handoff happens: back to READY for run N+1, or onward.
    T.CHECKPOINTED: frozenset(
        {T.READY, T.ASSIGNED, T.VERIFYING, T.BLOCKED, T.CANCELLED, T.NEEDS_HUMAN, T.FAILED}
    ),
    # A pause asked for during verification is honoured once the running check
    # finishes: `proc.run` has no interrupt hook, and killing a suite mid-flight
    # would throw away the only evidence the gate exists to produce.
    T.VERIFYING: frozenset(
        {
            T.REVIEWING,
            T.TEST_FAILURE,
            T.NO_CHECKS,
            T.INTEGRATION_FAILURE,
            T.FAILED,
            T.CANCELLED,
            T.PAUSED,
            T.NEEDS_HUMAN,
        }
    ),
    # CONFLICT is reachable from REVIEWING because the integration gate can fail in
    # two unlike ways: git could not produce a merged tree at all (CONFLICT), or it
    # could and the merged suite went red (INTEGRATION_FAILURE). One is resolved by
    # rebasing, the other by re-running - so they are not one state.
    T.REVIEWING: frozenset(
        {T.COMPLETED, T.INTEGRATION_FAILURE, T.CONFLICT, T.NEEDS_HUMAN, T.CANCELLED, T.READY}
    ),
    T.COMPLETED: frozenset({T.REOPENED}),  # completion is reversible (section 18)
    # Paused work is resumed through READY, which is the same door every other
    # resumable state uses - so `continue` needed no new machinery and a paused
    # task cannot reach RUNNING by any path a person did not open.
    T.PAUSED: frozenset(
        {T.READY, T.CHECKPOINTED, T.CANCELLED, T.NEEDS_HUMAN, T.FAILED, T.SUPERSEDED}
    ),
    # --- failure states, each with its own route back ---
    T.BLOCKED: frozenset({T.READY, T.CANCELLED, T.SUPERSEDED, T.NEEDS_HUMAN}),
    T.FAILED: frozenset({T.READY, T.REOPENED, T.CANCELLED, T.SUPERSEDED, T.NEEDS_HUMAN}),
    T.INTERRUPTED: frozenset({T.READY, T.CHECKPOINTED, T.CANCELLED, T.NEEDS_HUMAN, T.FAILED}),
    # Quota is resumable on a *different* provider - that is the whole point.
    T.QUOTA_EXHAUSTED: frozenset({T.READY, T.CHECKPOINTED, T.CANCELLED, T.NEEDS_HUMAN}),
    T.AUTH_ERROR: frozenset({T.READY, T.CANCELLED, T.NEEDS_HUMAN}),
    T.CONFLICT: frozenset({T.READY, T.BLOCKED, T.SUPERSEDED, T.CANCELLED, T.NEEDS_HUMAN}),
    T.TEST_FAILURE: frozenset({T.READY, T.ASSIGNED, T.FAILED, T.CANCELLED, T.NEEDS_HUMAN}),
    # Once checks are configured, `pegasus verify` judges the same work again and
    # routes it straight on - re-running the agent would redo work nobody faulted.
    T.NO_CHECKS: frozenset(
        {T.REVIEWING, T.TEST_FAILURE, T.READY, T.CANCELLED, T.SUPERSEDED, T.NEEDS_HUMAN}
    ),
    # Not the task's own logic that failed: rebase and re-verify rather than replan.
    T.INTEGRATION_FAILURE: frozenset({T.READY, T.VERIFYING, T.FAILED, T.CANCELLED, T.NEEDS_HUMAN}),
    T.BUDGET_EXCEEDED: frozenset({T.READY, T.CHECKPOINTED, T.CANCELLED, T.NEEDS_HUMAN}),
    T.NEEDS_HUMAN: frozenset({T.READY, T.PLANNED, T.CANCELLED, T.SUPERSEDED, T.FAILED}),
    # --- administrative ---
    T.CANCELLED: frozenset({T.REOPENED}),
    T.SUPERSEDED: frozenset(),
    T.REOPENED: frozenset({T.PLANNED, T.READY, T.CANCELLED, T.NEEDS_HUMAN}),
}


class IllegalTransition(Exception):
    def __init__(self, current: T, target: T) -> None:
        allowed = ", ".join(sorted(s.value for s in TRANSITIONS.get(current, frozenset())))
        super().__init__(
            f"cannot move task from {current.value} to {target.value}; "
            f"allowed: {allowed or '(none)'}"
        )
        self.current = current
        self.target = target


def can_transition(current: T, target: T) -> bool:
    return target in TRANSITIONS.get(current, frozenset())


def check_transition(current: T, target: T) -> None:
    if not can_transition(current, target):
        raise IllegalTransition(current, target)


def is_terminal(state: T) -> bool:
    return state in TERMINAL_TASK_STATES
