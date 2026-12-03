"""The adapter interface, and the run loop every adapter shares.

An adapter's hardest job is not invoking a CLI - it is **classifying how a run
ended**. Quota exhaustion, auth failure, crash and clean completion all arrive as
exit codes and stderr text that vary by vendor and by version, and each drives a
different orchestrator response (README Risk 10). That classifier is the most
brittle surface in the system, so it is the part an adapter must implement itself;
everything mechanical is here, shared.

A subclass implements four things and inherits the rest:

    discover()        what this installed version can actually do
    build_command()   how to launch it non-interactively
    parse_stream()    vendor output -> normalized StreamEvent
    classify_exit()   how the run ended -> normalized ExitClass

Two invariants the base loop enforces so no adapter can forget them:

  * **Capture is not optional.** Every observed edit, command, decision and token
    goes through RunRecorder. A checkpoint is a fold over that log, so an adapter
    that records nothing produces a task no other agent can resume.
  * **Scope is enforced at the tool boundary, not observed afterwards.** The loop
    refuses to launch an agent that cannot ask permission before writing, because
    watching a stream tells you a file was edited only once it already has been.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from .. import obslog, proc
from ..budget import BudgetGuard, Verdict, scheduling_halted
from ..db.store import Store
from ..enums import (
    STOP_INTENT_EXIT,
    ExitClass,
    StopIntent,
    TaskState,
    WorkspaceState,
)
from ..events import RunRecorder
from ..lifecycle import can_transition
from ..models import Agent, Project, Run, Task, Workspace
from ..worktree import WorktreeManager

#: How often the loop wakes to check budgets and beat, even when the agent is
#: silent. A wall-clock cap must fire on a hung agent, which by definition emits
#: nothing.
POLL_SECONDS = 1.0

#: Grace period between asking an agent to stop and killing it.
TERMINATE_GRACE = 10.0

log = obslog.get_logger("runner")


class AdapterError(Exception):
    pass


class CapabilityMissing(AdapterError):
    """The installed CLI cannot do something the orchestrator requires.

    Raised rather than worked around: silently running an agent that cannot be
    scope-limited would make every "safe parallel" guarantee false.
    """


@dataclass
class Capabilities:
    """What one installed version of one agent can do.

    Discovered by probing, never assumed. Flags and hook names change between
    versions, so an adapter asks the binary what it supports and records the
    answer on the agent row.
    """

    executable: str
    version: str | None = None
    flags: dict[str, str | None] = field(default_factory=dict)
    non_interactive: bool = False
    stream_json: bool = False
    permission_hook: bool = False
    resume: bool = False
    reports_usage: bool = False
    discovered_at: str = ""
    notes: list[str] = field(default_factory=list)
    account_email: str | None = None
    organization: str | None = None
    config_dir: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "executable": self.executable,
            "version": self.version,
            "flags": self.flags,
            "non_interactive": self.non_interactive,
            "stream_json": self.stream_json,
            "permission_hook": self.permission_hook,
            "resume": self.resume,
            "reports_usage": self.reports_usage,
            "discovered_at": self.discovered_at,
            "notes": self.notes,
            "account_email": self.account_email,
            "organization": self.organization,
            "config_dir": self.config_dir,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Capabilities:
        return cls(
            executable=data.get("executable", ""),
            version=data.get("version"),
            flags=data.get("flags", {}),
            non_interactive=bool(data.get("non_interactive")),
            stream_json=bool(data.get("stream_json")),
            permission_hook=bool(data.get("permission_hook")),
            resume=bool(data.get("resume")),
            reports_usage=bool(data.get("reports_usage")),
            discovered_at=data.get("discovered_at", ""),
            notes=list(data.get("notes", [])),
            account_email=data.get("account_email"),
            organization=data.get("organization"),
            config_dir=data.get("config_dir"),
        )


@dataclass
class StreamEvent:
    """One normalized thing an agent reported.

    Vendor stream formats differ in everything except what they are describing, so
    adapters translate into this and the loop never learns a vendor's shape.
    """

    kind: str  # text | tool_use | tool_result | usage | error | result
    text: str = ""
    tool: str | None = None
    paths: list[str] = field(default_factory=list)
    command: str | None = None
    exit_code: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    is_error: bool = False
    #: On a `result`: the agent's final answer, when the vendor reports one.
    output: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class LaunchContext:
    """Everything an adapter needs to build a command line."""

    task: Task
    workspace: Workspace
    prompt: str
    capabilities: Capabilities
    scope_hook: list[str] | None = None
    resume_token: str | None = None

    @property
    def cwd(self) -> Path:
        return Path(self.workspace.path)


@dataclass
class RunOutcome:
    run: Run
    exit_class: ExitClass
    detail: str
    events: int = 0
    budget_verdict: Verdict | None = None

    @property
    def ok(self) -> bool:
        return self.exit_class is ExitClass.SUCCESS


class AgentAdapter(ABC):
    """One coding agent, behind a stable interface."""

    key: ClassVar[str]
    display_name: ClassVar[str]
    #: Candidate executables, tried in order. Discovery reports which was found.
    executables: ClassVar[tuple[str, ...]] = ()
    #: Environment variables carrying the *agent's own* credential.
    #:
    #: Worktrees strip everything that looks like a secret (section 11.2), which is
    #: right for the target project's credentials and wrong for the agent's: an
    #: agent that cannot authenticate cannot work. The two are different things and
    #: only the adapter knows which names belong to it, so it names them here and
    #: the runner passes exactly those through.
    credential_env: ClassVar[tuple[str, ...]] = ()

    #: Which wire format this agent's permission hook speaks. The boundary command
    #: is shared, so it has to be *told* which dialect it is answering in - sniffing
    #: the request would put vendor branching back in the one place the design
    #: keeps free of it. "pegasus" is the native protocol.
    scope_hook_dialect: ClassVar[str] = "pegasus"

    def __init__(self, capabilities: Capabilities | None = None) -> None:
        self.capabilities = capabilities or type(self).discover()

    # ---- what a subclass must provide ------------------------------------

    @classmethod
    @abstractmethod
    def discover(
        cls, executable: str | None = None, config_dir: str | None = None
    ) -> Capabilities:
        """Probe the installed binary. Never assume a flag exists - look.

        `config_dir` names an isolated per-account configuration directory to
        probe *instead of* the caller's own environment. It exists because one
        machine can hold several accounts for the same vendor, and "which
        account is this agent?" is a property of the agent being registered, not
        of the shell the orchestrator happens to be running in. An adapter whose
        CLI has no such notion may ignore it.
        """

    @abstractmethod
    def build_command(self, ctx: LaunchContext) -> list[str]:
        """The non-interactive command line for this run."""

    @abstractmethod
    def parse_stream(self, line: str) -> list[StreamEvent]:
        """Translate one line of vendor output. Unknown shapes return []."""

    @abstractmethod
    def classify_exit(self, returncode: int, stderr: str, stdout_tail: str) -> tuple[ExitClass, str]:
        """The brittle surface: how did this run end?

        Must return one of the seven normalized classes. The raw signal it
        classified from is returned alongside so a wrong guess is diagnosable
        without re-running the agent.
        """

    # ---- optional hooks ---------------------------------------------------

    def environment(self, ctx: LaunchContext, base_env: dict[str, str]) -> dict[str, str]:
        """Adjust the environment the agent runs with. Default: unchanged."""
        return base_env

    def resume_token(self, store: Store, task: Task) -> str | None:
        """Vendor-side conversation id to continue, if the CLI supports one.

        Deliberately optional and never required: continuity comes from the
        checkpoint, not from a vendor's conversation history (Decision 4).
        """
        return None

    # ---- helpers ----------------------------------------------------------

    @classmethod
    def find_executable(cls, executable: str | None = None) -> str | None:
        for candidate in ([executable] if executable else list(cls.executables)):
            found = shutil.which(candidate)
            if found:
                return found
        return None

    @staticmethod
    def _probe(executable: str, *args: str, timeout: int = 20) -> tuple[int, str]:
        try:
            result = subprocess.run(
                [executable, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                **proc.hidden(),
            )
        except (OSError, subprocess.SubprocessError):
            return -1, ""
        return result.returncode, f"{result.stdout}\n{result.stderr}"


# ---------------------------------------------------------------------------
# The shared run loop
# ---------------------------------------------------------------------------


class AgentRunner:
    """Drives one attempt: spawn, capture, enforce, classify.

    Everything here is agent-independent on purpose. If a behaviour differs
    between agents it belongs in the adapter; if it must not differ - capture,
    budgets, scope, state transitions - it belongs here, where no adapter can skip
    it.
    """

    def __init__(
        self,
        store: Store,
        project: Project,
        adapter: AgentAdapter,
        agent: Agent,
        require_scope_enforcement: bool | None = None,
    ) -> None:
        self.store = store
        self.project = project
        self.adapter = adapter
        self.agent = agent
        self.worktrees = WorktreeManager(store, project)
        if require_scope_enforcement is None:
            require_scope_enforcement = bool(
                store.get_setting("require_scope_enforcement", True)
            )
        self.require_scope_enforcement = require_scope_enforcement

    # ---- preflight --------------------------------------------------------

    def scope_hook_command(self) -> list[str]:
        """How the agent should call back to ask permission.

        `pegasus scope hook` is the boundary built at step 5; the adapter only has
        to tell its CLI to call it.

        The only argument is the dialect, because the boundary command cannot
        answer a vendor correctly without knowing which protocol it is speaking and
        must not guess by inspecting the payload. Everything else - which project,
        task and run - still travels in the environment the runner exports, which
        avoids shell-quoting a project name containing spaces and is the only way
        the hook can attribute a denial to a run.

        **Invoked through this interpreter, not through `pegasus` on PATH.** A bare
        `pegasus` resolves inside an activated virtualenv and nowhere else, so the
        boundary silently stopped existing whenever a run was launched from an
        environment that had not activated one - a service, a scheduler, a
        different shell. The hook failing to launch is not a safe failure: for
        Claude Code a hook that does not answer means "no opinion", and the call
        falls through to the default rules.

        `sys.executable -m pegasus` is the same form `Scheduler.execute` and
        `execution.spawn_run` already use to launch runs. It needs no PATH entry
        and no activation, it cannot pick up a *different* PEGASUS than the one
        supervising the run, and it stays correct when the orchestrator is
        installed as a zipapp or run from a checkout.
        """
        return [
            sys.executable,
            "-m",
            "pegasus",
            "scope",
            "hook",
            "--format",
            self.adapter.scope_hook_dialect,
        ]

    def preflight(self, task: Task) -> Workspace:
        """Refuse to start a run that cannot be safe, before anything spawns."""
        # This is the final launch boundary, so direct users of AgentRunner cannot
        # bypass the global breaker even if they do not go through TaskPipeline.
        halted = scheduling_halted(self.store, self.project.id)
        if not halted.ok:
            raise AdapterError(halted.reason)
        caps = self.adapter.capabilities
        if not caps.non_interactive:
            raise CapabilityMissing(
                f"{self.adapter.display_name} at {caps.executable} has no non-interactive "
                "mode; the orchestrator cannot drive it"
            )
        if self.require_scope_enforcement and not caps.permission_hook:
            raise CapabilityMissing(
                f"{self.adapter.display_name} cannot enforce file scope at the tool "
                "boundary, so parallel work with it is not safe. Set "
                "require_scope_enforcement=false to override deliberately."
            )
        if not self.store.list_scope(task.id):
            if self.require_scope_enforcement is False:
                from ..enums import ScopeMode
                self.store.add_scope(task.id, "**", ScopeMode.WRITE)
            else:
                raise AdapterError(
                    f"{task.ref} declares no file scope; every write would be denied"
                )

        workspace = self.store.workspace_for_task(task.id)
        if workspace is None:
            raise AdapterError(
                f"{task.ref} has no workspace; run `pegasus workspace provision {task.ref}`"
            )
        if workspace.state not in (WorkspaceState.READY, WorkspaceState.IN_USE):
            raise AdapterError(
                f"workspace for {task.ref} is {workspace.state.value}, not ready"
            )
        return workspace

    # ---- the loop ---------------------------------------------------------

    def run(
        self,
        task: Task,
        prompt: str,
        resumed_from: int | None = None,
        timeout: int | None = None,
    ) -> RunOutcome:
        workspace = self.preflight(task)
        ctx = LaunchContext(
            task=task,
            workspace=workspace,
            prompt=prompt,
            capabilities=self.adapter.capabilities,
            scope_hook=self.scope_hook_command(),
            resume_token=self.adapter.resume_token(self.store, task),
        )
        command = self.adapter.build_command(ctx)
        env = self.worktrees.build_env(ctx.cwd)
        # Put back the agent's own credentials, which the blanket strip removed
        # along with the project's. Nothing else secret-looking comes back.
        for name in self.adapter.credential_env:
            value = os.environ.get(name)
            if value is not None:
                env[name] = value
        env = self.adapter.environment(ctx, env)
        env["PEGASUS_PROJECT"] = self.project.name
        env["PEGASUS_TASK"] = task.ref

        # The task's own lifecycle has to record that an agent holds it, or
        # RUNNING is a state only the run ever reaches and the task looks idle
        # while an agent is editing its files. Advanced only where the transition
        # is legal: a task that arrived here from somewhere the lifecycle does not
        # connect to ASSIGNED is left where it is rather than forced through
        # transitions it never made.
        self._advance(task, TaskState.ASSIGNED)

        run = self.store.start_run(
            task.id, self.agent.id, workspace_id=workspace.id, resumed_from=resumed_from
        )
        # Bound once, here, so every record from this run carries the correlation
        # an operator filters on. The command is logged as its argv *shape* - the
        # program and flag count - never joined with the prompt, which can carry
        # anything the task's objective carried.
        runlog = log.bind(
            project_id=self.project.id,
            task_id=task.id,
            task_ref=task.ref,
            run_id=run.id,
            agent=self.agent.name,
        )
        runlog.info(
            "RUN_STARTING",
            f"{task.ref} attempt #{run.attempt} on {self.agent.name}",
            adapter=self.adapter.key,
            executable=ctx.capabilities.executable,
            argv_length=len(command),
            resumed_from=resumed_from,
            workspace=str(ctx.cwd),
            scope_rules=len(self.store.list_scope(task.id)),
        )
        # The run row exists before the process does, so a crash between the two
        # leaves a reconcilable record rather than an invisible orphan.
        env["PEGASUS_RUN"] = str(run.id)
        self.worktrees.mark_in_use(workspace.id)
        recorder = RunRecorder(self.store, run.id)
        recorder.prompt_sent(prompt[:2000])

        try:
            # Through `proc.popen`, which starts the agent in its own process
            # group where the platform has one. An agent runs tests and build
            # tools; stopping it has to mean stopping those too, or a budget that
            # trips leaves the expensive part still running.
            process = proc.popen(
                command,
                cwd=ctx.cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            # The one failure with no event log behind it: the process never
            # existed, so nothing recorded anything. Without this line the only
            # evidence is a CRASH with no cause, which is one of the shapes the
            # five unexplained historical failures could have taken.
            runlog.error(
                "RUN_LAUNCH_FAILED",
                f"could not launch {ctx.capabilities.executable}: {exc}",
                error_type=type(exc).__name__,
                executable=ctx.capabilities.executable,
            )
            self.store.finish_run(run.id, ExitClass.CRASH, f"could not launch: {exc}")
            self.worktrees.release_to_ready(workspace.id)
            return RunOutcome(self.store.get_run(run.id), ExitClass.CRASH, str(exc))

        self.store.mark_run_running(run.id, process.pid)
        self._advance(task, TaskState.RUNNING)
        runlog.info(
            "RUN_STARTED", f"{task.ref} is running as pid {process.pid}", pid=process.pid
        )
        guard = BudgetGuard(self.store, self.store.get_run(run.id))
        outcome = self._pump(process, run, recorder, guard, timeout, runlog)
        self.worktrees.release_to_ready(workspace.id)
        final = self.store.get_run(run.id)
        runlog.info(
            "RUN_ENDED",
            f"{task.ref} ended {outcome.exit_class.value}: {outcome.detail}",
            exit_class=outcome.exit_class.value,
            detail=outcome.detail,
            events=outcome.events,
            input_tokens=final.input_tokens,
            output_tokens=final.output_tokens,
            cost=final.cost,
            task_state=self.store.get_task_by_id(task.id).state.value,
        )
        return outcome

    def _pump(
        self,
        process: subprocess.Popen[str],
        run: Run,
        recorder: RunRecorder,
        guard: BudgetGuard,
        timeout: int | None,
        runlog: obslog.Logger | None = None,
    ) -> RunOutcome:
        """Read the agent's output while enforcing budgets and liveness.

        Output is read on a thread and consumed with a timeout so the loop keeps
        ticking while the agent is silent - a hung agent emits nothing, and that is
        exactly when a wall-clock cap has to fire.
        """
        lines: queue.Queue[tuple[str, str] | None] = queue.Queue()
        readers = [
            threading.Thread(target=self._drain, args=(process.stdout, "out", lines), daemon=True),
            threading.Thread(target=self._drain, args=(process.stderr, "err", lines), daemon=True),
        ]
        for reader in readers:
            reader.start()

        runlog = runlog or log
        stderr_parts: list[str] = []
        stdout_tail: list[str] = []
        event_count = 0
        finished_readers = 0
        last_beat = time.monotonic()
        breach: Verdict | None = None
        stop: StopIntent | None = None
        deadline = time.monotonic() + timeout if timeout else None

        while True:
            try:
                item = lines.get(timeout=POLL_SECONDS)
            except queue.Empty:
                item = ()

            if item is None:
                finished_readers += 1
                if finished_readers >= len(readers) and process.poll() is not None:
                    break
            elif item:
                channel, line = item
                if channel == "err":
                    stderr_parts.append(line)
                else:
                    stdout_tail.append(line)
                    del stdout_tail[:-40]
                    for event in self.adapter.parse_stream(line):
                        event_count += 1
                        verdict = self._record(recorder, guard, event)
                        if verdict is not None and not verdict.ok:
                            breach = verdict
                            break
            # `is not None`, not truthiness: a Verdict is falsey when it *passed*,
            # so `if breach:` would silently never fire on a breach.
            if breach is not None:
                break

            now = time.monotonic()
            if now - last_beat >= POLL_SECONDS:
                recorder.heartbeat()
                last_beat = now
                # A deliberate stop is checked before the budget, because a
                # person asking for one outranks a cap the run has not hit yet -
                # and because reporting BUDGET_EXCEEDED for a run somebody paused
                # would be a true sentence about the wrong event.
                #
                # No new transport is needed for this. The loop already re-reads
                # the database every beat for `guard.check()`, so the request
                # arrives the same way the budget does: as durable state, from
                # whichever process wrote it.
                stop = self.store.stop_request(run.task_id)
                if stop is not None:
                    break
                verdict = guard.check()
                if not verdict.ok:
                    breach = verdict
                    break
            if deadline and now > deadline:
                breach = Verdict(
                    False, None, now - (deadline - (timeout or 0)), timeout, "runner timeout"
                )
                break
            if item == () and process.poll() is not None and lines.empty():
                break

        if stop is not None:
            # Stop the agent and everything it started, with the agent grace
            # period rather than the timeout one: this run did not blow a
            # deadline, and its last flushed events are what the checkpoint needs.
            self._terminate(process)
            exit_class = STOP_INTENT_EXIT[stop]
            recorder.stopped(stop, by=self.store.get_task_by_id(run.task_id).stop_requested_by)
            # Explicitly, never through `classify_exit`: both adapters read a
            # signal-terminated process as CANCELLED, so a pause routed through
            # classification would come back as an abandonment. `finish_run`
            # takes it from here and routes the task through EXIT_TO_TASK_STATE,
            # which is the same path every other ending uses.
            finished = self.store.finish_run(
                run.id, exit_class, f"{stop.value} requested by a person"
            )
            # The request has been carried out. Leaving it set would stop the
            # next run the instant it started.
            self.store.clear_stop_request(run.task_id)
            runlog.info(
                "RUN_STOPPED",
                f"stopped on request: {stop.value}",
                intent=stop.value,
                exit_class=exit_class.value,
                events=event_count,
            )
            return RunOutcome(finished, exit_class, f"{stop.value}d by request", event_count)

        if breach is not None:
            self._terminate(process)
            recorder_run = guard.trip(breach)
            runlog.warning(
                "BUDGET_EXCEEDED",
                f"budget breached: {breach.reason}",
                reason=breach.reason,
                cap=breach.cap.value if breach.cap else None,
                used=breach.used,
                limit=breach.limit,
                events=event_count,
            )
            return RunOutcome(recorder_run, ExitClass.TIMEOUT, breach.reason, event_count, breach)

        returncode = process.wait()
        stderr = "".join(stderr_parts)
        # Joined with newlines: the classifier scans this line by line looking for
        # the structured result object, and concatenating would hide it.
        tail = chr(10).join(stdout_tail)
        exit_class, detail = self.adapter.classify_exit(returncode, stderr, tail)
        # The evidence, kept next to the classification of it. `exit_detail` says
        # what the adapter concluded; this is what it concluded *from*, so a wrong
        # conclusion is diagnosable without re-running the agent. Bounded by the
        # store, and it is the agent's own output rather than its prompt.
        self.store.record_result_tail(run.id, f"{tail}\n--- stderr ---\n{stderr}")
        finished = self.store.finish_run(run.id, exit_class, detail)
        if exit_class is not ExitClass.SUCCESS:
            runlog.error(
                "RUN_FAILED",
                f"classified {exit_class.value}: {detail}",
                exit_class=exit_class.value,
                returncode=returncode,
                detail=detail,
                events=event_count,
                # Bounded and redacted by the logger. Enough to see an auth or
                # quota message that the classifier may have read wrongly.
                stderr_tail=stderr[-1000:],
            )
        return RunOutcome(finished, exit_class, detail, event_count)

    def _advance(self, task: Task, target: TaskState) -> None:
        """Move the task if the lifecycle allows it, and never force.

        Forcing here would defeat the point: an illegal transition means the task
        did not arrive by a path the lifecycle knows about, and writing the state
        anyway is what makes a state machine stop being one.
        """
        current = self.store.get_task_by_id(task.id).state
        if can_transition(current, target):
            self.store.set_task_state(task.id, target)

    @staticmethod
    def _drain(pipe: Any, channel: str, sink: queue.Queue[Any]) -> None:
        try:
            for line in iter(pipe.readline, ""):
                sink.put((channel, line.rstrip("\n")))
        except (OSError, ValueError):
            pass
        finally:
            sink.put(None)

    def _record(
        self, recorder: RunRecorder, guard: BudgetGuard, event: StreamEvent
    ) -> Verdict | None:
        """Translate one normalized event into the log, and meter what it cost."""
        match event.kind:
            case "usage":
                return guard.record_and_check(
                    event.input_tokens, event.output_tokens, event.cost
                )
            case "tool_use":
                for path in event.paths:
                    recorder.file_edited(path, summary=event.tool)
                if event.command:
                    recorder.command_run(event.command, event.exit_code or 0)
            case "tool_result":
                if event.is_error:
                    recorder.blocker(event.text[:500])
            case "error":
                recorder.blocker(event.text[:500])
            case "result":
                if event.output and event.output.strip():
                    recorder.result(event.output)
                if event.input_tokens or event.output_tokens or event.cost:
                    return guard.record_and_check(
                        event.input_tokens, event.output_tokens, event.cost
                    )
        return None

    @staticmethod
    def _terminate(process: subprocess.Popen[str]) -> None:
        """Ask, then insist - on the agent and on everything it started.

        An agent given no chance to flush loses its last events, which are the ones
        a checkpoint most needs, so the grace period stays. What changed is the
        reach: `proc.terminate_tree` stops the test runners and build tools the
        agent spawned, which a `terminate()` on the agent alone left running.
        """
        proc.terminate_tree(process, TERMINATE_GRACE)
