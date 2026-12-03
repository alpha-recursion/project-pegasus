"""File-scope enforcement at the tool boundary.

A task's file scope is a *prediction*: the planner guesses which files the work
will touch before anything has read the code in depth, and the scheduler then makes
safety decisions on top of that guess. So the design has to answer what happens
when an agent reaches for a file outside the prediction. There are three options
and they are not equivalent (README section 10.1):

    detect at merge        too late - the parallel run is already wasted
    poll the worktree      racy - discovered only after the write landed
    deny at the tool call  the collision never happens

Only the third prevents anything, so this module is consulted *before* an edit,
not after. Coding agents expose programmable permission and hook surfaces; the
orchestrator declares each task's scope and the agent asks before writing.

The second job matters as much as the first: **a denied edit means the
decomposition was probably wrong.** If T-004 keeps reaching for T-002's files, the
planner mis-split the work. Denials are therefore recorded and attributed to
whichever task actually owns the path, rather than being silently blocked.

Nothing here knows what an agent's hook protocol looks like. Flags and hook names
differ per agent and per version (Risk 10), so adapters translate their vendor's
format into `check`/`enforce` calls or into the `pegasus scope hook` entrypoint.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath

from . import obslog, shellscope
from .db.store import Store
from .enums import EventKind, Intent, ScopeMode
from .models import Task, TaskFile
from .shellscope import ShellPolicy

#: Paths no task may ever write, whatever its scope says. This is not the
#: allowlist - writes still need a matching WRITE rule - it is a floor beneath it.
#: Git's own database and the orchestrator's state are not application code, and an
#: agent editing them corrupts the two sources of truth the system depends on.
ALWAYS_DENY: tuple[str, ...] = (
    ".git/**",
    "**/.git/**",
    ".pegasus/**",
    "**/.env",
    ".env",
)


class ScopeError(Exception):
    pass


log = obslog.get_logger("scope")


@dataclass(frozen=True)
class Decision:
    """The answer given back to the tool boundary."""

    allowed: bool
    path: str
    intent: Intent
    reason: str
    matched: str | None = None

    def __bool__(self) -> bool:
        return self.allowed


@dataclass(frozen=True)
class Rule:
    glob: str
    mode: ScopeMode

    def matches(self, path: str) -> bool:
        return _matcher(self.glob)(path)


def _translate(pattern: str) -> str:
    """Translate a path glob to a regex.

    Written out rather than using `fnmatch`, which cannot express the one
    distinction that matters here: `*` must stop at a directory separator while
    `**` must cross them. `src/*.py` and `src/**/*.py` mean different things, and
    conflating them would silently widen every task's scope.
    """
    out: list[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "*":
            if pattern.startswith("**/", i):
                out.append("(?:.*/)?")  # zero or more directories
                i += 3
                continue
            if pattern.startswith("**", i):
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
        i += 1
    return "".join(out)


@lru_cache(maxsize=512)
def _matcher(pattern: str):
    """Compile a glob once. Scope is consulted on every tool call, so this is on the
    hot path of an agent's edit loop."""
    normalized = pattern.replace("\\", "/").strip()
    normalized = normalized.removeprefix("./").rstrip("/")
    if not normalized:
        return lambda _path: False

    regexes = [re.compile(rf"^{_translate(normalized)}$")]

    # A directory rule covers the directory itself as well as its contents, so
    # `src/api/**` also answers for `src/api`.
    if normalized.endswith("/**"):
        regexes.append(re.compile(rf"^{_translate(normalized[:-3])}$"))

    # A rule with no glob characters is a path prefix, which is what a developer
    # typing `--scope src/api` means.
    if not any(ch in normalized for ch in "*?["):
        prefix = re.escape(normalized)
        regexes.append(re.compile(rf"^{prefix}(?:/.*)?$"))

    return lambda path: any(r.match(path) for r in regexes)


#: A drive-lettered Windows path is not absolute to PurePosixPath - `C:/x` has no
#: leading slash - so absoluteness has to be tested on the string, not the object.
#: Getting this wrong would treat `C:/somewhere/else.py` as a repo-relative path.
_ABSOLUTE = re.compile(r"^(/|[A-Za-z]:/)")


def is_absolute(path: str) -> bool:
    return bool(_ABSOLUTE.match(path))


def normalize(path: str | Path, root: str | Path | None = None) -> str:
    """Reduce any path an agent might report to a repo-relative POSIX path.

    Agents report a mix of absolute worktree paths, relative paths and native
    separators. Everything downstream compares strings, so the normalization has to
    happen once, here.
    """
    raw = str(path).replace("\\", "/")
    candidate = PurePosixPath(raw)

    if is_absolute(raw):
        if root is None:
            return raw
        root_posix = PurePosixPath(str(Path(root).resolve()).replace("\\", "/"))
        try:
            candidate = candidate.relative_to(root_posix)
        except ValueError:
            # Absolute and outside the workspace: keep it absolute so the policy
            # refuses it rather than silently treating it as relative.
            return raw

    parts = [p for p in candidate.parts if p not in (".", "")]
    if ".." in parts:
        # Refuse to resolve traversal into something that looks in-scope.
        return "/".join(parts)
    return "/".join(parts)


class ScopePolicy:
    """The rules for one task, and the decision procedure over them.

    Precedence is deliberate and fixed: an explicit DENY beats everything, a WRITE
    rule grants both intents, a READ rule grants only reads.
    """

    def __init__(self, rules: list[Rule], strict_reads: bool = False) -> None:
        self.rules = rules
        self.strict_reads = strict_reads
        self._always_deny = [Rule(g, ScopeMode.DENY) for g in ALWAYS_DENY]

    @classmethod
    def from_scope(cls, scope: list[TaskFile], strict_reads: bool = False) -> ScopePolicy:
        return cls([Rule(f.path_glob, f.mode) for f in scope], strict_reads=strict_reads)

    @property
    def write_rules(self) -> list[Rule]:
        return [r for r in self.rules if r.mode is ScopeMode.WRITE]

    @property
    def read_rules(self) -> list[Rule]:
        return [r for r in self.rules if r.mode is ScopeMode.READ]

    @property
    def deny_rules(self) -> list[Rule]:
        return [r for r in self.rules if r.mode is ScopeMode.DENY]

    def decide(self, path: str | Path, intent: Intent, root: str | Path | None = None) -> Decision:
        rel = normalize(path, root)

        if is_absolute(rel):
            return Decision(False, rel, intent, "path is outside the workspace")
        if ".." in PurePosixPath(rel).parts:
            return Decision(False, rel, intent, "path escapes the workspace via '..'")

        for rule in self._always_deny:
            if rule.matches(rel):
                return Decision(False, rel, intent, "protected path", rule.glob)
        for rule in self.deny_rules:
            if rule.matches(rel):
                return Decision(False, rel, intent, "explicitly out of scope", rule.glob)

        if intent is Intent.WRITE:
            for rule in self.write_rules:
                if rule.matches(rel):
                    return Decision(True, rel, intent, "in write scope", rule.glob)
            if not self.write_rules:
                # An unscoped task is not implicitly allowed to edit the whole
                # repository - that is the collision this step exists to prevent.
                return Decision(False, rel, intent, "no write scope is declared")
            return Decision(False, rel, intent, "outside the declared write scope")

        for rule in self.write_rules + self.read_rules:
            if rule.matches(rel):
                return Decision(True, rel, intent, "in read scope", rule.glob)
        if self.strict_reads:
            return Decision(False, rel, intent, "outside the declared read scope")
        # Reads are open by default: an agent has to read surrounding code to make a
        # correct edit, and reading cannot collide with another task.
        return Decision(True, rel, intent, "reads unrestricted")


def decide_command(
    policy: ScopePolicy,
    shell_policy: ShellPolicy,
    command: str,
    workspace_root: str | Path | None = None,
) -> Decision:
    """Decide a shell command against a scope policy. Records nothing.

    A shell command is not a path, so this cannot be the same question `decide`
    answers. `shellscope.analyze` reports what the command was *seen* to do, and
    the policy below says which categories of finding block it:

        a seen write         judged against scope, exactly like an edit
        a git mutation       judged against scope's `.git` floor
        an opaque escape     refused at `guarded` and above
        an unbounded program refused only at `strict`

    The `path` a finding reports is relative to the caller's working directory,
    so it normalizes exactly as a tool-reported path does, and `../` escapes and
    absolute paths are refused by `ScopePolicy` rather than by a second set of
    rules here.

    A module-level function rather than a method because two callers need it and
    only one of them has a task: `ScopeEnforcer.check_command` for an agent run,
    and the conversation layer's tool gateway for a chat turn. One
    implementation, two recorders - a second copy of this for chat is exactly
    the duplication that makes two boundaries drift apart.
    """
    if shell_policy is ShellPolicy.OFF:
        return Decision(True, command, Intent.WRITE, "shell scope checking is off")

    analysis = shellscope.analyze(command)

    for finding in analysis.of("write"):
        decision = policy.decide(finding.path or "", Intent.WRITE, workspace_root)
        if not decision.allowed:
            return Decision(
                False,
                decision.path,
                Intent.WRITE,
                f"{finding.reason}, and {decision.reason}",
                decision.matched,
            )

    for finding in analysis.of("git-write"):
        # Routed through the policy rather than refused outright, so a caller
        # that genuinely declares write scope over `.git` is answered by the
        # same rules as everything else. In practice ALWAYS_DENY refuses it.
        decision = policy.decide(".git/index", Intent.WRITE, None)
        if not decision.allowed:
            return Decision(False, ".git", Intent.WRITE, finding.reason, decision.matched)

    for finding in analysis.of("opaque"):
        return Decision(False, command, Intent.WRITE, finding.reason)

    if shell_policy is ShellPolicy.STRICT:
        for finding in analysis.of("unbounded"):
            return Decision(
                False, command, Intent.WRITE, f"{finding.reason} (shell policy is strict)"
            )

    return Decision(True, command, Intent.WRITE, "no out-of-scope write is visible")


@dataclass
class Attribution:
    """Who *does* own a path an agent was denied.

    This is the decomposition signal: a denial that lands squarely inside another
    task's write scope means the work was split along the wrong line.
    """

    task_ref: str
    task_title: str
    matched: str


class ScopeEnforcer:
    """Consulted at the tool boundary, once per attempted tool call."""

    def __init__(
        self,
        store: Store,
        task: Task,
        workspace_root: str | Path | None = None,
        run_id: int | None = None,
        strict_reads: bool = False,
        shell_policy: ShellPolicy | str = ShellPolicy.GUARDED,
    ) -> None:
        self.store = store
        self.task = task
        self.workspace_root = workspace_root
        self.run_id = run_id
        self.policy = ScopePolicy.from_scope(
            store.list_scope(task.id), strict_reads=strict_reads
        )
        self.shell_policy = ShellPolicy(shell_policy)

    @classmethod
    def for_task(
        cls,
        store: Store,
        task: Task,
        run_id: int | None = None,
        workspace_root: str | Path | None = None,
    ) -> ScopeEnforcer:
        if workspace_root is None:
            workspace = store.workspace_for_task(task.id)
            workspace_root = workspace.path if workspace else None
        strict = bool(store.get_setting("strict_reads", False))
        # Guarded by default. `off` restores the pre-Bash-gate behaviour, and
        # exists so that behaviour is a choice somebody made rather than one the
        # matcher happened to leave in place.
        shell = str(store.get_setting("shell_policy", ShellPolicy.GUARDED.value))
        try:
            policy = ShellPolicy(shell)
        except ValueError:
            # An unreadable setting must not silently widen the boundary.
            policy = ShellPolicy.GUARDED
        return cls(
            store,
            task,
            workspace_root,
            run_id=run_id,
            strict_reads=strict,
            shell_policy=policy,
        )

    def check(self, path: str | Path, intent: Intent = Intent.WRITE) -> Decision:
        """Decide without recording. Used by `pegasus scope check` and by callers
        that want to ask hypothetically."""
        return self.policy.decide(path, intent, self.workspace_root)

    def enforce(self, path: str | Path, intent: Intent = Intent.WRITE) -> Decision:
        """Decide and record. This is what an agent's permission hook calls.

        A denial is written to the run's event log so the checkpoint fold and the
        decomposition report can both see it. An allowed write also marks the
        matching rule as observed rather than merely predicted.
        """
        decision = self.check(path, intent)
        if decision.allowed:
            if intent is Intent.WRITE and decision.matched:
                self._observe(decision.matched)
            return decision
        # Logged as well as recorded as an event. The event is the task's story -
        # it reaches the checkpoint and the decomposition report. This is the
        # operator's: a denial the agent then worked around is the shape of a
        # security question, and it has to be visible without opening a task.
        log.warning(
            "SCOPE_DENIED",
            f"{self.task.ref} denied {intent.value} on {decision.path}: {decision.reason}",
            project_id=self.task.project_id,
            task_id=self.task.id,
            task_ref=self.task.ref,
            run_id=self.run_id,
            denied_path=decision.path,
            intent=intent.value,
            reason=decision.reason,
        )
        if self.run_id is not None:
            self.store.append_event(
                self.run_id,
                EventKind.SCOPE_DENIED,
                {
                    "path": decision.path,
                    "intent": intent.value,
                    "reason": decision.reason,
                    "matched": decision.matched,
                    "task_ref": self.task.ref,
                },
            )
        return decision

    def enforce_all(
        self, paths: list[str | Path], intent: Intent = Intent.WRITE
    ) -> list[Decision]:
        """A tool call can name several paths; one denial denies the call."""
        return [self.enforce(path, intent) for path in paths]

    # ---- the shell boundary ----------------------------------------------

    def check_command(self, command: str) -> Decision:
        """Decide a shell command against this task's scope, without recording.

        Delegates to `decide_command`, which is where the rule lives so that the
        conversation layer's tool gateway can ask the same question without a
        task. What is task-bound here is only the *recording* in
        `enforce_command` - the same split as `ScopePolicy.decide` versus
        `enforce`, and as hook dialects versus the decision they carry.
        """
        return decide_command(
            self.policy, self.shell_policy, command, self.workspace_root
        )

    def enforce_command(self, command: str) -> Decision:
        """Decide a shell command and record a denial, like `enforce`.

        Recorded under the same `SCOPE_DENIED` kind as a path denial, because it
        is the same signal: an agent reaching outside its scope means the
        decomposition was probably wrong, and where it reached from - an edit or
        a shell - does not change what that tells the planner.
        """
        decision = self.check_command(command)
        if decision.allowed:
            log.debug(
                "SHELL_ALLOWED",
                f"{self.task.ref} allowed a shell command",
                project_id=self.task.project_id,
                task_id=self.task.id,
                task_ref=self.task.ref,
                run_id=self.run_id,
                shell_policy=self.shell_policy.value,
                command=command[:200],
            )
            return decision
        log.warning(
            "SHELL_DENIED",
            f"{self.task.ref} denied a shell command: {decision.reason}",
            project_id=self.task.project_id,
            task_id=self.task.id,
            task_ref=self.task.ref,
            run_id=self.run_id,
            reason=decision.reason,
            denied_path=decision.path if decision.path != command else None,
            shell_policy=self.shell_policy.value,
            command=command[:200],
        )
        if self.run_id is not None:
            self.store.append_event(
                self.run_id,
                EventKind.SCOPE_DENIED,
                {
                    # A refusal about no path carries the command here; bounded
                    # like `command` so `names_a_path` can still recognise it.
                    "path": decision.path if decision.path != command else command[:500],
                    "intent": Intent.WRITE.value,
                    "reason": decision.reason,
                    "matched": decision.matched,
                    "task_ref": self.task.ref,
                    "tool": "Bash",
                    # Bounded: a command line can be arbitrarily long and this
                    # ends up in a checkpoint that has to fit in a prompt.
                    "command": command[:500],
                },
            )
        return decision

    def _observe(self, matched_glob: str) -> None:
        self.store.conn.execute(
            "UPDATE task_file SET predicted = 0 WHERE task_id = ? AND path_glob = ?",
            (self.task.id, matched_glob),
        )


def names_a_path(path: str, command: str | None) -> bool:
    """Whether a denial was about a path, and so can have an owner at all.

    A shell command refused as an opaque escape or unbounded program is refused
    for what it *is*, not for where it writes, and `decide_command` then carries
    the command text where a path would go. Attributing that text asks which
    task's glob matches a sentence - and `**` matches every sentence.
    """
    return bool(path) and not (command and path == command)


def attribute(store: Store, project_id: int, path: str, exclude_task_id: int | None = None) -> list[Attribution]:
    """Find which other tasks claim write scope over a denied path."""
    owners: list[Attribution] = []
    for task in store.list_tasks(project_id):
        if task.id == exclude_task_id:
            continue
        for entry in store.list_scope(task.id):
            if entry.mode is ScopeMode.WRITE and _matcher(entry.path_glob)(path):
                owners.append(Attribution(task.ref, task.title, entry.path_glob))
                break
    return owners


# ---------------------------------------------------------------------------
# Hook dialects: one boundary, several wire formats
# ---------------------------------------------------------------------------
#
# `pegasus scope hook` is the process-level tool boundary, and its own protocol is
# deliberately agent-neutral. But no vendor speaks it: Claude Code sends
# `{"tool_name": "Edit", "tool_input": {"file_path": ...}}` and expects a decision
# under `hookSpecificOutput`, and other agents will differ again.
#
# The translation has to live somewhere. Putting it here, behind a *named* dialect
# the adapter selects explicitly, keeps two properties that matter:
#
#   * the hook command does not sniff its input and grow implicit vendor branches -
#     it is told which format it is speaking, by the adapter that knows;
#   * the decision itself is computed once, by `ScopeEnforcer`, for every dialect.
#     A vendor format changes how a request is read and how an answer is written,
#     never what is allowed.
#
# The alternative - each adapter shipping its own hook executable - would put the
# scope decision in vendor code, which is exactly where it must not be.


@dataclass(frozen=True)
class HookRequest:
    """One pending tool call, normalized out of whatever the vendor sent."""

    paths: list[str]
    intent: Intent
    ref: str | None = None
    run_id: int | None = None
    workspace: str | None = None
    #: A shell command, when the pending call is a shell tool rather than an
    #: edit. Separate from `paths` because it is a different question: a path is
    #: judged by `ScopePolicy`, a command by `ScopeEnforcer.check_command`, and
    #: collapsing them would mean guessing a path out of a program invocation.
    command: str | None = None
    tool: str | None = None


class HookDialect:
    """The native protocol. Other dialects override the two ends."""

    name = "pegasus"

    def parse(self, raw: dict) -> HookRequest:
        paths = raw.get("paths") or ([raw["path"]] if raw.get("path") else [])
        intent = (
            Intent.READ
            if str(raw.get("intent", "write")).lower() == "read"
            else Intent.WRITE
        )
        run = raw.get("run")
        command = raw.get("command")
        return HookRequest(
            paths=[str(p) for p in paths],
            intent=intent,
            ref=raw.get("task"),
            run_id=int(run) if run else None,
            workspace=raw.get("workspace"),
            command=str(command) if command else None,
            tool=raw.get("tool"),
        )

    def render(
        self,
        allowed: bool,
        reason: str,
        results: list[dict],
        owners: list[dict],
    ) -> tuple[dict, int]:
        payload: dict = {
            "decision": "allow" if allowed else "deny",
            "reason": reason,
            "results": results,
        }
        if owners:
            payload["owners"] = owners
        # Exit status mirrors the body, for hooks that read one and not the other.
        return payload, 0 if allowed else 1


class ClaudeCodeHookDialect(HookDialect):
    """Claude Code's `PreToolUse` format, confirmed against CLI 2.1.236.

    Two things about it are load-bearing and were established by running the real
    binary rather than by reading documentation:

    **The request carries no task.** It sends `tool_name`, `tool_input` and `cwd`;
    there is nowhere for an orchestrator's task ref to travel. So the ref still
    comes from the environment the runner exported, exactly as before.

    **Exit 0 alone does not grant permission.** It means "no opinion", and the
    call then falls through to the normal permission rules - which, in
    `--print` mode, refuse an edit. Permission is granted only by an explicit
    `permissionDecision`, so the answer must go in the body and the exit status
    must stay 0 even for a denial, or the denial reads as a hook malfunction.
    """

    name = "claude-code"

    #: Where each write tool keeps the path it is about to touch.
    PATH_KEYS = ("file_path", "notebook_path", "path")

    #: Tools that carry a shell command instead of a path. Captured verbatim from
    #: CLI 2.1.236: `{"tool_name": "Bash", "tool_input": {"command": ...,
    #: "description": ...}}` - there is no path anywhere in it, which is exactly
    #: why a path-shaped boundary was blind to shell writes.
    COMMAND_TOOLS = ("Bash", "BashOutput")

    def parse(self, raw: dict) -> HookRequest:
        tool_input = raw.get("tool_input") or {}
        paths = [
            str(tool_input[key])
            for key in self.PATH_KEYS
            if isinstance(tool_input.get(key), str) and tool_input[key]
        ]
        # MultiEdit carries one file_path plus a list of edits; the path is the
        # part that matters here, and it is already covered above.
        tool = str(raw.get("tool_name", ""))
        intent = Intent.READ if tool in READ_TOOL_NAMES else Intent.WRITE
        command = None
        if tool in self.COMMAND_TOOLS:
            raw_command = tool_input.get("command")
            if isinstance(raw_command, str) and raw_command:
                command = raw_command
        return HookRequest(
            paths=paths,
            intent=intent,
            # Claude has nowhere to put these; the runner's environment carries them.
            ref=None,
            run_id=None,
            workspace=raw.get("cwd"),
            command=command,
            tool=tool or None,
        )

    def render(
        self,
        allowed: bool,
        reason: str,
        results: list[dict],
        owners: list[dict],
    ) -> tuple[dict, int]:
        if owners and not allowed:
            named = ", ".join(o["task"] for o in owners)
            reason = f"{reason} (owned by {named})"
        payload = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "allow" if allowed else "deny",
                "permissionDecisionReason": reason,
            }
        }
        # Always 0: the decision is the body. A non-zero status here is read as
        # the hook itself failing, which loses the reason.
        return payload, 0


#: Tool names that only read. Kept here rather than imported from the Claude
#: adapter so the dialect does not depend on it - the direction of that dependency
#: is what keeps vendor knowledge out of the boundary.
READ_TOOL_NAMES: frozenset[str] = frozenset(
    {"Read", "Glob", "Grep", "NotebookRead"}
)

DIALECTS: dict[str, HookDialect] = {
    d.name: d for d in (HookDialect(), ClaudeCodeHookDialect())
}


def dialect(name: str | None) -> HookDialect:
    """Look up a hook dialect by name, refusing an unknown one.

    Refused rather than defaulted: silently falling back to the native protocol
    for a vendor that does not speak it would deny every tool call, which is
    precisely the failure this abstraction exists to fix.
    """
    chosen = DIALECTS.get(name or HookDialect.name)
    if chosen is None:
        raise ScopeError(
            f"unknown hook format {name!r}; known: {', '.join(sorted(DIALECTS))}"
        )
    return chosen
