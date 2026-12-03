"""Typed views over the state rows.

These are read models: the store returns them, callers do not construct them to
write. JSON columns are decoded here so no caller has to know a column is text.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Iterable, Self
from sqlite3 import Row

from pydantic import BaseModel, Field

from .enums import (
    BlockKind,
    ContextKind,
    CheckKind,
    CommandSource,
    EdgeKind,
    ExitClass,
    MemoryKind,
    MessageRole,
    ModelSource,
    RiskTier,
    RunState,
    ScopeMode,
    StopIntent,
    TaskState,
    TurnState,
    VerificationKind,
    WorkspaceState,
)


def _json(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    return json.loads(raw)


class Project(BaseModel):
    id: int
    name: str
    repo_path: str
    default_branch: str
    stack: dict[str, Any] = Field(default_factory=dict)
    provision_profile: dict[str, Any] = Field(default_factory=dict)
    task_seq: int = 0
    thread_seq: int = 0
    created_at: str
    updated_at: str
    hidden_at: str | None = None
    #: Which tier's store this project was read from (docs/PLAN-ACCOUNTS-AND-TIERS.md).
    #: Not a column: a project's tier is *where it is stored*, so nothing can
    #: relabel one by editing a row. Filled in by `Store`.
    tier: str = "personal"

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        d["stack"] = _json(d.get("stack"), {})
        d["provision_profile"] = _json(d.get("provision_profile"), {})
        return cls(**d)


class VerificationCommand(BaseModel):
    id: int
    project_id: int
    kind: CheckKind
    command: str
    working_dir: str | None = None
    timeout_seconds: int = 1800
    source: CommandSource
    enabled: bool = True
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


class Provider(BaseModel):
    id: int
    name: str
    account_label: str = "default"
    max_concurrent: int = 1
    daily_token_budget: int | None = None
    daily_cost_budget: float | None = None
    reports_usage: bool = False
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


class Agent(BaseModel):
    id: int
    name: str
    adapter: str
    provider_id: int
    version: str | None = None
    capabilities: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        d["capabilities"] = _json(d.get("capabilities"), {})
        return cls(**d)


class Task(BaseModel):
    """The durable unit of work. Owns lifecycle, scope, objective and budget, and
    survives every agent that touches it (README section 17.1)."""

    id: int
    project_id: int
    ref: str
    title: str
    objective: str = ""
    state: TaskState
    risk_tier: RiskTier = RiskTier.LOW
    branch: str | None = None
    base_commit: str | None = None
    max_wall_seconds: int | None = None
    max_retries: int = 2
    max_tokens: int | None = None
    max_cost: float | None = None
    attempt_count: int = 0
    #: A deliberate stop a person asked for and that has not completed yet.
    #: None almost always; briefly 'pause' or 'cancel' while a run winds down.
    stop_requested: StopIntent | None = None
    stop_requested_by: str | None = None
    stop_requested_at: str | None = None
    #: The conversation this task came out of, when it did (schema v12).
    origin_thread_id: int | None = None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


class TaskEdge(BaseModel):
    id: int
    from_task_id: int
    to_task_id: int
    kind: EdgeKind
    reason: str | None = None
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


class TaskFile(BaseModel):
    id: int
    task_id: int
    path_glob: str
    mode: ScopeMode
    predicted: bool = True
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


class TaskContext(BaseModel):
    """Something the requester attached to a task.

    The answer to "what exactly did I give the agent?", kept separately from the
    predicted write scope so that widening scope later cannot rewrite the record
    of what a person actually pointed at.
    """

    id: int
    task_id: int
    kind: ContextKind
    path: str
    label: str = ""
    note: str = ""
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> "TaskContext":
        return cls(**dict(row))


class Workspace(BaseModel):
    id: int
    project_id: int
    task_id: int | None = None
    path: str
    branch: str | None = None
    state: WorkspaceState
    provisioned_at: str | None = None
    provision_seconds: float | None = None
    disk_bytes: int | None = None
    last_used_at: str | None = None
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


class Run(BaseModel):
    """One attempt by one agent. Owns agent identity, pid, exit classification,
    token usage and the event log - none of which belong on the task."""

    id: int
    task_id: int
    agent_id: int
    workspace_id: int | None = None
    attempt: int
    resumed_from: int | None = None
    state: RunState
    pid: int | None = None
    heartbeat_at: str | None = None
    started_at: str
    ended_at: str | None = None
    exit_class: ExitClass | None = None
    exit_detail: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class Event(BaseModel):
    id: int
    run_id: int
    seq: int
    ts: str
    kind: str
    payload: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        d["payload"] = _json(d.get("payload"), {})
        return cls(**d)


class Checkpoint(BaseModel):
    """A fold over run events [from_seq, to_seq]. Excludes conversation history and
    the repository itself (README section 19)."""

    id: int
    task_id: int
    run_id: int
    from_seq: int
    to_seq: int
    phase: str | None = None
    summary: str = ""
    done: list[str] = Field(default_factory=list)
    undone: list[str] = Field(default_factory=list)
    files_changed: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    git_state: dict[str, Any] = Field(default_factory=dict)
    test_state: dict[str, Any] = Field(default_factory=dict)
    memory_refs: list[int] = Field(default_factory=list)
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        for key, default in (
            ("done", []),
            ("undone", []),
            ("files_changed", []),
            ("blockers", []),
            ("memory_refs", []),
            ("git_state", {}),
            ("test_state", {}),
        ):
            d[key] = _json(d.get(key), default)
        return cls(**d)


class Decision(BaseModel):
    """A durable task-level choice, independent of the run that recorded it."""

    id: int
    task_id: int
    run_id: int | None = None
    statement: str
    rationale: str = ""
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


class ScopeDenial(BaseModel):
    """A denied tool call, flattened out of the run event log.

    Reported rather than merely blocked: repeated denials against one task's files
    are the signal that the decomposition was wrong (README section 10.1).
    """

    task_id: int
    task_ref: str
    run_id: int
    ts: str
    path: str
    intent: str
    reason: str
    #: The shell command, when a shell call was refused rather than an edit.
    command: str | None = None

    @classmethod
    def from_row(cls, row: Row) -> Self:
        payload = _json(row["payload"], {})
        return cls(
            task_id=row["task_id"],
            task_ref=row["ref"],
            run_id=row["run_id"],
            ts=row["ts"],
            path=payload.get("path", ""),
            intent=payload.get("intent", ""),
            reason=payload.get("reason", ""),
            command=payload.get("command"),
        )


class Baseline(BaseModel):
    """What the repository's checks did at one commit, before any agent touched it.

    Verification is judged against this, never against absolute green (README
    section 11.6): target repositories are routinely already red, and a task is
    blamed only for tests that were passing here and are failing now.

    The runner that populates `failing` lands at build step 12. Until then rows can
    be recorded from any source - the schema and the comparison below do not care
    who ran the suite.
    """

    id: int
    project_id: int
    commit_sha: str
    captured_at: str
    duration_seconds: float | None = None
    failing: list[str] = Field(default_factory=list)
    totals: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        d["failing"] = _json(d.get("failing"), [])
        d["totals"] = _json(d.get("totals"), {})
        return cls(**d)

    def classify(self, failing_now: Iterable[str]) -> dict[str, list[str]]:
        """Split a later run's failures against this baseline.

        `newly_failing` is the only set that blames the task. `still_failing` was
        already red and is not its fault; `newly_passing` means it fixed something
        incidentally, which is worth surfacing rather than discarding.
        """
        now = set(failing_now)
        before = set(self.failing)
        return {
            "newly_failing": sorted(now - before),
            "still_failing": sorted(now & before),
            "newly_passing": sorted(before - now),
        }


class Verification(BaseModel):
    """One judgement of a task's work against a baseline (README section 11.6).

    `passed` is decided by `newly_failing` being empty, not by the suite being
    green: target repositories are routinely already red, and a task is blamed
    only for checks that were passing at its base commit and are failing now.
    """

    id: int
    task_id: int
    run_id: int | None = None
    baseline_id: int | None = None
    kind: VerificationKind
    commit_sha: str | None = None
    passed: bool | None = None
    newly_failing: list[str] = Field(default_factory=list)
    still_failing: list[str] = Field(default_factory=list)
    newly_passing: list[str] = Field(default_factory=list)
    flaky: list[str] = Field(default_factory=list)
    duration_seconds: float | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        for column in ("newly_failing", "still_failing", "newly_passing", "flaky"):
            d[column] = _json(d.get(column), [])
        d["detail"] = _json(d.get("detail"), {})
        if d.get("passed") is not None:
            d["passed"] = bool(d["passed"])
        return cls(**d)


class Review(BaseModel):
    """The merge gate for one task (README section 11.5).

    Risk-tiered on purpose: making a human approve every trivial verified change
    is how a review gate stops being read at all, and then a genuinely risky
    change passes with the rest.
    """

    id: int
    task_id: int
    risk_tier: RiskTier
    required_human: bool = False
    approved_by: str | None = None
    approved_at: str | None = None
    notes: str = ""
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        d["required_human"] = bool(d.get("required_human"))
        return cls(**d)

    @property
    def approved(self) -> bool:
        return self.approved_at is not None


class Memory(BaseModel):
    id: int
    project_id: int
    kind: MemoryKind
    statement: str
    detail: str = ""
    confidence: float = 0.5
    source_task_id: int | None = None
    source_run_id: int | None = None
    source_commit: str | None = None
    source_paths: list[str] = Field(default_factory=list)
    invalidated_at: str | None = None
    invalidated_reason: str | None = None
    #: NULL means proposed: a conversation suggested it and nobody has agreed.
    #: A proposal is never retrieved into a context packet.
    confirmed_at: str | None = None
    confirmed_by: str | None = None
    proposed_by: str | None = None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        d["source_paths"] = _json(d.get("source_paths"), [])
        return cls(**d)

    @property
    def is_live(self) -> bool:
        return self.invalidated_at is None

    @property
    def is_confirmed(self) -> bool:
        return self.confirmed_at is not None

    @property
    def is_proposal(self) -> bool:
        """Suggested by a conversation, not yet vouched for by anyone."""
        return self.confirmed_at is None and self.invalidated_at is None


class MemoryEdge(BaseModel):
    """A relation between two durable facts.

    Plain rows rather than a graph database: the relations that matter here are
    few and the queries are shallow, and a vector or graph backend can be added
    later without changing what is stored (README section 15).
    """

    id: int
    from_memory_id: int
    to_memory_id: int
    relation: str
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


# ---------------------------------------------------------------------------
# Conversation (schema v5)
# ---------------------------------------------------------------------------


class ContentBlock(BaseModel):
    """One piece of a message, in PEGASUS's normalized format.

    This is the type provider adapters translate into and out of, and the reason
    a conversation can change model without losing itself. It is deliberately a
    superset rather than a lowest common denominator: a block a target provider
    cannot express is dropped at serialization time by that provider's adapter,
    which is a decision made with knowledge of the target - unlike storing less
    in the first place, which throws the information away for everyone.

    Only `kind` is required. Which of the remaining fields carries meaning
    depends on the kind, and a reader should ask `kind` before reading anything
    else:

        TEXT / THINKING   `text`
        CODE              `text`, `language`
        TOOL_USE          `tool_name`, `tool_input`, `tool_id`
        TOOL_RESULT       `tool_id`, `content`, `is_error`, `denied`
        IMAGE / FILE      `media_type`, and one of `data` or `path`
    """

    kind: BlockKind
    text: str | None = None
    language: str | None = None
    tool_id: str | None = None
    tool_name: str | None = None
    tool_input: dict[str, Any] = Field(default_factory=dict)
    content: str | None = None
    is_error: bool = False
    #: True when *scope* refused the call, rather than the call going wrong.
    #:
    #: A first-class field rather than a `meta` entry, because `meta` is opaque
    #: provider state and this is PEGASUS's own judgement about its own boundary.
    #: `ToolOutcome.denied` has always carried it and said it existed "so the UI
    #: can render it as a boundary rather than as a bug" - but it was dropped
    #: when the result block was built, so nothing above the gateway could tell
    #: a refusal apart from a failure. A denial is not an error in the model's
    #: work; it is the product saying no, and the two need different words.
    denied: bool = False
    media_type: str | None = None
    data: str | None = None
    path: str | None = None
    #: Opaque provider state (signatures, vendor block ids). Never interpreted by
    #: PEGASUS and never replayed to a model other than the one that produced it.
    meta: dict[str, Any] = Field(default_factory=dict)


class Model(BaseModel):
    """A registry entry: something messages can be sent to.

    Distinct from `Agent`, which is a CLI runtime. The UI reads this rather than
    carrying a hardcoded list, so adding a model is a row, not a release.
    """

    id: int
    key: str
    provider_id: int
    display_name: str
    context_window: int | None = None
    max_output: int | None = None
    input_price: float | None = None
    output_price: float | None = None
    capabilities: dict[str, Any] = Field(default_factory=dict)
    source: ModelSource = ModelSource.BUILTIN
    enabled: bool = True
    sort_order: int = 0
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        d["capabilities"] = _json(d.get("capabilities"), {})
        return cls(**d)

    def cost_for(self, input_tokens: int, output_tokens: int) -> float:
        """Price a turn. Zero when the registry has no prices rather than a
        guess: a wrong number shown as money is worse than no number."""
        rate_in = self.input_price or 0.0
        rate_out = self.output_price or 0.0
        return (input_tokens * rate_in + output_tokens * rate_out) / 1_000_000


class Thread(BaseModel):
    """A conversation. Owns continuity; the model is replaceable."""

    id: int
    project_id: int
    ref: str
    title: str = ""
    model_key: str | None = None
    workspace_id: int | None = None
    msg_seq: int = 0
    #: A runtime provider's own session id. Metadata, never authority.
    provider_session: str | None = None
    #: The account this chat answers as (schema v15); None means the tier's default.
    account_key: str | None = None
    archived_at: str | None = None
    pinned_at: str | None = None
    title_source: str = ""
    #: The automatic prompt coach here (v17): "" follows the setting, "off" is off.
    coach: str = ""
    #: Automatic fallback on a usage limit (v18): "" off, "on" on.
    fallback: str = ""
    #: This chat's fallback model; None follows the setting.
    fallback_model: str | None = None
    #: How edits are decided here (v19): "ask", "auto" or "plan".
    permission_mode: str = "auto"
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None


class ProviderSession(BaseModel):
    """One runtime provider's native session for a thread. Metadata, never authority."""

    id: int
    thread_id: int
    provider: str
    #: Whose login holds the native session; '' for a provider with no account.
    account_key: str = ""
    provider_session_id: str | None = None
    #: How far into PEGASUS's transcript this native session has been brought.
    last_seen_message_seq: int = 0
    #: Digest of the context packet it last received.
    context_digest: str | None = None
    last_used_at: str | None = None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


class Message(BaseModel):
    """One turn, stored in the normalized block format.

    `model_key` and `provider` are plain strings on purpose - see the schema
    comment. A transcript must keep saying what answered it after the registry
    row is gone.
    """

    id: int
    thread_id: int
    seq: int
    role: MessageRole
    content: list[ContentBlock] = Field(default_factory=list)
    model_key: str | None = None
    provider: str | None = None
    #: The AI account that answered (pegasus/accounts.py), schema v14. A plain
    #: string like `model_key`: history outlives a removed account. NULL for
    #: user turns, API providers and every turn before v14.
    account_key: str | None = None
    state: TurnState = TurnState.COMPLETED
    stop_reason: str | None = None
    error: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost: float = 0.0
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        d = dict(row)
        d["content"] = [
            ContentBlock(**block) for block in _json(d.get("content"), [])
        ]
        return cls(**d)

    @property
    def text(self) -> str:
        """The readable part, for titles, search and logs. Never the whole
        message - tool calls and thinking are not prose."""
        return "\n".join(
            b.text for b in self.content if b.kind is BlockKind.TEXT and b.text
        )

    def blocks(self, kind: BlockKind) -> list[ContentBlock]:
        return [b for b in self.content if b.kind is kind]


class ThreadContext(BaseModel):
    """Something the person attached to a conversation. The thread-scoped twin
    of `TaskContext`, and read the same way by the context builder."""

    id: int
    thread_id: int
    kind: ContextKind
    path: str
    label: str = ""
    note: str = ""
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


class ThreadFile(BaseModel):
    """What a conversation may write.

    Carries `path_glob` and `mode` under the same names as `TaskFile`, which is
    not incidental: `ScopePolicy.from_scope` reads exactly those two attributes,
    so a thread's scope is decided by the same policy engine as a task's with no
    second implementation and no adapter between them.
    """

    id: int
    thread_id: int
    path_glob: str
    mode: ScopeMode
    #: Who widened the scope. A grant is a decision a person made, and a record
    #: of "the model may edit src/" with nobody's name on it is not one.
    granted_by: str = ""
    created_at: str

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(**dict(row))


def utcnow() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
