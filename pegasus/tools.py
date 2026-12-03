"""The tool gateway: the only way a conversation touches the project on the API path.

This is PEGASUS's differentiator, and the reason the chat layer is not a nicer
front end for somebody else's API. Every tool call an API model makes takes this
path (a runtime provider runs its own tools - `WriteBoundary` says what holds them):

    model -> tool request -> scope -> bounds -> execution -> result -> model

and nothing skips a step, because the steps live here rather than in each tool.

Three rules shape the whole file:

**The decision is computed by the code tasks already use.** Path calls go
through `ScopePolicy.decide`; shell calls go through `scope.decide_command`.
Neither is reimplemented. A second policy engine for chat is how two boundaries
that must agree start disagreeing - and it is the specific thing the audit
called out before any of this was written.

**A denial is an answer, not an exception.** It comes back as a tool result the
model can read, so the model can adapt, ask, or explain. A denial raised as an
error would abort the turn and leave the person staring at a stack trace instead
of "I can't write there - do you want to grant it?".

**Every result is bounded.** A `read_file` on a 40MB log would spend the context
window the conversation exists to protect. Truncation is stated in the result,
never silent, because a model that believes it read a whole file will reason
confidently about the half it did not see.

What is *not* here: containment. Scope enforcement decides what a command can be
*shown* to write; an unbounded program's internal writes are invisible to any
amount of static analysis (see `pegasus/shellscope.py`). That limitation is
inherited exactly as written, and this layer does not narrow or widen it.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import execution, gitutil, obslog, proc
from .db.store import Store
from .enums import Intent, MemoryKind, ScopeMode, TaskState
from .models import Project, Thread
from .scope import Decision, ScopePolicy, decide_command, normalize
from .shellscope import ShellPolicy
from .verify import VerificationRunner

log = obslog.get_logger("tools")

#: Ceiling on any single tool result. Chosen to be generous for source files and
#: still small against a million-token window: the point is to stop one runaway
#: result from crowding out the conversation, not to ration reading.
MAX_RESULT_CHARS = 30_000

#: Ceiling on a directory listing, so `list_files` on a node_modules tree
#: returns something useful rather than everything.
MAX_ENTRIES = 400

#: Ceiling on search hits.
MAX_MATCHES = 100

#: How long a shell command may run before it is stopped. Enforced by killing
#: the process *tree* - see pegasus/proc.py for why the distinction matters.
COMMAND_TIMEOUT = 120


class ToolError(Exception):
    pass


@dataclass
class ToolOutcome:
    """What a tool call produced, in the terms a tool result carries."""

    content: str
    is_error: bool = False
    #: True when scope refused the call. Distinguished from an ordinary error so
    #: the UI can render it as a boundary rather than as a bug, and so the
    #: denial count is countable.
    denied: bool = False

    def bounded(self) -> ToolOutcome:
        if len(self.content) <= MAX_RESULT_CHARS:
            return self
        kept = self.content[:MAX_RESULT_CHARS]
        dropped = len(self.content) - MAX_RESULT_CHARS
        # Stated, never silent: a model that believes it read the whole thing
        # will reason confidently about the part it did not see.
        return ToolOutcome(
            f"{kept}\n\n[truncated: {dropped:,} more characters not shown]",
            self.is_error,
            self.denied,
        )


@dataclass
class ToolSpec:
    """A tool as the model is told about it. Provider-neutral; each client
    translates this into its own schema shape."""

    name: str
    description: str
    input_schema: dict[str, Any]
    #: True when nothing in a *runtime* provider can do this.
    #:
    #: Claude Code brings its own Read, Edit and Bash, and offering PEGASUS's
    #: alongside them describes a second, worse tool set for the same jobs. But
    #: `remember` and `spawn_task` have no equivalent anywhere - withholding
    #: those made them unreachable on the only provider that works without an
    #: API key, which is how a conversation could run sixteen turns and leave
    #: the memory layer empty.
    pegasus_only: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


def _string_schema(**properties: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {k: {"type": "string", "description": v} for k, v in properties.items()},
        "required": list(properties),
    }


class ToolGateway:
    """One conversation's access to one project."""

    def __init__(
        self,
        store: Store,
        project: Project,
        thread: Thread,
        root: Path | str,
        policy: ScopePolicy,
        shell_policy: ShellPolicy = ShellPolicy.GUARDED,
    ) -> None:
        self.store = store
        self.project = project
        self.thread = thread
        self.root = Path(root)
        self.policy = policy
        self.shell_policy = shell_policy

    @classmethod
    def for_thread(cls, store: Store, project: Project, thread: Thread) -> ToolGateway:
        """Build the gateway a turn in this thread should use.

        The write scope comes from `thread_file`, which starts empty - so a new
        conversation can read the project and cannot change it until somebody
        grants that. Same floor as an unscoped task, and for the same reason:
        defaulting to allowed would make every conversation a repo-wide writer.
        The floor binds the gateway and the Claude Code hook; an advisory runtime
        is only told it.
        """
        strict_reads = bool(store.get_setting("strict_reads", False))
        raw = str(store.get_setting("shell_policy", ShellPolicy.GUARDED.value))
        try:
            shell = ShellPolicy(raw)
        except ValueError:
            # One typo in a settings row must not silently remove the boundary.
            shell = ShellPolicy.GUARDED
        return cls(
            store,
            project,
            thread,
            root=project.repo_path,
            policy=ScopePolicy.from_scope(
                store.list_thread_scope(thread.id), strict_reads=strict_reads
            ),
            shell_policy=shell,
        )

    # ---- what the model is told -------------------------------------------

    def specs(self, runtime: bool = False) -> list[ToolSpec]:
        """The tools offered this turn.

        `runtime` means the provider executes its own tools - Claude Code. It
        then gets only the `pegasus_only` ones: the file, shell and git tools
        would duplicate capabilities it already has and does better, while
        `remember`, `spawn_task` and `task_status` exist nowhere else and must
        still be reachable.

        Write tools are offered even when the thread has no write scope. That is
        deliberate: the model tries, scope refuses with a reason, and the model
        can tell the person what it needs. Hiding the tool instead produces a
        model that quietly says it cannot help, with no way for anyone to learn
        that a grant was all that was missing.
        """
        offered = [
            ToolSpec(
                "read_file",
                "Read a file from the project. Returns its text with line numbers.",
                _string_schema(path="Project-relative path to read."),
            ),
            ToolSpec(
                "list_files",
                "List the entries of a directory in the project.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Directory, default the root."}
                    },
                },
            ),
            ToolSpec(
                "search",
                "Search the project's tracked files for a regular expression.",
                {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string", "description": "Regular expression."},
                        "path": {"type": "string", "description": "Limit to this subtree."},
                    },
                    "required": ["pattern"],
                },
            ),
            ToolSpec(
                "write_file",
                "Create or overwrite a file. Requires write scope for the path.",
                _string_schema(
                    path="Project-relative path to write.",
                    content="Full new contents of the file.",
                ),
            ),
            ToolSpec(
                "edit_file",
                "Replace an exact string in a file. Requires write scope for the path.",
                _string_schema(
                    path="Project-relative path to edit.",
                    old_text="Exact text to replace. Must appear exactly once.",
                    new_text="Replacement text.",
                ),
            ),
            ToolSpec(
                "git_status",
                "Show the working tree status of the project.",
                {"type": "object", "properties": {}},
            ),
            ToolSpec(
                "git_diff",
                "Show uncommitted changes, optionally for one path.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Limit to this path."}
                    },
                },
            ),
            ToolSpec(
                "run_checks",
                "Run the project's configured verification commands (tests, lint, "
                "typecheck) and report what failed. Only allowlisted commands run.",
                {"type": "object", "properties": {}},
            ),
            ToolSpec(
                "terminal",
                "Run a shell command in the project root. Commands that write "
                "outside the granted scope, or that run arbitrary code from an "
                "argument, are refused.",
                _string_schema(command="The shell command to run."),
            ),
            ToolSpec(
                "spawn_task",
                "Delegate a larger piece of work to an autonomous agent. The task "
                "gets its own git worktree and branch, runs unattended, and is "
                "verified and merged before it can complete. Use this for work "
                "that is too big for a conversation, not for a quick edit.",
                {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Short name for the task."},
                        "objective": {
                            "type": "string",
                            "description": "What done looks like. The agent sees this.",
                        },
                        "write_scope": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Globs the task may write, e.g. ['src/auth/**'].",
                        },
                    },
                    "required": ["title", "objective", "write_scope"],
                },
                pegasus_only=True,
            ),
            ToolSpec(
                "task_status",
                "Check what an autonomous task is doing, or has done.",
                _string_schema(ref="Task reference, e.g. T-001."),
                pegasus_only=True,
            ),
            ToolSpec(
                "remember",
                "Propose something durable about this project that the code "
                "cannot tell you - why an approach was chosen, a constraint with "
                "a reason outside the source, something that was tried and "
                "rejected. It is shown to the person for confirmation and is not "
                "used until they agree. Do not propose anything a reader could "
                "get from the repository itself.",
                {
                    "type": "object",
                    "properties": {
                        "statement": {
                            "type": "string",
                            "description": "The fact, in one sentence.",
                        },
                        "why": {
                            "type": "string",
                            "description": "The reasoning or context behind it.",
                        },
                        "paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Files this is about, if any.",
                        },
                    },
                    "required": ["statement"],
                },
                pegasus_only=True,
            ),
        ]
        return [spec for spec in offered if spec.pegasus_only or not runtime]

    # ---- the gate ---------------------------------------------------------

    def _deny(self, tool: str, target: str, reason: str) -> ToolOutcome:
        """Record a refusal and phrase it for the model.

        Recorded for the same reason a task's denial is: reaching out of
        scope is a signal, and where it was reached from does not change what it
        says. The message names what would unblock it, because the person
        reading the transcript is the one who can grant it.
        """
        log.warning(
            "SCOPE_DENIED",
            f"{self.thread.ref} denied {tool} on {target}: {reason}",
            project_id=self.project.id,
            thread_ref=self.thread.ref,
            tool=tool,
            denied_path=target,
            reason=reason,
        )
        return ToolOutcome(
            f"Denied: {reason}.\n"
            f"This conversation's write scope does not cover {target!r}. "
            f"Ask the person to grant it before trying again.",
            is_error=True,
            denied=True,
        )

    def _resolve(self, raw: str, intent: Intent, tool: str) -> tuple[Path | None, ToolOutcome | None]:
        """Decide one path, and return the absolute path only if allowed."""
        decision = self.policy.decide(raw, intent, self.root)
        if not decision.allowed:
            return None, self._deny(tool, decision.path, decision.reason)
        # `normalize` already refused `..` escapes and absolute paths outside the
        # root by this point; joining is safe because the decision said so.
        return (self.root / normalize(raw, self.root)), None

    # ---- execution --------------------------------------------------------

    def execute(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        """Run one tool call. Never raises for an ordinary failure.

        A tool that raised would abort the turn; the model is supposed to see
        what went wrong and carry on, exactly as it would with a compiler error.
        """
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return ToolOutcome(f"No such tool: {name!r}.", is_error=True)
        try:
            return handler(arguments).bounded()
        except Exception as exc:  # noqa: BLE001 - a bad tool call must not end the turn
            log.warning(
                "TOOL_FAILED",
                f"{self.thread.ref} {name} raised",
                project_id=self.project.id,
                thread_ref=self.thread.ref,
                tool=name,
                error=str(exc),
            )
            return ToolOutcome(f"{exc.__class__.__name__}: {exc}", is_error=True)

    # ---- reading ----------------------------------------------------------

    def _tool_read_file(self, args: dict[str, Any]) -> ToolOutcome:
        raw = str(args.get("path") or "")
        path, denial = self._resolve(raw, Intent.READ, "read_file")
        if denial:
            return denial
        if not path.is_file():
            return ToolOutcome(f"Not a file: {raw}", is_error=True)
        text = path.read_text(encoding="utf-8", errors="replace")
        # Numbered because the next thing a model does with a file is propose an
        # edit to part of it, and a line number is how a person checks that.
        lines = text.splitlines()
        body = "\n".join(f"{i:>5}  {line}" for i, line in enumerate(lines, 1))
        return ToolOutcome(body or "(empty file)")

    def _tool_list_files(self, args: dict[str, Any]) -> ToolOutcome:
        raw = str(args.get("path") or ".")
        path, denial = self._resolve(raw, Intent.READ, "list_files")
        if denial:
            return denial
        if not path.is_dir():
            return ToolOutcome(f"Not a directory: {raw}", is_error=True)
        entries = sorted(
            path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())
        )[:MAX_ENTRIES]
        rendered = [
            f"{entry.name}/" if entry.is_dir() else entry.name for entry in entries
        ]
        return ToolOutcome("\n".join(rendered) or "(empty directory)")

    def _tool_search(self, args: dict[str, Any]) -> ToolOutcome:
        pattern = str(args.get("pattern") or "")
        if not pattern:
            return ToolOutcome("A pattern is required.", is_error=True)
        subtree = str(args.get("path") or "")
        if subtree:
            _, denial = self._resolve(subtree, Intent.READ, "search")
            if denial:
                return denial
        # `git grep` rather than a walk: it respects .gitignore, so a search does
        # not return ten thousand hits from node_modules, and it is far faster.
        command = ["grep", "-n", "-I", "--untracked", "-E", pattern]
        if subtree:
            command += ["--", subtree]
        try:
            output = gitutil.git(self.root, *command, check=False)
        except gitutil.GitError as exc:
            return ToolOutcome(f"search failed: {exc}", is_error=True)
        hits = [line for line in output.splitlines() if line][:MAX_MATCHES]
        if not hits:
            return ToolOutcome(f"No matches for {pattern!r}.")
        return ToolOutcome("\n".join(hits))

    # ---- writing ----------------------------------------------------------

    def _tool_write_file(self, args: dict[str, Any]) -> ToolOutcome:
        raw = str(args.get("path") or "")
        content = str(args.get("content") or "")
        path, denial = self._resolve(raw, Intent.WRITE, "write_file")
        if denial:
            return denial
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        path.write_text(content, encoding="utf-8")
        return ToolOutcome(
            f"{'Updated' if existed else 'Created'} {raw} ({len(content):,} characters)."
        )

    def _tool_edit_file(self, args: dict[str, Any]) -> ToolOutcome:
        raw = str(args.get("path") or "")
        old = str(args.get("old_text") or "")
        new = str(args.get("new_text") or "")
        path, denial = self._resolve(raw, Intent.WRITE, "edit_file")
        if denial:
            return denial
        if not path.is_file():
            return ToolOutcome(f"Not a file: {raw}", is_error=True)
        text = path.read_text(encoding="utf-8", errors="replace")
        occurrences = text.count(old)
        if occurrences == 0:
            return ToolOutcome(f"That exact text does not appear in {raw}.", is_error=True)
        if occurrences > 1:
            # Refused rather than replacing the first: an ambiguous edit that
            # silently picks one is how the wrong line gets changed.
            return ToolOutcome(
                f"That text appears {occurrences} times in {raw}; "
                "include more surrounding context so it is unique.",
                is_error=True,
            )
        path.write_text(text.replace(old, new), encoding="utf-8")
        return ToolOutcome(f"Edited {raw}.")

    # ---- git --------------------------------------------------------------

    def _tool_git_status(self, args: dict[str, Any]) -> ToolOutcome:
        status = gitutil.status(self.root)
        lines = [f"On {status.branch or 'detached HEAD'}"]
        if status.tracked:
            lines += ["", "Changed:"]
            lines += [f"  {f.index}{f.worktree}  {f.path}" for f in status.tracked]
        if status.untracked:
            lines += ["", "Untracked:"]
            lines += [f"  {path}" for path in status.untracked[:MAX_ENTRIES]]
        if not status.tracked and not status.untracked:
            lines.append("Clean working tree.")
        return ToolOutcome("\n".join(lines))

    def _tool_git_diff(self, args: dict[str, Any]) -> ToolOutcome:
        raw = str(args.get("path") or "")
        command = ["diff"]
        if raw:
            command += ["--", raw]
        output = gitutil.git(self.root, *command, check=False)
        return ToolOutcome(output or "No uncommitted changes.")

    # ---- verification -----------------------------------------------------

    def _tool_run_checks(self, args: dict[str, Any]) -> ToolOutcome:
        """Run the project's verification commands.

        Allowlisted, never a command the model supplies: the value of this tool
        over `terminal` is precisely that it cannot be talked into running
        something else. A project with nothing configured says so, rather than
        reporting success - "nothing to check" is not a pass, which is the rule
        the task lifecycle already enforces.
        """
        runner = VerificationRunner(self.store, self.project)
        if not runner.commands():
            return ToolOutcome(
                "This project has no verification commands configured, so there "
                "is nothing to run. Configure them in Settings before relying on "
                "a pass here.",
                is_error=True,
            )
        run = runner.run_checks(self.root)
        lines = [f"Ran {len(run.checks)} check(s) in {run.seconds:.1f}s", ""]
        for result in run.checks:
            mark = "PASS" if result.passed else "FAIL"
            lines.append(f"{mark}  {result.command}")
            if not result.passed:
                lines += [f"        {name}" for name in result.failing[:20]]
                if result.stderr_tail:
                    lines.append(f"        {result.stderr_tail.splitlines()[-1][:200]}")
        return ToolOutcome("\n".join(lines))

    # ---- the shell --------------------------------------------------------

    def _tool_terminal(self, args: dict[str, Any]) -> ToolOutcome:
        """Run a shell command, judged by the same rules an agent's shell is.

        `decide_command` is the function `ScopeEnforcer.check_command` calls, not
        a copy of it. A command whose write target is visible is judged against
        scope; one that smuggles code through an argument is refused; an
        unbounded program is allowed under `guarded` because refusing it would
        mean the model cannot run the project's tests.
        """
        command = str(args.get("command") or "").strip()
        if not command:
            return ToolOutcome("A command is required.", is_error=True)

        decision = decide_command(self.policy, self.shell_policy, command, self.root)
        if not decision.allowed:
            return self._deny("terminal", decision.path, decision.reason)

        completed = proc.run(
            command,
            cwd=self.root,
            shell=True,
            timeout=COMMAND_TIMEOUT,
        )
        body = (completed.stdout or "") + (completed.stderr or "")
        status = "" if completed.returncode == 0 else f"\n[exit {completed.returncode}]"
        return ToolOutcome(
            (body.strip() or "(no output)") + status,
            is_error=completed.returncode != 0,
        )


    # ---- delegation -------------------------------------------------------

    def _tool_spawn_task(self, args: dict[str, Any]) -> ToolOutcome:
        """Hand a piece of work to the autonomous engine.

        This is the join between the two halves of PEGASUS, and it deliberately
        adds no new machinery: the task is created, scoped and promoted through
        the same store calls `pegasus task create` uses, and started through
        `execution.spawn_run` - the same detached subprocess the scheduler and
        the dashboard already use. A chat-specific way to start a run would be a
        second control plane, which is the thing this design has avoided
        everywhere else.

        **A spawned task is not bound by this conversation's scope.** It carries
        its own, declared here, and is enforced against it by the hook exactly as
        any other task is. That is why `write_scope` is required rather than
        inherited: a task that silently borrowed a chat's grants would widen a
        boundary somebody set for a different purpose.
        """
        title = str(args.get("title") or "").strip()
        objective = str(args.get("objective") or "").strip()
        raw_scope = args.get("write_scope") or []
        scope = [str(g) for g in raw_scope if str(g).strip()]

        if not title or not objective:
            return ToolOutcome("A title and an objective are required.", is_error=True)
        if not scope:
            # The same floor an unscoped task has. Refused here rather than
            # created-and-useless, because a task that can write nothing will
            # fail at its first edit having already provisioned a worktree.
            return ToolOutcome(
                "A write_scope is required - an unscoped task can write nothing "
                "and would fail at its first edit.",
                is_error=True,
            )

        agents = [a for a in self.store.list_agents() if a.enabled]
        if not agents:
            return ToolOutcome(
                "No agents are registered, so there is nothing to run the task. "
                "Register one in Settings first.",
                is_error=True,
            )

        task = self.store.create_task(
            self.project.id,
            title,
            objective=objective,
            scope=[(glob, ScopeMode.WRITE) for glob in scope],
            # Provenance only: the task's scope is still its own, never the chat's.
            origin_thread_id=self.thread.id,
        )
        # DISCOVERED -> PLANNED -> READY, the path `promote` takes. Only READY
        # tasks may start, and only a person (or this, on their behalf) produces
        # READY - work nobody accepted never starts on its own.
        for target in (TaskState.PLANNED, TaskState.READY):
            self.store.set_task_state(task.id, target)
        task = self.store.get_task_by_id(task.id)

        spawned = execution.spawn_run(self.store, self.project, task)
        if not spawned.started:
            return ToolOutcome(
                f"Created {task.ref} but could not start it: {spawned.reason}",
                is_error=True,
            )

        log.info(
            "TASK_SPAWNED_FROM_CHAT",
            f"{self.thread.ref} spawned {task.ref}",
            project_id=self.project.id,
            thread_ref=self.thread.ref,
            task_ref=task.ref,
        )
        return ToolOutcome(
            f"Started {task.ref}: {title}\n"
            f"  scope   {', '.join(scope)}\n"
            f"  agent   {agents[0].name}\n"
            f"  pid     {spawned.pid}\n\n"
            "It runs unattended in its own worktree and must pass verification "
            "and the integration gate before it can complete. Check on it with "
            f"task_status({task.ref!r})."
        )

    def _tool_remember(self, args: dict[str, Any]) -> ToolOutcome:
        """Propose a durable fact. It is not memory until a person agrees.

        The memory rules forbid an agent mid-run writing facts about its own work, because
        a confident wrong entry poisons every future context packet. It does not
        forbid memory *originating* in a conversation - a person stating
        something durable there is the same act as `pegasus memory add`, and the
        rule exists because an agent is an unreliable narrator, not because
        humans need permission.

        The proposal is what separates the two. It is stored, shown and
        discardable, and `list_memory`/`search_memory` exclude it from every
        retrieval path until it is confirmed - so a suggestion cannot reach a
        prompt through anybody forgetting to filter it.
        """
        statement = str(args.get("statement") or "").strip()
        if not statement:
            return ToolOutcome("A statement is required.", is_error=True)
        why = str(args.get("why") or "").strip()
        paths = [str(p) for p in (args.get("paths") or []) if str(p).strip()]

        existing = {m.statement for m in self.store.list_memory(
            self.project.id, include_invalidated=True, include_proposals=True, limit=500
        )}
        if statement in existing:
            return ToolOutcome("That is already recorded; nothing to add.")

        entry = self.store.add_memory(
            self.project.id,
            MemoryKind.DECISION,
            statement,
            detail=why,
            # Lower than a harvested fact. That one came from work whose checks
            # passed; this came from a conversation, and the confidence should
            # say so even after somebody confirms it.
            confidence=0.5,
            source_paths=paths,
            confirmed_by=None,
            proposed_by=self.thread.ref,
        )
        log.info(
            "MEMORY_PROPOSED",
            f"{self.thread.ref} proposed: {statement}",
            project_id=self.project.id,
            thread_ref=self.thread.ref,
        )
        return ToolOutcome(
            f"Proposed (#{entry.id}): {statement}\n\n"
            "It is waiting for the person to confirm it in the Memory tab. Until "
            "they do it is not used anywhere - say what you proposed so they know "
            "to look."
        )

    def _tool_task_status(self, args: dict[str, Any]) -> ToolOutcome:
        ref = str(args.get("ref") or "").strip()
        if not ref:
            return ToolOutcome("A task ref is required.", is_error=True)
        try:
            task = self.store.get_task(self.project.id, ref)
        except Exception:
            return ToolOutcome(f"No task {ref} in this project.", is_error=True)

        lines = [
            f"{task.ref}  {task.title}",
            f"  state    {task.state.value}",
            f"  attempts {task.attempt_count}",
        ]
        if task.branch:
            lines.append(f"  branch   {task.branch}")

        runs = self.store.list_runs(task.id)
        if runs:
            latest = runs[-1]
            lines.append(
                f"  run {latest.attempt}: {latest.state.value}"
                + (f" ({latest.exit_class.value})" if latest.exit_class else "")
            )
            lines.append(
                f"  tokens   {latest.total_tokens:,}   cost ${latest.cost:.4f}"
            )
        verifications = self.store.list_verifications(task.id)
        if verifications:
            latest = verifications[-1]
            verdict = "passed" if latest.passed else "failed"
            lines.append(f"  checks   {verdict}")
            if latest.newly_failing:
                lines.append(f"    newly failing: {', '.join(latest.newly_failing[:10])}")
        return ToolOutcome("\n".join(lines))


def enforce_for_thread(
    store: Store,
    project: Project,
    thread: Thread,
    *,
    paths: list[str] | None = None,
    command: str | None = None,
    intent: Intent = Intent.WRITE,
    workspace_root: str | Path | None = None,
) -> Decision:
    """Decide a pending tool call for a conversation, and record a denial.

    This is the entry point `pegasus scope hook` uses when a *runtime* provider -
    Claude Code - executes its own tools. Those calls never reach `ToolGateway`,
    so without this they would be judged by nothing.

    It deliberately reuses the gateway's own construction (`for_thread`) rather
    than assembling a policy by hand: `strict_reads`, the shell policy and its
    unreadable-setting fallback are all decisions that must not differ between
    the two paths just because a different function built the policy.

    One denied path denies the call, as it does for tasks.
    """
    gateway = ToolGateway.for_thread(store, project, thread)
    if workspace_root is not None:
        gateway.root = Path(workspace_root)

    if command:
        decision = decide_command(
            gateway.policy, gateway.shell_policy, command, gateway.root
        )
        if not decision.allowed:
            gateway._deny("shell", decision.path, decision.reason)
        return decision

    for raw in paths or []:
        decision = gateway.policy.decide(raw, intent, gateway.root)
        if not decision.allowed:
            gateway._deny("tool", decision.path, decision.reason)
            return decision
    return Decision(True, (paths or [""])[0], intent, "within the granted scope")


def granted_scope(store: Store, thread: Thread) -> list[str]:
    """The globs this conversation may write, for the UI to show.

    Shown because a person needs to know what they have handed over. A boundary
    nobody can see is one nobody can check.
    """
    return [
        row.path_glob
        for row in store.list_thread_scope(thread.id)
        if row.mode is ScopeMode.WRITE
    ]
