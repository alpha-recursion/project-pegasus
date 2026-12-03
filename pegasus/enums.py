"""Enumerations that the orchestrator reacts to.

Every enum here is a control-flow decision, not a label. If two members would
trigger identical orchestrator behaviour they should be one member; if one member
would trigger two behaviours it should be two.
"""

from __future__ import annotations

from enum import StrEnum


class TaskState(StrEnum):
    """Task lifecycle (README section 18).

    The happy path is linear. Failure is deliberately *not* one state: each member
    of the failure block drives a different orchestrator response.
    """

    # Happy path
    DISCOVERED = "DISCOVERED"
    PLANNED = "PLANNED"
    READY = "READY"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    CHECKPOINTED = "CHECKPOINTED"
    VERIFYING = "VERIFYING"
    REVIEWING = "REVIEWING"
    COMPLETED = "COMPLETED"

    # Failure states - each one routes differently
    BLOCKED = "BLOCKED"                          # unmet dependency
    FAILED = "FAILED"                            # agent gave up, no better classification
    INTERRUPTED = "INTERRUPTED"                  # run died; resumable from checkpoint
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"          # -> hand off to another provider
    AUTH_ERROR = "AUTH_ERROR"                    # -> stop, needs credentials
    CONFLICT = "CONFLICT"                        # file/semantic collision with another task
    TEST_FAILURE = "TEST_FAILURE"                # -> flake analysis against baseline
    # Nothing was checked: the project configures no verification commands. Not
    # TEST_FAILURE, because no check says the change is wrong - a person has to
    # configure checks (then `pegasus verify`), not an agent fix the code.
    NO_CHECKS = "NO_CHECKS"
    INTEGRATION_FAILURE = "INTEGRATION_FAILURE"  # -> rebase and re-verify, not a logic bug
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"          # resumable; the work is not wrong
    NEEDS_HUMAN = "NEEDS_HUMAN"                  # -> stop and escalate
    # Stopped by a person, not by a fault. Distinct from INTERRUPTED (the
    # orchestrator failed to supervise), from CHECKPOINTED (carries no intent and
    # may legally be picked up again) and from CANCELLED (terminal). It also
    # routes differently everywhere it matters: the breaker ignores it, the
    # scheduler never starts it, reconciliation leaves it alone, and the
    # attention queue does not raise it.
    PAUSED = "PAUSED"                            # -> resumable, only when asked

    # Administrative
    CANCELLED = "CANCELLED"
    SUPERSEDED = "SUPERSEDED"
    REOPENED = "REOPENED"


#: States from which no further scheduling happens without human or administrative action.
#: COMPLETED is terminal but *reversible* via REOPENED (README section 18).
TERMINAL_TASK_STATES: frozenset[TaskState] = frozenset(
    {
        TaskState.COMPLETED,
        TaskState.CANCELLED,
        TaskState.SUPERSEDED,
        TaskState.FAILED,
        TaskState.AUTH_ERROR,
        TaskState.NEEDS_HUMAN,
    }
)

#: Non-terminal states that startup reconciliation must inspect (README section 18.2).
#: A task recorded in one of these may have no live process behind it.
LIVE_TASK_STATES: frozenset[TaskState] = frozenset(
    {TaskState.ASSIGNED, TaskState.RUNNING, TaskState.VERIFYING}
)

#: States a task can be resumed from by starting run N+1 off the last checkpoint.
RESUMABLE_TASK_STATES: frozenset[TaskState] = frozenset(
    {
        TaskState.CHECKPOINTED,
        TaskState.INTERRUPTED,
        TaskState.QUOTA_EXHAUSTED,
        TaskState.BUDGET_EXCEEDED,
        TaskState.TEST_FAILURE,
        TaskState.NO_CHECKS,
        TaskState.INTEGRATION_FAILURE,
        TaskState.CONFLICT,
        # Resumable, but only ever on purpose: nothing schedules a paused task,
        # and `continue` is the deliberate act that names the agent taking over.
        TaskState.PAUSED,
    }
)

#: Deliberate stops. Two intents, one field, because a pause and a cancel racing
#: each other must resolve to one outcome rather than to both.
class StopIntent(StrEnum):
    PAUSE = "pause"
    CANCEL = "cancel"



class RunState(StrEnum):
    """One attempt by one agent."""

    STARTING = "STARTING"
    RUNNING = "RUNNING"
    TERMINATING = "TERMINATING"
    FINISHED = "FINISHED"


#: Run states with no ending recorded yet. A run sitting in one of these either
#: has a live process behind it or is the wreckage of one that died without
#: closing itself - and those two need telling apart before anything else.
OPEN_RUN_STATES: frozenset[RunState] = frozenset(
    {RunState.STARTING, RunState.RUNNING, RunState.TERMINATING}
)


class ExitClass(StrEnum):
    """Normalized exit classification.

    Every adapter must map its agent's real-world exit (stream markers, exit codes,
    stderr patterns) onto exactly one of these. The orchestrator never sees a raw
    exit code. Adapters record the raw signal alongside in `run.exit_detail`.
    """

    SUCCESS = "SUCCESS"
    QUOTA_LIMIT = "QUOTA_LIMIT"
    AUTH_ERROR = "AUTH_ERROR"
    CRASH = "CRASH"
    TIMEOUT = "TIMEOUT"
    CANCELLED = "CANCELLED"
    # Its own member rather than a flavour of CANCELLED, because the two route to
    # different task states and only one of them is terminal.
    PAUSED = "PAUSED"
    VERIFICATION_FAILURE = "VERIFICATION_FAILURE"


#: How a normalized exit maps onto the task's next state. Handoff and retry read this.
EXIT_TO_TASK_STATE: dict[ExitClass, TaskState] = {
    ExitClass.SUCCESS: TaskState.VERIFYING,
    ExitClass.QUOTA_LIMIT: TaskState.QUOTA_EXHAUSTED,
    ExitClass.AUTH_ERROR: TaskState.AUTH_ERROR,
    ExitClass.CRASH: TaskState.INTERRUPTED,
    ExitClass.TIMEOUT: TaskState.BUDGET_EXCEEDED,
    ExitClass.CANCELLED: TaskState.CANCELLED,
    ExitClass.PAUSED: TaskState.PAUSED,
    ExitClass.VERIFICATION_FAILURE: TaskState.TEST_FAILURE,
}


#: What each deliberate stop means once the run has actually stopped. Going
#: through ExitClass rather than writing the task state directly keeps one rule
#: true: a run's ending decides the task's next state, whoever caused the ending.
STOP_INTENT_EXIT: dict[StopIntent, ExitClass] = {
    StopIntent.PAUSE: ExitClass.PAUSED,
    StopIntent.CANCEL: ExitClass.CANCELLED,
}

#: Where each intent leaves the task. Derived from the two maps above rather
#: than written out again: a stop routes through its ExitClass like every other
#: ending, and a second hand-maintained list is a second thing to get wrong.
STOP_INTENT_STATE: dict[StopIntent, TaskState] = {
    intent: EXIT_TO_TASK_STATE[exit_class]
    for intent, exit_class in STOP_INTENT_EXIT.items()
}

#: Exits that a person chose. They are not faults, so the global breaker must not
#: count them - three deliberate pauses would otherwise halt all scheduling.
DELIBERATE_EXITS: frozenset[ExitClass] = frozenset(
    {ExitClass.CANCELLED, ExitClass.PAUSED}
)

#: Exits the global consecutive-failure breaker must not count.
#:
#: The breaker exists for a *systemic* fault - the one thing no agent can fix, so
#: continuing would spend quota on a wall (section 18.1). It therefore asks one
#: question of every ending: is this evidence of that? Two unlike endings answer
#: no, which is why they share one set:
#:
#:   a person chose it        DELIBERATE_EXITS - cancel, pause
#:   an account ran dry       QUOTA_LIMIT
#:
#: A quota rejection is the *opposite* of systemic: the work is not wrong and
#: another account can pick it up, which is exactly why section 10.2 says
#: exhausting one provider degrades throughput rather than halting the graph.
#: Counting it meant one account hitting its wall halted every unrelated task -
#: and because the streak only clears on a success the breaker cannot produce,
#: that halt outlived the quota condition by as long as nobody ran `budget reset`.
#:
#: AUTH_ERROR is deliberately absent: a broken credential fails every task once
#: and looks like bad luck to any per-task cap, which is the fault this breaker
#: was built to catch.
NOT_SYSTEMIC_EXITS: frozenset[ExitClass] = DELIBERATE_EXITS | {ExitClass.QUOTA_LIMIT}


class EdgeKind(StrEnum):
    """Task-to-task relationships. Dependencies and file conflicts are one graph
    (README section 9.2), so CONFLICTS_WITH lives here rather than in its own table."""

    DEPENDS_ON = "DEPENDS_ON"
    SPAWNED_BY = "SPAWNED_BY"
    CONFLICTS_WITH = "CONFLICTS_WITH"
    SUPERSEDES = "SUPERSEDES"
    REOPENS = "REOPENS"


class ScopeMode(StrEnum):
    """How a file entry constrains an agent, enforced at the tool boundary
    (README section 10.1)."""

    READ = "READ"
    WRITE = "WRITE"
    DENY = "DENY"


class Intent(StrEnum):
    """What an agent is asking to do to a path when the tool boundary is consulted.

    Separate from ScopeMode because a rule and a request are not the same thing: a
    WRITE rule grants both intents, a READ rule grants only one.
    """

    READ = "READ"
    WRITE = "WRITE"


class EventKind(StrEnum):
    """Run event log (README section 19.1).

    Checkpoints are folds over these, so anything a resuming agent needs to know
    must be captured here *as it happens* - never reconstructed from a dying agent.
    """

    RUN_STARTED = "RUN_STARTED"
    PROMPT_SENT = "PROMPT_SENT"
    FILE_READ = "FILE_READ"
    FILE_EDITED = "FILE_EDITED"
    COMMAND_RUN = "COMMAND_RUN"
    TEST_RUN = "TEST_RUN"
    DECISION = "DECISION"
    SCOPE_DENIED = "SCOPE_DENIED"
    BLOCKER = "BLOCKER"
    COMMIT = "COMMIT"
    TOKEN_USAGE = "TOKEN_USAGE"
    HEARTBEAT = "HEARTBEAT"
    BUDGET_WARNING = "BUDGET_WARNING"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    CHECKPOINT_WRITTEN = "CHECKPOINT_WRITTEN"
    RUN_ENDED = "RUN_ENDED"
    # The agent's final answer was recorded. A marker only: the text lives on
    # `run.output`, because this log is pushed to every live socket and a report
    # can be long. Not folded into checkpoints - it is a deliverable, not state.
    RESULT = "RESULT"
    # Deliberate human acts on a task, recorded so Activity can show them and
    # so a checkpoint fold has the reason in the log rather than nowhere.
    TASK_PAUSED = "TASK_PAUSED"
    TASK_RESUMED = "TASK_RESUMED"


#: What a verification row says when the project configures no checks. Shared:
#: the judge writes it and the v9 -> v10 migration matches on it.
NO_CHECKS_REASON = "no verification commands are configured for this project"


class VerificationKind(StrEnum):
    """Which gate produced a verification record (README sections 11.4, 11.6)."""

    BASELINE = "BASELINE"
    TASK = "TASK"
    INTEGRATION = "INTEGRATION"


class CheckKind(StrEnum):
    """A single command in the verification contract."""

    TEST = "TEST"
    LINT = "LINT"
    TYPECHECK = "TYPECHECK"
    BUILD = "BUILD"
    E2E = "E2E"


class CommandSource(StrEnum):
    """Whether a verification command was auto-detected or set by the developer.
    Configured always wins over detected."""

    DETECTED = "DETECTED"
    CONFIGURED = "CONFIGURED"


class RiskTier(StrEnum):
    """Merge routing (README section 11.5)."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class MemoryKind(StrEnum):
    """Durable memory stores only what cannot be re-derived from the repo
    (README section 12.1)."""

    DECISION = "DECISION"
    CONSTRAINT = "CONSTRAINT"
    GOTCHA = "GOTCHA"
    CONVENTION = "CONVENTION"
    ARCHITECTURE = "ARCHITECTURE"


class WorkspaceState(StrEnum):
    """Worktree lifecycle (README section 11.3)."""

    PROVISIONING = "PROVISIONING"
    READY = "READY"
    IN_USE = "IN_USE"
    RELEASED = "RELEASED"
    RECLAIMED = "RECLAIMED"


class ContextKind(StrEnum):
    """What kind of thing the user attached to a task.

    Three members because the *user* distinguishes three things when they attach
    something, and because each reaches the agent differently: a directory is a
    region to read around in, a file is a specific thing to read, and a document
    is reference material that is usually not source at all. The orchestrator
    treats a FILE and a DOCUMENT identically when enforcing scope - the split
    exists so the prompt and the UI can say which is which rather than presenting
    a requirements PDF as if it were code.
    """

    DIRECTORY = "DIRECTORY"
    FILE = "FILE"
    DOCUMENT = "DOCUMENT"


# ---------------------------------------------------------------------------
# Conversation (schema v5)
#
# A thread is the durable interactive counterpart to a task: the task survives
# the agent via its checkpoint, the thread survives the *model* via its
# messages. Both are PEGASUS's, neither is a vendor's.
# ---------------------------------------------------------------------------


class MessageRole(StrEnum):
    """Who a message is from.

    SYSTEM is a real stored role rather than a field on the thread because an
    operator instruction issued mid-conversation belongs at the point in the
    transcript where it was issued - moving it to a thread-level field would
    silently re-apply it to turns that happened before anybody asked for it.
    """

    USER = "USER"
    ASSISTANT = "ASSISTANT"
    SYSTEM = "SYSTEM"


class BlockKind(StrEnum):
    """The normalized content block types a message can carry.

    This is PEGASUS's format, not a vendor's. Provider adapters translate into it
    on the way in and out of it on the way out; nothing above the model router
    sees a vendor's shape. The set is deliberately the union of what the
    supported providers can express, so a translation loses nothing it could
    have kept.
    """

    TEXT = "TEXT"
    THINKING = "THINKING"
    TOOL_USE = "TOOL_USE"
    TOOL_RESULT = "TOOL_RESULT"
    IMAGE = "IMAGE"
    FILE = "FILE"
    CODE = "CODE"


#: Blocks that are bound to the model that produced them and must be dropped
#: when the conversation is replayed to a different one.
#:
#: Thinking blocks carry provider-side signatures and are only valid for the
#: model that emitted them; replaying them cross-model is at best ignored and at
#: worst a 400. Dropping is done at *serialization* time, never at storage time -
#: the transcript keeps everything, because switching back to the original model
#: must restore what that model wrote.
MODEL_BOUND_BLOCKS: frozenset[BlockKind] = frozenset({BlockKind.THINKING})


class TurnState(StrEnum):
    """Lifecycle of one assistant turn.

    A turn is interactive and short-lived, so unlike a run it has no heartbeat
    and no reconciliation: a turn that did not finish is simply FAILED, and the
    user asks again. What it does share with a run is that an ending is always
    recorded - a turn that vanishes without a row is the failure that cannot be
    diagnosed.
    """

    STREAMING = "STREAMING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class RuntimeState(StrEnum):
    """Lifecycle of one long-lived CLI process serving one thread's provider.

    Not a turn and not a run. A process outlives many turns, and the thread's
    continuity outlives the process: STOPPED and CRASHED keep the native session
    id (in `thread_provider_session`), so the next turn restarts and resumes.
    """

    CREATED = "CREATED"
    STARTING = "STARTING"
    #: Spawned and accepting input; no turn has been sent yet.
    READY = "READY"
    RUNNING = "RUNNING"
    #: Between turns, warm.
    IDLE = "IDLE"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    #: Exited without being asked to.
    CRASHED = "CRASHED"


#: States in which a process exists and may be written to.
LIVE_RUNTIME_STATES: frozenset[RuntimeState] = frozenset(
    {RuntimeState.READY, RuntimeState.RUNNING, RuntimeState.IDLE}
)


class ModelSource(StrEnum):
    """Where a model registry row came from.

    Same rule as everywhere else in PEGASUS: detection suggests, configuration
    decides. A BUILTIN row is a shipped default and may be replaced wholesale on
    upgrade; DISCOVERED came from a provider's own models endpoint; CONFIGURED
    was entered by a person and is never overwritten by either.
    """

    BUILTIN = "BUILTIN"
    DISCOVERED = "DISCOVERED"
    CONFIGURED = "CONFIGURED"
