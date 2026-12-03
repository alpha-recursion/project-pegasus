"""The settings a person may actually change, and what reads each one.

The `setting` table has always been a free-form key/value store: anything could
be written to it and nothing said which keys were real. That is workable for code
- the reader supplies the default at the call site - and useless for a UI, which
has to know what exists, what it means, what a legal value is, and, most
importantly, **whether changing it changes anything**.

So this module is a registry rather than a wrapper. Every entry names the module
and the line that reads the key, and there is a test that asserts each key is
read somewhere in `pegasus/`. A setting nobody reads is a control that lies to the
person adjusting it, which is worse than an absent control: the absent one sends
them to look for the real lever.

Three rules the registry encodes:

**A setting is global unless the schema says otherwise.** The `setting` table is
keyed by name alone, with no project column, so `max_parallel_tasks` is a
machine-wide cap and not a per-project one. Presenting it under a project would
be inventing a scope the storage does not have; the UI says "applies to every
project" instead.

**Defaults live at the reading call site, and are mirrored here, not moved.**
Moving them would mean a caller that forgot to consult this module would silently
get `None`. Mirroring means a drift is visible - and `test_settings.py` asserts
the mirrored default matches what the reader falls back to.

**Developer settings are marked, not hidden by the backend.** The API returns
them either way with `developer_only` set; hiding is a presentation decision, and
a backend that refused to report a value would make the CLI and the dashboard
disagree about the configuration in force.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .budget import (
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_MAX_COST,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MAX_WALL_SECONDS,
)
from .db.store import Store
from .integrate import DEFAULT_INTEGRATION_BRANCH
from .scheduler import DEFAULT_MAX_PARALLEL
from .shellscope import ShellPolicy
from .worktree import DEFAULT_MAX_AGE_DAYS, DEFAULT_MAX_WORKSPACES


class SettingError(Exception):
    """A rejected write. The message names the key and what was wrong with it."""


@dataclass(frozen=True)
class SettingSpec:
    """One knob, and the evidence that it is connected to something."""

    key: str
    label: str
    help: str
    group: str
    type: str                       # "int" | "float" | "bool" | "choice" | "text" | "model"
    default: Any
    #: Where the value is consumed. Rendered in the UI under the control, so a
    #: person can check the claim rather than take it on trust.
    read_by: str
    choices: tuple[str, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    nullable: bool = False
    developer_only: bool = False
    #: Stated where it is not obvious. `require_scope_enforcement` earns one.
    warning: str = ""
    #: For type "model": the provider whose enabled models are the choices. The
    #: choices are read from the registry when described, never listed here.
    model_of: str = ""


GROUPS: dict[str, str] = {
    "chat": "Chat",
    "execution": "Execution",
    "safety": "Safety",
    "developer": "Developer",
}


SPECS: tuple[SettingSpec, ...] = (
    # ---- chat ---------------------------------------------------------------
    SettingSpec(
        key="prompt_coach",
        label="Gemini prompt coach",
        help=(
            "Before a message goes to Claude, Gemini can read it and ask a few "
            "multiple-choice questions when it is vague. 'auto' reviews prompts that "
            "look weak and adds an Improve prompt button; 'manual' keeps only the "
            "button; 'off' removes both. Gemini sees the draft, the recent "
            "conversation and the repository's file names, never file contents. "
            "Personal projects only."
        ),
        group="chat",
        type="choice",
        default="auto",
        read_by="coach.availability",
        choices=("auto", "manual", "off"),
    ),
    SettingSpec(
        key="prompt_coach_timeout",
        label="Automatic coach wait (seconds)",
        help=(
            "How long an automatically reviewed message waits for Gemini before it is "
            "sent as written. A cold Gemini CLI review measured 11 to 15 seconds. You can "
            "always skip the wait. The Improve prompt button waits up to a minute."
        ),
        group="chat",
        type="float",
        default=20.0,
        read_by="coach.review",
        minimum=3.0,
        maximum=60.0,
    ),
    SettingSpec(
        key="fallback_from_claude_code",
        label="When Claude hits its usage limit, continue on",
        help=(
            "Used by chats that have automatic fallback turned on (the chat's menu). "
            "The turn is sent again on this Gemini model and the chat stays on it until "
            "you switch back. A chat can choose its own model instead. Empty picks one "
            "automatically. Never switches accounts. Personal projects only."
        ),
        group="chat",
        type="model",
        default=None,
        read_by="fallback.target_for",
        nullable=True,
        model_of="gemini_cli",
    ),
    SettingSpec(
        key="fallback_from_gemini_cli",
        label="When Gemini hits its usage limit, continue on",
        help=(
            "The same, the other way round: the Claude model a chat with fallback on "
            "continues on. Empty picks Claude Sonnet."
        ),
        group="chat",
        type="model",
        default=None,
        read_by="fallback.target_for",
        nullable=True,
        model_of="claude_code",
    ),
    # ---- execution --------------------------------------------------------
    SettingSpec(
        key="max_parallel_tasks",
        label="Tasks running at once",
        help=(
            "The most agents the scheduler will have working simultaneously on this "
            "machine. Parallelism spends the same provider quota that continuity is "
            "meant to protect, so higher is not simply better."
        ),
        group="execution",
        type="int",
        default=DEFAULT_MAX_PARALLEL,
        read_by="scheduler.frontier",
        minimum=1,
        maximum=32,
    ),
    SettingSpec(
        key="default_max_tokens",
        label="Token budget per run",
        help=(
            "Applied to a task that does not set its own. Hitting it stops the run as "
            "BUDGET_EXCEEDED, which is resumable - the work is not wrong, it ran out of "
            "room. Leave empty for no limit."
        ),
        group="execution",
        type="int",
        default=DEFAULT_MAX_TOKENS,
        read_by="budget.limits_for",
        minimum=0,
        nullable=True,
    ),
    SettingSpec(
        key="default_max_wall_seconds",
        label="Time budget per run (seconds)",
        help="Wall-clock ceiling for one attempt when the task sets none of its own.",
        group="execution",
        type="int",
        default=DEFAULT_MAX_WALL_SECONDS,
        read_by="budget.limits_for",
        minimum=0,
        nullable=True,
    ),
    SettingSpec(
        key="default_max_cost",
        label="Cost budget per run",
        help="Spend ceiling for one attempt, in dollars. Empty means no limit.",
        group="execution",
        type="float",
        default=DEFAULT_MAX_COST,
        read_by="budget.limits_for",
        minimum=0,
        nullable=True,
    ),
    SettingSpec(
        key="max_consecutive_failures",
        label="Halt scheduling after this many failures in a row",
        help=(
            "A systemic fault is the one thing no agent can fix, so scheduling stops "
            "rather than burning quota on it. Cancelled and paused runs do not count. "
            "Clearing a tripped breaker is a separate, deliberate act."
        ),
        group="execution",
        type="int",
        default=DEFAULT_MAX_CONSECUTIVE_FAILURES,
        read_by="budget.status / budget.breaker",
        minimum=0,
        maximum=100,
    ),
    # ---- safety -----------------------------------------------------------
    SettingSpec(
        key="require_scope_enforcement",
        label="Only run agents that can enforce file scope",
        help=(
            "File scope is what makes parallel agents safe: an edit outside a task's "
            "declared paths is refused as the agent makes it. An agent whose CLI offers "
            "no permission hook cannot deliver that, and is refused at launch."
        ),
        group="safety",
        type="bool",
        default=True,
        read_by="adapters.base.AgentRunner.preflight",
        warning=(
            "Turning this off lets an agent that cannot be intercepted write anywhere "
            "in its worktree. It is the deliberate override, not a convenience."
        ),
    ),
    SettingSpec(
        key="strict_reads",
        label="Restrict reads to declared scope",
        help=(
            "Off by default: an agent has to read the surrounding code to make a correct "
            "edit, and a read cannot collide with another task. Turn it on for a "
            "repository where reading is itself sensitive."
        ),
        group="safety",
        type="bool",
        default=False,
        read_by="scope.ScopePolicy.from_store",
    ),
    SettingSpec(
        key="gemini_cli_skip_permissions",
        label="Let Gemini CLI write without asking",
        help=(
            "Gemini CLI runs headless, where it refuses every file write outside the "
            "system temp directory on its own, whatever paths a conversation allows. "
            "On, it is started with --dangerously-skip-permissions and its edits land. "
            "Applies to every project; takes effect on the next Gemini CLI turn."
        ),
        group="safety",
        type="bool",
        default=False,
        read_by="conversation.ConversationEngine.respond",
        warning=(
            "Nothing then limits where Gemini CLI writes - not the conversation's allowed "
            "paths, not the repository, not PEGASUS. It can edit any file this account can, "
            "and its shell commands run unchecked. Leave off unless you are watching."
        ),
    ),
    SettingSpec(
        key="shell_policy",
        label="Shell command policy",
        help=(
            "'guarded' refuses a shell write whose target is outside scope and refuses "
            "commands that smuggle code through an argument, while still allowing the "
            "project's own tests to run. 'strict' additionally refuses programs that "
            "could write anywhere - which includes the test runner. 'off' removes the "
            "boundary. None of the three is a sandbox; see docs/BASH-SCOPE.md."
        ),
        group="safety",
        type="choice",
        default=ShellPolicy.GUARDED.value,
        read_by="scope.ScopePolicy.from_store",
        choices=tuple(p.value for p in ShellPolicy),
    ),
    # ---- developer --------------------------------------------------------
    SettingSpec(
        key="integration_branch",
        label="Integration branch",
        help=(
            "Where a verified task is merged and re-verified. Reaching COMPLETED means "
            "merged here - never that anything reached the default branch."
        ),
        group="developer",
        type="text",
        default=DEFAULT_INTEGRATION_BRANCH,
        read_by="integrate.IntegrationGate.branch",
        developer_only=True,
    ),
    SettingSpec(
        key="branch_prefix",
        label="Task branch prefix",
        help="Every task branch is named under this prefix.",
        group="developer",
        type="text",
        default="pegasus",
        read_by="worktree.WorktreeManager.prefix",
        developer_only=True,
    ),
    SettingSpec(
        key="retention_max_workspaces",
        label="Worktrees kept",
        help=(
            "Reclaiming a worktree deletes a scratch directory, never a branch - git "
            "owns the code and nothing here destroys commits."
        ),
        group="developer",
        type="int",
        default=DEFAULT_MAX_WORKSPACES,
        read_by="worktree.WorktreeManager.gc",
        minimum=1,
        developer_only=True,
    ),
    SettingSpec(
        key="retention_max_age_days",
        label="Worktree age limit (days)",
        help="How long an unused worktree survives before it is reclaimed.",
        group="developer",
        type="int",
        default=DEFAULT_MAX_AGE_DAYS,
        read_by="worktree.WorktreeManager.gc",
        minimum=1,
        developer_only=True,
    ),
)

BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in SPECS}


def _coerce(spec: SettingSpec, value: Any) -> Any:
    """Turn what arrived over JSON into what the reader expects.

    A number that arrives as the string "8" is the browser being a browser, not a
    user error; a number that arrives as "eight" is. The difference is worth
    keeping, because a rejected save has to say which of the two happened.
    """
    if value is None or value == "":
        if spec.nullable:
            return None
        raise SettingError(f"{spec.key} needs a value")

    try:
        match spec.type:
            case "int":
                coerced: Any = int(value)
            case "float":
                coerced = float(value)
            case "bool":
                if isinstance(value, str):
                    coerced = value.strip().lower() in ("1", "true", "yes", "on")
                else:
                    coerced = bool(value)
            case "model":
                # Existence is checked against the registry in `update_many`,
                # which has the store; here it is only a key.
                coerced = str(value).strip()
            case "choice":
                coerced = str(value)
                if coerced not in spec.choices:
                    raise SettingError(
                        f"{spec.key} must be one of {', '.join(spec.choices)}; got {coerced!r}"
                    )
            case _:
                coerced = str(value).strip()
                if not coerced:
                    raise SettingError(f"{spec.key} cannot be empty")
    except SettingError:
        raise
    except (TypeError, ValueError) as exc:
        raise SettingError(f"{spec.key} expects a {spec.type}; got {value!r}") from exc

    if spec.type in ("int", "float"):
        if spec.minimum is not None and coerced < spec.minimum:
            raise SettingError(f"{spec.key} cannot be below {spec.minimum:g}")
        if spec.maximum is not None and coerced > spec.maximum:
            raise SettingError(f"{spec.key} cannot be above {spec.maximum:g}")
    return coerced


def current(store: Store, spec: SettingSpec) -> Any:
    """The value in force: what was stored, or the reader's own default."""
    return store.get_setting(spec.key, spec.default)


def _warning_for(spec: SettingSpec, value: Any) -> str:
    """A setting's warning, made value-aware where the risk is in the value.

    `spec.warning` alone can only ever describe "changing this is risky" - it
    is written once, at import time, with no current value in scope. Shell
    scope's risk is the opposite shape: `guarded` and `strict` are both a
    boundary, `off` is none at all (docs/BASH-SCOPE.md), so the warning only
    belongs on the project that is actually running with `off` right now, not
    on the field in general.
    """
    if spec.key == "shell_policy" and value == "off":
        return (
            "This project has no shell-scope boundary. A shell command's writes "
            "are neither refused nor recorded, regardless of the task's declared "
            "scope. Switch to 'guarded' unless there is a specific reason to run "
            "without it."
        )
    return spec.warning


def describe(store: Store) -> dict[str, Any]:
    """Every setting, its value, and whether that value was chosen or inherited.

    `source` matters more than it looks. "detected/inherited" versus "configured"
    is the same distinction the verification commands make, and a UI that showed
    only the number would leave a person unable to tell a default they are living
    with from a decision somebody made.
    """
    stored = {spec.key: store.get_setting(spec.key, None) for spec in SPECS}
    return {
        "scope": "global",
        "note": (
            "These apply to every project on this machine. The settings table is "
            "keyed by name alone, with no project column."
        ),
        "groups": [
            {
                "key": group,
                "label": label,
                "settings": [
                    {
                        "key": spec.key,
                        "label": spec.label,
                        "help": spec.help,
                        "type": spec.type,
                        "value": stored[spec.key] if stored[spec.key] is not None else spec.default,
                        "default": spec.default,
                        "source": "CONFIGURED" if stored[spec.key] is not None else "DEFAULT",
                        "choices": list(spec.choices),
                        "minimum": spec.minimum,
                        "maximum": spec.maximum,
                        "nullable": spec.nullable,
                        "developer_only": spec.developer_only,
                        "warning": _warning_for(
                            spec,
                            stored[spec.key] if stored[spec.key] is not None else spec.default,
                        ),
                        "read_by": spec.read_by,
                        **({"model_choices": _model_choices(store, spec.model_of)} if spec.type == "model" else {}),
                    }
                    for spec in SPECS
                    if spec.group == group
                ],
            }
            for group, label in GROUPS.items()
        ],
    }


def _model_choices(store: Store, provider: str) -> list[dict[str, str]]:
    from . import fallback

    return [{"key": m.key, "display_name": m.display_name} for m in fallback.choices(store, provider)]


def _check_model(store: Store, spec: SettingSpec, value: Any) -> None:
    """A model setting must name an enabled model of its provider, or nothing."""
    if spec.type != "model" or value is None:
        return
    if value not in {c["key"] for c in _model_choices(store, spec.model_of)}:
        raise SettingError(f"{spec.key}: {value!r} is not an enabled {spec.model_of} model")


def update(store: Store, key: str, value: Any) -> Any:
    """Persist one setting and return the value now in force.

    Returns the stored value rather than an acknowledgement so a caller that
    re-renders immediately shows what the backend accepted, not what was typed.
    The UI still re-reads; this just means the two agree in the meantime.
    """
    spec = BY_KEY.get(key)
    if spec is None:
        raise SettingError(f"{key!r} is not a setting this build reads")
    coerced = _coerce(spec, value)
    _check_model(store, spec, coerced)
    store.set_setting(key, coerced)
    return current(store, spec)


def update_many(store: Store, values: dict[str, Any]) -> dict[str, Any]:
    """Apply a form's worth of changes, refusing the batch on the first bad one.

    All-or-nothing, because a partly-applied settings form leaves the person
    looking at a screen where some fields saved and some did not, with no way to
    tell which. Validation happens before any write for the same reason.
    """
    unknown = [k for k in values if k not in BY_KEY]
    if unknown:
        raise SettingError(f"not settings this build reads: {', '.join(sorted(unknown))}")
    coerced = {key: _coerce(BY_KEY[key], value) for key, value in values.items()}
    for key, value in coerced.items():
        _check_model(store, BY_KEY[key], value)
    for key, value in coerced.items():
        store.set_setting(key, value)
    return {key: current(store, BY_KEY[key]) for key in coerced}
