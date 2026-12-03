"""Adapter for the Google Antigravity CLI (`agy`).

The second vendor, and therefore the first real test of the adapter interface:
`agy` differs from Claude Code in almost every surface detail. Its prompt is the
*value* of a flag rather than a positional argument, its stream is keyed on
`event` rather than `type`, its terminal envelope reports a `status` enum rather
than a subtype string, and it reports no cost at all. None of that reaches the
orchestrator - the whole point of this file is that it stops here.

Three vendor facts drive most of the decisions below, and each is a documented
behaviour rather than an assumption:

  * **There is no per-tool permission callback.** Permissions are static
    `action(target)` rules in a *global* settings file, evaluated deny > ask >
    allow. There is no hook, command, or MCP mechanism a caller can install to
    approve one tool call at a time, so per-task file scope cannot be enforced at
    this agent's tool boundary. `discover()` says so, and `AgentRunner.preflight`
    refuses to launch - which is the correct refusal, not a gap to work around.
  * **A denied tool is "soft-denied".** Execution continues, the run still exits
    0, and a notice is emitted. So a run in which every write was refused looks
    like a success from the outside; the denial is only visible as
    `tool_info.error` on the step. Capturing that is what keeps the failure
    visible rather than quiet.
  * **The stream reports tokens but never cost.** A cost budget cannot be
    enforced from this agent's own output, so that is recorded as a capability
    note rather than silently reported as $0 spent.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from typing import Any, ClassVar

from ..enums import ExitClass
from .base import AdapterError, AgentAdapter, Capabilities, LaunchContext, StreamEvent

#: Flags the orchestrator needs, and the spellings to look for in `--help`.
#:
#: Note what is *not* probed: the short `-p`. The probe is a substring test, and
#: "-p" occurs inside "--print", "--prompt" and most option paragraphs, so it
#: would report present on any help text at all. Long spellings only.
FLAG_PROBES: dict[str, tuple[str, ...]] = {
    "print": ("--print", "--prompt"),
    "output_format": ("--output-format",),
    "input_format": ("--input-format",),
    "json_schema": ("--json-schema",),
    "model": ("--model",),
    "effort": ("--effort",),
    "agent": ("--agent",),
    "continue": ("--continue",),
    "conversation": ("--conversation",),
    "print_timeout": ("--print-timeout",),
    "sandbox": ("--sandbox",),
    "skip_permissions": ("--dangerously-skip-permissions",),
    # Probed but unused today. Antigravity keeps permissions in one global
    # settings file; if a version ever gains a way to deliver per-run rules, this
    # is where that will first become visible.
    "settings": ("--settings", "--settings-file", "--config-file"),
}

#: `result.status` -> normalized class. The terminal envelope is an enum, which is
#: a better signal than any amount of prose, so this table is the primary path.
#:
#: ERROR is absent on purpose: it says only *that* the run failed, and quota,
#: auth and timeout all arrive as ERROR while routing three different ways. It
#: falls through to the pattern table below.
STATUS_EXITS: dict[str, ExitClass] = {
    "SUCCESS": ExitClass.SUCCESS,
    "CANCELED": ExitClass.CANCELLED,
    "INTERRUPTED": ExitClass.CANCELLED,
    # Ended waiting for input that headless mode will never supply, or stopped
    # without reaching a terminal state at all. Neither is a success and neither
    # is a budget exhaustion; both are resumable and both want investigating, so
    # they classify as CRASH - wrong-but-visible.
    "WAITING": ExitClass.CRASH,
    "RUNNING": ExitClass.CRASH,
    "INVALID": ExitClass.CRASH,
}

#: Fallback classification, in order. First match wins, so the most specific
#: causes come first. Google's API surfaces its own canonical status strings
#: (RESOURCE_EXHAUSTED, UNAUTHENTICATED, PERMISSION_DENIED), which is why they sit
#: alongside the prose spellings.
EXIT_PATTERNS: tuple[tuple[ExitClass, re.Pattern[str]], ...] = (
    (
        ExitClass.QUOTA_LIMIT,
        re.compile(
            r"resource.?exhausted|usage limit|rate.?limit|quota|too many requests|429|"
            r"out of credits|insufficient.{0,20}credit|upgrade to continue",
            re.IGNORECASE,
        ),
    ),
    (
        ExitClass.AUTH_ERROR,
        re.compile(
            r"unauthenticated|permission.?denied|invalid api key|api key not valid|"
            r"authentication|unauthorized|401|403|not logged in|please log ?in|"
            r"expired.{0,20}token|no credentials|gemini_api_key",
            re.IGNORECASE,
        ),
    ),
    (
        ExitClass.TIMEOUT,
        re.compile(
            r"\btimed? ?out\b|deadline exceeded|print-timeout|max turns", re.IGNORECASE
        ),
    ),
    (
        ExitClass.CANCELLED,
        re.compile(r"\binterrupted\b|\bcancell?ed\b|sigint|sigterm", re.IGNORECASE),
    ),
)

#: How a tool name is read as an intent.
#:
#: Antigravity documents its *permission* vocabulary (`read_file`, `write_file`,
#: `command`, `mcp`, ...) but not the tool names that appear on a step, and the
#: set grows with every release. So the classification is by keyword against that
#: documented vocabulary rather than a fixed table that would silently stop
#: recognising a renamed tool. The raw name is recorded either way, so an
#: unrecognised tool shows up in the log as itself rather than vanishing.
COMMAND_KEYWORDS: tuple[str, ...] = ("command", "terminal", "shell", "bash", "exec")
WRITE_KEYWORDS: tuple[str, ...] = (
    "write", "edit", "create", "replace", "patch", "delete", "move", "rename",
)
READ_KEYWORDS: tuple[str, ...] = ("read", "view", "search", "grep", "glob", "list", "find")

#: Parameter keys that carry a filesystem path, most specific first.
PATH_KEYS: tuple[str, ...] = (
    "file_path", "absolute_path", "target_file", "notebook_path", "path", "filename", "file",
)
COMMAND_KEYS: tuple[str, ...] = ("command", "cmd", "script")

#: Extra wall clock given to the CLI's own `--print-timeout` beyond the task's
#: budget, so that PEGASUS's guard is the thing that fires and records the breach.
#: A vendor timeout arriving first would end the run correctly but attribute it to
#: nothing.
TIMEOUT_MARGIN_MINUTES = 1


class AntigravityAdapter(AgentAdapter):
    key: ClassVar[str] = "antigravity"
    display_name: ClassVar[str] = "Antigravity CLI"
    executables: ClassVar[tuple[str, ...]] = ("agy",)
    #: Exactly the two variables the CLI documents reading. Deliberately not
    #: `GOOGLE_API_KEY`, which the docs state is *not* consulted - passing it
    #: through would suggest an authenticated run that will in fact fail.
    credential_env: ClassVar[tuple[str, ...]] = (
        "GEMINI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
    )

    # ---- discovery --------------------------------------------------------

    @classmethod
    def discover(
        cls, executable: str | None = None, config_dir: str | None = None
    ) -> Capabilities:
        # Accepted and ignored: Antigravity's settings are a single global file
        # with no per-account directory, so there is nothing to point at. Saying
        # so here is the same honesty as `permission_hook=False` - the parameter
        # is part of the shared contract, and silently storing a value that
        # changes nothing would imply an isolation this CLI does not provide.
        found = cls.find_executable(executable)
        if not found:
            return Capabilities(
                executable=executable or "agy",
                discovered_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                notes=["executable not found on PATH"],
            )

        _, version_out = cls._probe(found, "--version")
        version = None
        match = re.search(r"(\d+\.\d+\.\d+)", version_out)
        if match:
            version = match.group(1)

        _, help_out = cls._probe(found, "--help")
        flags: dict[str, str | None] = {}
        for name, spellings in FLAG_PROBES.items():
            flags[name] = next((s for s in spellings if s in help_out), None)

        notes: list[str] = []
        if not help_out:
            notes.append("could not read --help; capabilities are unknown, not absent")

        stream_json = bool(flags["output_format"]) and "stream-json" in help_out
        if flags["output_format"] and not stream_json:
            notes.append(
                "--output-format found but stream-json not offered; the run will be "
                "classified from one final object instead of a live stream"
            )

        # Not probed - stated. Antigravity's permissions are static action rules in
        # a single global settings file with no per-call callback, so there is
        # nothing an orchestrator can install to gate one tool call against one
        # task's scope. Reporting this as a capability that merely was not found
        # would let a future flag flip it true without any scope actually being
        # delivered, which is the wrong-and-quiet failure this codebase avoids.
        notes.append(
            "no per-tool permission callback: permissions are static rules in the "
            "global settings file, so per-task file scope cannot be enforced at "
            "this agent's tool boundary"
        )
        notes.append("reports tokens but not cost; a cost budget cannot be enforced from its stream")

        return Capabilities(
            executable=found,
            version=version,
            flags=flags,
            non_interactive=bool(flags["print"]),
            stream_json=stream_json,
            permission_hook=False,
            resume=bool(flags["conversation"] or flags["continue"]),
            reports_usage=stream_json,
            discovered_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            notes=notes,
        )

    # ---- launching --------------------------------------------------------

    def build_command(self, ctx: LaunchContext) -> list[str]:
        caps = ctx.capabilities
        flags = caps.flags
        if not flags.get("print"):
            raise AdapterError("this Antigravity build has no --print mode")

        command = [caps.executable]

        if flags.get("output_format"):
            # stream-json is what makes the event log possible; json still gives a
            # classifiable envelope, just only at the end.
            command += [flags["output_format"], "stream-json" if caps.stream_json else "json"]

        if ctx.resume_token and flags.get("conversation"):
            command += [flags["conversation"], ctx.resume_token]

        # The CLI enforces its own headless timeout (5m by default), which would
        # otherwise end a longer-budgeted run before PEGASUS's guard could record
        # why. Only set when the task states a budget; inventing one would be
        # worse than the documented default.
        if flags.get("print_timeout") and ctx.task.max_wall_seconds:
            minutes = math.ceil(ctx.task.max_wall_seconds / 60) + TIMEOUT_MARGIN_MINUTES
            command += [flags["print_timeout"], f"{minutes}m"]

        # The prompt is the *value* of --print here, not a positional argument -
        # the first real divergence from Claude Code. It still goes last, so
        # `command[:-1]` remains a printable, promptless command line.
        command += [flags["print"], ctx.prompt]
        return command

    # ---- stream parsing ---------------------------------------------------

    def parse_stream(self, line: str) -> list[StreamEvent]:
        line = line.strip()
        if not line or not line.startswith("{"):
            return []
        try:
            message = json.loads(line)
        except ValueError:
            return []
        if not isinstance(message, dict):
            return []

        match message.get("event"):
            case "step_update":
                return self._from_step(message.get("step_update") or {})
            case "result":
                return self._from_result(message.get("result") or {})
            case "init":
                # A configuration snapshot, not work. Nothing to record.
                return []
            case _:
                return []

    def _from_step(self, step: dict[str, Any]) -> list[StreamEvent]:
        """One step of the agent's work.

        A step is reported twice - ACTIVE while it runs and DONE when it finishes -
        so everything countable is taken from the DONE report only. Recording an
        edit on both would double the log; metering usage on both would halve every
        token budget without anyone noticing.
        """
        events: list[StreamEvent] = []
        text = step.get("text_delta")
        if isinstance(text, str) and text:
            events.append(StreamEvent(kind="text", text=text, raw=step))

        if str(step.get("state") or "").upper() != "DONE":
            return events

        if step.get("step_type") == "tool":
            events.extend(self._from_tool(step))

        usage = step.get("usage") or {}
        if usage:
            events.append(self._usage_event(usage, step))
        return events

    def _from_tool(self, step: dict[str, Any]) -> list[StreamEvent]:
        info = step.get("tool_info") or {}
        name = info.get("name") or step.get("tool_name") or ""
        params = info.get("parameters") or {}
        if not isinstance(params, dict):
            params = {}

        lowered = name.lower()
        paths: list[str] = []
        command: str | None = None

        if any(word in lowered for word in COMMAND_KEYWORDS):
            for key in COMMAND_KEYS:
                value = params.get(key)
                if isinstance(value, str) and value:
                    command = value
                    break
        elif any(word in lowered for word in WRITE_KEYWORDS) and not any(
            word in lowered for word in READ_KEYWORDS
        ):
            for key in PATH_KEYS:
                value = params.get(key)
                if isinstance(value, str) and value:
                    paths.append(value)
                    break

        events = [
            StreamEvent(kind="tool_use", tool=name, paths=paths, command=command, raw=step)
        ]

        # A refused tool is soft-denied: the run continues and still exits 0, so
        # this is the only place the refusal is visible. Losing it would let a run
        # in which every write was denied report itself as a clean success.
        error = info.get("error")
        if isinstance(error, dict) and (error.get("message") or error.get("type")):
            detail = f"{error.get('type') or 'error'}: {error.get('message') or ''}".strip()
            events.append(
                StreamEvent(kind="tool_result", text=f"{name}: {detail}", is_error=True, raw=step)
            )
        return events

    @staticmethod
    def _usage_event(usage: dict[str, Any], raw: dict[str, Any]) -> StreamEvent:
        """Normalize a usage block.

        Thinking tokens are billed and generated like output, so they are counted
        as output. Cache reads are not added: they are a cheaper re-read of input
        already counted, and inflating the meter with them would trip budgets on
        work that was never done.
        """
        return StreamEvent(
            kind="usage",
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0)
            + int(usage.get("thinking_tokens") or 0),
            raw=raw,
        )

    def _from_result(self, result: dict[str, Any]) -> list[StreamEvent]:
        usage = result.get("usage") or {}
        status = str(result.get("status") or "")
        totals = self._usage_event(usage, result)
        # `response` carries the final answer in the headless envelope; like the
        # rest of this adapter it is unvalidated against a real `agy` binary.
        answer = result.get("response")
        return [
            StreamEvent(
                kind="result",
                text=status,
                output=answer if isinstance(answer, str) and status == "SUCCESS" else None,
                # No cost field exists in this envelope; reporting 0.0 as a
                # measurement would be a lie, so cost stays at its default and the
                # capability note says why.
                input_tokens=totals.input_tokens,
                output_tokens=totals.output_tokens,
                is_error=status not in ("", "SUCCESS"),
                raw=result,
            )
        ]

    # ---- the brittle surface ---------------------------------------------

    def classify_exit(
        self, returncode: int, stderr: str, stdout_tail: str
    ) -> tuple[ExitClass, str]:
        """How did this run end?

        The terminal envelope carries an explicit status enum, so it is believed
        first. Prose matching is the fallback for a process that died before
        emitting one, and for ERROR, which says only that something failed.
        """
        result = self._last_result(stdout_tail)
        if result is not None:
            status = str(result.get("status") or "").upper()
            known = STATUS_EXITS.get(status)
            if known is not None:
                return known, f"status: {status}"
            error = str(result.get("error") or "")
            classified = self._match_patterns(f"{status} {error}")
            if classified is not None:
                return classified[0], f"status: {status}: {classified[1]}"
            return ExitClass.CRASH, f"status: {status or 'ERROR'}: {error[:300]}".strip()

        if returncode == 0:
            return ExitClass.SUCCESS, "exit 0"

        if returncode < 0:
            return ExitClass.CANCELLED, f"terminated by signal {-returncode}"

        classified = self._match_patterns(f"{stderr}\n{stdout_tail}")
        if classified is not None:
            exit_class, evidence = classified
            return exit_class, f"exit {returncode}: {evidence}"

        # Unrecognized is CRASH on purpose: wrong-but-visible beats
        # wrong-and-quiet. Exit 2 - an unsupported message in stream mode - lands
        # here, which is right: it is a usage bug to fix, not a run to retry.
        return ExitClass.CRASH, f"exit {returncode}: {(stderr or stdout_tail).strip()[:300]}"

    @staticmethod
    def _match_patterns(text: str) -> tuple[ExitClass, str] | None:
        for exit_class, pattern in EXIT_PATTERNS:
            match = pattern.search(text)
            if match:
                return exit_class, match.group(0)
        return None

    @staticmethod
    def _last_result(stdout_tail: str) -> dict[str, Any] | None:
        """The terminal envelope, in either output format.

        stream-json wraps it as `{"event": "result", "result": {...}}`; plain json
        prints the same object bare. Accepting both means a build without
        stream-json is still classified from structure rather than from prose.
        """
        for line in reversed(stdout_tail.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("event") == "result" and isinstance(message.get("result"), dict):
                return message["result"]
            if "status" in message and "event" not in message:
                return message
        return None
