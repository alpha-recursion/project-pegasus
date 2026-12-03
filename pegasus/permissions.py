"""Permission modes and held tool calls (plan phase 6).

A chat decides its edits in one of three modes, stored on the thread
(`thread.permission_mode`, schema v19):

    ask   inside the grants an edit goes ahead; anything else the grants do not
          cover *pauses* and the person answers: allow once, allow the path for
          this chat (a grant), or deny. Claude Code's own default.
    auto  inside the grants an edit goes ahead; anything else is refused. How
          every chat behaved before v19, so older chats keep it.
    plan  no edit to the repository at all, and only commands that are seen to
          change nothing. The model answers with a plan; the person approves it.

Only Claude Code can be held: its `PreToolUse` hook is a process PEGASUS
starts, so it can wait. Gemini (`agy`) has no per-call callback, so for it the
mode is an instruction in the packet and nothing more - the UI says so.

**Who may approve what.** "Allow once" may exceed the grants (the owner's
decision of 2026-11-17, plan §12 Q2) - that is the point of asking - but never
the floor: a protected path (`.git`, `.env`, `.pegasus`), a path outside the
repository, a `..` escape, an explicit DENY rule and a mutating git command are
refused without a prompt, exactly as before. `askable` is that line.

**Where the answer travels.** The hook is a separate process with no line to
the page, so the database is the meeting point. `hold` writes a pending
`permission_request` and polls it; the chat socket shows pending rows; the
answer endpoint calls `answer`; the hook sees it on its next poll. Nobody
answering within `ASK_TIMEOUT_SECONDS` (five minutes, the owner's choice) is a
denial, and so is a stopped turn (`deny_pending`). A held call is never allowed
by silence.
"""

from __future__ import annotations

import os
import time
from pathlib import Path, PurePosixPath
from typing import Any

from . import shellscope
from .db.store import PERMISSION_MODES, Store
from .enums import Intent, ScopeMode
from .models import Project, Thread
from .obslog import get_logger
from .scope import Decision, ScopePolicy, ShellPolicy, decide_command, normalize

log = get_logger("permissions")

MODES = PERMISSION_MODES
DEFAULT_MODE = "ask"

#: How long a held call waits for the person (owner, 2026-11-17).
ASK_TIMEOUT_SECONDS = 300.0
#: How often the hook re-reads its request. A person's click is seen within this.
POLL_SECONDS = 0.25
#: Claude Code's own deadline for the hook process. Its default (60 s) would kill
#: a hook still waiting for the person, and a killed hook is "no opinion" -
#: which under bypassPermissions means *allow*. So it must outlast our timeout.
HOOK_TIMEOUT_SECONDS = int(ASK_TIMEOUT_SECONDS) + 30

#: The two refusals that mean "the grants do not cover this" and nothing worse.
#: Every other refusal ScopePolicy gives is the floor, and is never asked about.
ASKABLE_REASONS = frozenset({"no write scope is declared", "outside the declared write scope"})

#: Tools whose write is the plan itself, in plan mode (see `_plan_file`).
PLAN_FILE_TOOLS = frozenset({"Write", "Edit", "MultiEdit"})

PLAN_DENIAL = (
    "Plan mode is on: PEGASUS refuses changes until the person approves the plan. "
    "Do not edit files or run commands that change anything; answer with your plan instead."
)


def mode_of(thread: Thread) -> str:
    mode = getattr(thread, "permission_mode", "") or "auto"
    return mode if mode in MODES else "auto"


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------


def askable_path(decision: Decision) -> bool:
    """A path refusal the person may override: only "not granted"."""
    return not decision.allowed and decision.reason in ASKABLE_REASONS


def askable_command(
    policy: ScopePolicy, command: str, root: str | Path | None
) -> tuple[bool, str | None]:
    """Whether a refused command may be put to the person, and the path an
    "Allow this path" would grant (None when there is none to name).

    A command is askable when everything that refused it is "not granted" or an
    opaque escape. A seen write into the floor, or a mutating git command, is
    refused outright - the same floor the path rules keep.
    """
    analysis = shellscope.analyze(command)
    if analysis.of("git-write"):
        return False, None
    suggested: str | None = None
    for finding in analysis.of("write"):
        decision = policy.decide(finding.path or "", Intent.WRITE, root)
        if decision.allowed:
            continue
        if not askable_path(decision):
            return False, None
        suggested = suggested or suggest_glob(decision.path)
    return True, suggested


def suggest_glob(path: str) -> str:
    """What "Allow this path" grants: the file's folder, or the file at the root.

    A folder rather than the one file, because an edit rarely comes alone and a
    prompt per file of one change is how people learn to click without reading.
    The page shows the glob before anything is granted.
    """
    parts = PurePosixPath(path).parts
    if len(parts) <= 1:
        return path
    return "/".join(parts[:-1]) + "/**"


def _plan_file(paths: list[str], tool: str | None) -> bool:
    """True when every path is Claude Code's own plan file.

    In plan mode the CLI writes the plan to `<its config folder>/plans/*.md`
    (observed against 2.1.267). That folder is the account's login folder,
    outside the repository, and writing a plan there changes nothing of the
    person's - refusing it only makes the model retry. Nothing else outside the
    repository is allowed, in any mode.
    """
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if not config_dir or not paths or tool not in PLAN_FILE_TOOLS:
        return False
    plans = Path(config_dir).resolve() / "plans"
    for raw in paths:
        try:
            target = Path(raw).resolve()
        except (OSError, ValueError):
            return False
        if target.suffix.lower() != ".md" or target.parent != plans:
            return False
    return True


def judge(
    store: Store,
    project: Project,
    thread: Thread,
    *,
    paths: list[str] | None = None,
    command: str | None = None,
    intent: Intent = Intent.WRITE,
    workspace_root: str | Path | None = None,
    tool: str | None = None,
    timeout: float = ASK_TIMEOUT_SECONDS,
    poll: float = POLL_SECONDS,
) -> Decision:
    """Decide one hooked tool call for a chat, by its mode. Records a denial.

    `auto` is `tools.enforce_for_thread` unchanged. `plan` refuses every write
    and every command that is not seen to change nothing. `ask` decides the
    same way as `auto` and, where the only objection is "not granted", holds
    the call for the person instead of refusing it.
    """
    from .tools import ToolGateway, enforce_for_thread

    mode = mode_of(thread)
    if mode == "auto":
        return enforce_for_thread(
            store, project, thread, paths=paths, command=command,
            intent=intent, workspace_root=workspace_root,
        )

    gateway = ToolGateway.for_thread(store, project, thread)
    if workspace_root is not None:
        gateway.root = Path(workspace_root)
    root = gateway.root

    if mode == "plan":
        if command:
            # No grants and the strict shell: what is left is a command seen to
            # change nothing (ls, git log, rg). A test run is refused too -
            # it writes caches and reports, and nothing has been approved yet.
            decision = decide_command(
                ScopePolicy([], strict_reads=gateway.policy.strict_reads),
                ShellPolicy.STRICT,
                command,
                root,
            )
            if decision.allowed:
                return decision
            gateway._deny("shell", decision.path, f"plan mode: {decision.reason}")
            return Decision(False, decision.path, Intent.WRITE, PLAN_DENIAL)
        if intent is Intent.WRITE:
            if _plan_file(paths or [], tool):
                return Decision(True, (paths or [""])[0], intent, "the plan file")
            target = normalize((paths or [""])[0], root)
            gateway._deny("tool", target, "plan mode")
            return Decision(False, target, intent, PLAN_DENIAL)
        return enforce_for_thread(
            store, project, thread, paths=paths, intent=intent, workspace_root=root
        )

    # ask
    if command:
        decision = decide_command(gateway.policy, gateway.shell_policy, command, root)
        if decision.allowed:
            return decision
        ok, suggested = askable_command(gateway.policy, command, root)
        if not ok:
            gateway._deny("shell", decision.path, decision.reason)
            return decision
        return _held(
            store, gateway, thread, tool or "Bash", "command", command,
            decision, suggested, timeout, poll,
        )

    for raw in paths or []:
        decision = gateway.policy.decide(raw, intent, root)
        if decision.allowed:
            continue
        if not askable_path(decision):
            gateway._deny("tool", decision.path, decision.reason)
            return decision
        held = _held(
            store, gateway, thread, tool or "Edit", "path", decision.path,
            decision, suggest_glob(decision.path), timeout, poll,
        )
        if not held.allowed:
            return held
    return Decision(True, (paths or [""])[0], intent, "within the granted scope")


def _held(
    store: Store,
    gateway: Any,
    thread: Thread,
    tool: str,
    kind: str,
    target: str,
    refused: Decision,
    suggested: str | None,
    timeout: float,
    poll: float,
) -> Decision:
    allowed, why = hold(
        store, thread, tool=tool, kind=kind, target=target,
        reason=refused.reason, suggested_glob=suggested, timeout=timeout, poll=poll,
    )
    if allowed:
        return Decision(True, refused.path, refused.intent, why)
    gateway._deny("shell" if kind == "command" else "tool", refused.path, why)
    return Decision(False, refused.path, refused.intent, why)


# ---------------------------------------------------------------------------
# Holding and answering
# ---------------------------------------------------------------------------


def hold(
    store: Store,
    thread: Thread,
    *,
    tool: str,
    kind: str,
    target: str,
    reason: str,
    suggested_glob: str | None,
    timeout: float = ASK_TIMEOUT_SECONDS,
    poll: float = POLL_SECONDS,
) -> tuple[bool, str]:
    """Write a pending request and wait for its answer. (allowed, reason).

    Blocking on purpose: this runs in the hook process, which exists to wait.
    """
    row = store.create_permission_request(
        thread.id, tool=tool, kind=kind, target=target[:2000],
        reason=reason, suggested_glob=suggested_glob,
    )
    log.info("permission.asked", f"{thread.ref} asks to {tool} {target[:200]}", thread=thread.ref)
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        current = store.permission_request(row["id"])
        if current["status"] != "pending":
            return _outcome(current)
        if time.monotonic() >= deadline:
            if store.decide_permission_request(
                row["id"], allowed=False, decision="timeout", decided_by="pegasus"
            ):
                log.info("permission.timeout", f"{thread.ref} request {row['id']}", thread=thread.ref)
            return _outcome(store.permission_request(row["id"]))
        time.sleep(poll)


def _outcome(row: dict[str, Any]) -> tuple[bool, str]:
    decision = row.get("decision")
    if row["status"] == "allowed":
        if decision == "path":
            return True, f"allowed by the person (granted {row.get('suggested_glob') or row['target']})"
        return True, "allowed once by the person"
    if decision == "timeout":
        minutes = int(ASK_TIMEOUT_SECONDS // 60)
        return False, (
            f"the person did not answer within {minutes} minutes, so this was refused. "
            "Say what you need and wait for them"
        )
    if decision == "stopped":
        return False, "the turn was stopped before the person answered"
    return False, "the person refused this. Do not try another way round it; ask what they want instead"


def answer(
    store: Store, thread: Thread, request_id: int, decision: str, decided_by: str
) -> dict[str, Any]:
    """The person's answer: 'once', 'path' or 'deny'.

    'path' is a grant first - a `thread_file` row carrying who granted it - and
    only then an allow, so the grant exists for the next call even if this one
    has already been answered elsewhere. A request that is no longer pending
    is returned as it is: the first answer wins.
    """
    if decision not in ("once", "path", "deny"):
        raise ValueError(f"unknown decision {decision!r}")
    row = store.permission_request(request_id)
    if row["thread_id"] != thread.id:
        raise LookupError(f"request {request_id} is not in {thread.ref}")
    if row["status"] != "pending":
        return row
    if decision == "path":
        glob = row.get("suggested_glob")
        if not glob:
            raise ValueError("this request has no path to allow; allow it once or deny it")
        store.grant_thread_scope(thread.id, glob, ScopeMode.WRITE, granted_by=decided_by)
    store.decide_permission_request(
        request_id, allowed=decision != "deny", decision=decision, decided_by=decided_by
    )
    log.info(
        "permission.answered", f"{thread.ref} request {request_id}: {decision}",
        thread=thread.ref,
    )
    return store.permission_request(request_id)


def deny_pending(store: Store, thread_id: int, why: str = "stopped") -> int:
    """Refuse every call still waiting in this chat - a stopped turn, a closed
    socket. A held call is never left to be allowed by somebody later."""
    return store.deny_pending_permissions(thread_id, why, "pegasus")


def view(row: dict[str, Any]) -> dict[str, Any]:
    """A request as the page reads it."""
    return {
        "id": row["id"],
        "tool": row["tool"],
        "kind": row["kind"],
        "target": row["target"],
        "reason": row["reason"],
        "suggested_glob": row.get("suggested_glob"),
        "status": row["status"],
        "decision": row.get("decision"),
        "created_at": row["created_at"],
        "expires_in": ASK_TIMEOUT_SECONDS,
    }
