"""Adapter for the Claude Code CLI.

Everything vendor-specific about Claude Code lives in this file: its flag names,
its stream shape, and the patterns that tell quota exhaustion apart from an auth
failure. When the CLI changes, this is the only file that should need editing -
that containment is the whole reason adapters exist (README Risk 10).

Two notes on the classifier, which is the brittle part:

  * The **structured result line** is the primary signal. `--output-format
    stream-json` ends with a result object carrying an explicit subtype, and
    reading that beats pattern-matching prose.
  * Text patterns are a **fallback**, used only when the process died before
    emitting a result. They are deliberately broad and kept in one table, because
    vendor wording changes between versions and a missed pattern must degrade to
    CRASH - a wrong-but-visible classification - rather than to a wrong-and-quiet
    one like SUCCESS.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from datetime import datetime
from typing import Any, ClassVar

from ..enums import ExitClass
from .base import AdapterError, AgentAdapter, Capabilities, LaunchContext, StreamEvent

#: Flags the orchestrator needs, and the spellings to look for in `--help`.
#: Probed rather than assumed: a flag that vanished in a new version must surface
#: as a missing capability, not as a mysterious launch failure.
FLAG_PROBES: dict[str, tuple[str, ...]] = {
    "print": ("--print",),
    "output_format": ("--output-format",),
    "verbose": ("--verbose",),
    "settings": ("--settings",),
    "permission_mode": ("--permission-mode",),
    "allowed_tools": ("--allowedTools", "--allowed-tools"),
    "disallowed_tools": ("--disallowedTools", "--disallowed-tools"),
    "resume": ("--resume",),
    "continue": ("--continue",),
    "session_id": ("--session-id",),
    "model": ("--model",),
    "add_dir": ("--add-dir",),
    "max_turns": ("--max-turns",),
}

#: Fallback classification, in order. First match wins, so the most specific
#: causes come first and the catch-all lives at the bottom.
EXIT_PATTERNS: tuple[tuple[ExitClass, re.Pattern[str]], ...] = (
    (
        ExitClass.QUOTA_LIMIT,
        re.compile(
            r"usage limit|spend.?limit|rate.?limit|quota|too many requests|429|"
            r"credit balance|insufficient.{0,20}credit|upgrade to continue",
            re.IGNORECASE,
        ),
    ),
    (
        ExitClass.AUTH_ERROR,
        re.compile(
            r"invalid api key|authentication|unauthorized|401|403|"
            r"not logged in|please run /login|expired.{0,20}token|no credentials|"
            # CLI 2.1.267, signed out: "Failed to authenticate: OAuth session
            # expired and could not be refreshed". None of the above matched it,
            # so a signed-out CLI would have been classified as a CRASH.
            r"failed to authenticate|oauth session|could not be refreshed",
            re.IGNORECASE,
        ),
    ),
    (
        ExitClass.TIMEOUT,
        re.compile(r"\btimed? ?out\b|deadline exceeded|max turns", re.IGNORECASE),
    ),
    (
        ExitClass.CANCELLED,
        re.compile(r"\binterrupted\b|\bcancell?ed\b|sigint|sigterm", re.IGNORECASE),
    ),
)

#: Tool names that write, and where each keeps its path. Used to record edits;
#: *preventing* an out-of-scope edit is the permission hook's job, since a stream
#: tells you a file was written only once it already has been.
WRITE_TOOLS: dict[str, tuple[str, ...]] = {
    "Edit": ("file_path",),
    "Write": ("file_path",),
    "MultiEdit": ("file_path",),
    "NotebookEdit": ("notebook_path", "file_path"),
}

READ_TOOLS: frozenset[str] = frozenset({"Read", "Glob", "Grep", "NotebookRead"})

#: Tools the scope hook is asked about. `WRITE_TOOLS` plus `Bash`, and the
#: distinction is load-bearing: `WRITE_TOOLS` says where a *stream event* keeps
#: its path, while this says which tools must **ask before they act**.
#:
#: Bash belongs here and not there. It carries no path - CLI 2.1.236 sends
#: `{"command": ..., "description": ...}` and nothing else - so it contributes no
#: edit to the log, yet `echo x > ../outside` writes a file just as an Edit does.
#: Leaving it out of the matcher was a hole large enough to walk the whole
#: boundary through, and it was verified open against the real binary: with the
#: matcher at `Edit|MultiEdit|NotebookEdit|Write`, an agent wrote outside its
#: workspace and the hook was never called.
HOOKED_TOOLS: tuple[str, ...] = (*WRITE_TOOLS, "Bash")

#: What a person must do when Claude Code is not signed in. One sentence for the
#: chat, the system check and the task path alike.
SIGN_IN_HINT = (
    "Claude Code is not signed in on this computer. Run `claude auth login` in a "
    "terminal, then try again."
)


def is_auth_failure(text: str) -> bool:
    """Does this CLI output say the credential is missing, expired or refused?

    The same pattern the task classifier routes to AUTH_ERROR, so a chat and a
    task can never disagree about whether Claude Code is signed in.
    """
    pattern = dict(EXIT_PATTERNS)[ExitClass.AUTH_ERROR]
    return bool(pattern.search(text or ""))


#: Credentials a person set for Claude Code themselves; passed through even when
#: the session variables around them are removed.
CREDENTIAL_ENV: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CONFIG_DIR",
    # Cloud-provider backends carry their own credentials.
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "AWS_PROFILE",
    "AWS_REGION",
    "GOOGLE_APPLICATION_CREDENTIALS",
)

#: Variables that identify a *running* Claude Code session (or the desktop app
#: hosting one).
SESSION_ENV_PREFIXES: tuple[str, ...] = ("CLAUDE_CODE_", "CLAUDECODE")


def without_parent_session(env: dict[str, str] | Any) -> dict[str, str]:
    """`env` minus anything an *enclosing* Claude Code session put there.

    PEGASUS started from inside a Claude Code session - its terminal, the
    desktop app, a CLI launched by an agent - inherits that session's socket,
    session id and, from the desktop app, `CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH`,
    which tells the CLI its *host* will refresh the login. A `claude` started by
    PEGASUS with those set borrows an identity it cannot use: observed as every
    chat turn failing with "OAuth session expired and could not be refreshed".
    Tasks had this rule from the start; the chat path did not, until it did.
    """
    keep = set(CREDENTIAL_ENV)
    return {
        name: value
        for name, value in dict(env).items()
        if name in keep or not any(name.startswith(p) for p in SESSION_ENV_PREFIXES)
    }


class ClaudeCodeAdapter(AgentAdapter):
    key: ClassVar[str] = "claude_code"
    display_name: ClassVar[str] = "Claude Code"
    executables: ClassVar[tuple[str, ...]] = ("claude",)
    #: Confirmed against CLI 2.1.236: PreToolUse sends `tool_name`/`tool_input`
    #: and grants permission only through an explicit `permissionDecision`.
    scope_hook_dialect: ClassVar[str] = "claude-code"
    credential_env: ClassVar[tuple[str, ...]] = CREDENTIAL_ENV

    #: Variables that identify a *running* Claude Code session. Inherited by a
    #: nested run they would point it at the parent's socket and session id, so
    #: they are removed rather than passed on (`without_parent_session`).
    SESSION_ENV_PREFIXES: ClassVar[tuple[str, ...]] = SESSION_ENV_PREFIXES

    def environment(self, ctx: LaunchContext, base_env: dict[str, str]) -> dict[str, str]:
        env = without_parent_session(base_env)
        if ctx.capabilities.config_dir:
            env["CLAUDE_CONFIG_DIR"] = ctx.capabilities.config_dir
        return env

    # ---- discovery --------------------------------------------------------

    @classmethod
    def account_config_path(cls, config_dir: str | None) -> Path:
        """Where Claude Code keeps the signed-in account for this config dir.

        One place, because three callers used to each carry their own copy of
        "read .claude.json, look inside oauthAccount" - the API had two and the
        adapter had one, which is how the CLI path ended up with none.
        """
        base = Path(config_dir).expanduser() if config_dir else Path.home()
        return base / ".claude.json"

    @classmethod
    def read_account(cls, config_dir: str | None) -> tuple[str | None, str | None]:
        """(email, organization) for a config dir, or (None, None) if unreadable.

        Unreadable is not an error: a directory prepared for an account that has
        not signed in yet is a legitimate state, and the caller reports it as
        "no account seen" rather than failing the registration.
        """
        path = cls.account_config_path(config_dir)
        if not path.is_file():
            return None, None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, None
        oauth = data.get("oauthAccount") or {}
        if not isinstance(oauth, dict):
            return None, None
        return (
            oauth.get("emailAddress") or oauth.get("email"),
            oauth.get("organizationName") or oauth.get("orgName"),
        )

    @classmethod
    def discover(
        cls, executable: str | None = None, config_dir: str | None = None
    ) -> Capabilities:
        found = cls.find_executable(executable)
        if not found:
            # The config dir is still carried: it is the operator's choice about
            # which account this agent is, and losing it because the binary is
            # not installed yet would silently re-point the agent at the default
            # account once it is.
            email, organization = cls.read_account(config_dir)
            return Capabilities(
                executable=executable or "claude",
                discovered_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                notes=["executable not found on PATH"],
                account_email=email,
                organization=organization,
                config_dir=config_dir,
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

        # Which account is this agent? An explicitly configured directory wins;
        # otherwise fall back to the orchestrator's own environment, which is the
        # single-account case. Reading os.environ *first* was the bug: a
        # registration that named a config dir was probed against whatever
        # account the operator's shell happened to be signed in to, so two
        # agents configured for two accounts both reported the same identity.
        resolved_config_dir = config_dir or os.environ.get("CLAUDE_CONFIG_DIR")
        account_email, organization = cls.read_account(resolved_config_dir)
        if config_dir and not cls.account_config_path(config_dir).is_file():
            notes.append(
                f"no signed-in account found in {config_dir}; "
                "run `claude login` with CLAUDE_CONFIG_DIR set to that directory"
            )

        return Capabilities(
            executable=found,
            version=version,
            flags=flags,
            non_interactive=bool(flags["print"]),
            stream_json=stream_json,
            # Scope is enforced through a PreToolUse hook, which is delivered in
            # the settings blob - so that flag is what makes enforcement possible.
            permission_hook=bool(flags["settings"]),
            resume=bool(flags["resume"] or flags["continue"]),
            # Usage arrives in the stream's result object, not from a flag.
            reports_usage=stream_json,
            discovered_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            notes=notes,
            account_email=account_email,
            organization=organization,
            config_dir=resolved_config_dir,
        )

    # ---- launching --------------------------------------------------------

    def build_command(self, ctx: LaunchContext) -> list[str]:
        caps = ctx.capabilities
        flags = caps.flags
        if not flags.get("print"):
            raise AdapterError("this Claude Code build has no --print mode")

        command = [caps.executable, flags["print"]]

        if caps.stream_json and flags.get("output_format"):
            command += [flags["output_format"], "stream-json"]
            # The CLI only streams events when verbose; without it the run is a
            # black box and the event log would have nothing to fold.
            if flags.get("verbose"):
                command.append(flags["verbose"])

        if flags.get("settings"):
            command += [flags["settings"], json.dumps(self._settings(ctx))]

        if ctx.resume_token and flags.get("resume"):
            command += [flags["resume"], ctx.resume_token]

        command.append(ctx.prompt)
        return command

    def _settings(self, ctx: LaunchContext) -> dict[str, Any]:
        """Settings passed inline, including the scope hook.

        The hook is what makes an edit *ask* before it lands. Without it the
        orchestrator would only learn about an out-of-scope write afterwards, which
        is the "detect at merge" option the design rejects.
        """
        settings: dict[str, Any] = {}
        if ctx.scope_hook:
            # Quoted per token: the hook is delivered as a shell string, and a
            # path or name containing a space would otherwise split into two args.
            hook_command = " ".join(
                f'"{part}"' if " " in part else part for part in ctx.scope_hook
            )
            settings["hooks"] = {
                "PreToolUse": [
                    {
                        "matcher": "|".join(sorted(HOOKED_TOOLS)),
                        "hooks": [{"type": "command", "command": hook_command}],
                    }
                ]
            }
        return settings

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

        match message.get("type"):
            case "assistant":
                return self._from_assistant(message)
            case "user":
                return self._from_user(message)
            case "result":
                return self._from_result(message)
            case _:
                # System/init lines and anything a newer version adds. Unknown
                # shapes are ignored rather than guessed at.
                return []

    def _from_assistant(self, message: dict[str, Any]) -> list[StreamEvent]:
        events: list[StreamEvent] = []
        inner = message.get("message") or {}
        for block in inner.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                events.append(self._from_tool_use(block))
            elif block.get("type") == "text" and block.get("text"):
                events.append(StreamEvent(kind="text", text=block["text"], raw=block))

        usage = inner.get("usage") or {}
        if usage:
            events.append(
                StreamEvent(
                    kind="usage",
                    input_tokens=int(usage.get("input_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or 0),
                    raw=usage,
                )
            )
        return events

    def _from_tool_use(self, block: dict[str, Any]) -> StreamEvent:
        name = block.get("name") or ""
        args = block.get("input") or {}
        paths: list[str] = []
        command = None

        for key in WRITE_TOOLS.get(name, ()):
            value = args.get(key)
            if isinstance(value, str) and value:
                paths.append(value)
                break
        if name in READ_TOOLS:
            value = args.get("file_path") or args.get("path")
            # Reads are not recorded as edits; the path is carried for context.
            if isinstance(value, str) and value:
                paths = []
        if name == "Bash":
            command = args.get("command") if isinstance(args.get("command"), str) else None

        return StreamEvent(
            kind="tool_use", tool=name, paths=paths, command=command, raw=block
        )

    def _from_user(self, message: dict[str, Any]) -> list[StreamEvent]:
        events: list[StreamEvent] = []
        inner = message.get("message") or {}
        for block in inner.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                content = block.get("content")
                text = content if isinstance(content, str) else json.dumps(content)[:1000]
                events.append(
                    StreamEvent(
                        kind="tool_result",
                        text=text,
                        is_error=bool(block.get("is_error")),
                        raw=block,
                    )
                )
        return events

    def _from_result(self, message: dict[str, Any]) -> list[StreamEvent]:
        usage = message.get("usage") or {}
        is_error = bool(message.get("is_error"))
        # `result` is the final assistant message on success (confirmed against
        # 2.1.236). On an error it holds the error text, which is not an answer.
        answer = message.get("result")
        return [
            StreamEvent(
                kind="result",
                text=str(message.get("subtype") or ""),
                is_error=is_error,
                output=answer if isinstance(answer, str) and not is_error else None,
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cost=float(message.get("total_cost_usd") or 0.0),
                raw=message,
            )
        ]

    # ---- the brittle surface ---------------------------------------------

    def classify_exit(
        self, returncode: int, stderr: str, stdout_tail: str
    ) -> tuple[ExitClass, str]:
        """How did this run end?

        Structured first: if the stream produced a result object, believe it. Prose
        matching is the fallback for a process that died before saying anything.
        """
        structured = self._last_result(stdout_tail)
        if structured is not None:
            subtype = str(structured.get("subtype") or "")
            if not structured.get("is_error") and subtype in ("success", ""):
                return ExitClass.SUCCESS, f"result: {subtype or 'success'}"
            if "max_turns" in subtype or "timeout" in subtype:
                return ExitClass.TIMEOUT, f"result: {subtype}"
            res_text = str(structured.get("result") or "")
            if structured.get("api_error_status") == 429 or structured.get("terminal_reason") == "api_error":
                classified = self._match_patterns(f"{res_text} {stdout_tail}")
                if classified is not None:
                    return classified[0], res_text or f"result: {classified[1]}"
                return ExitClass.QUOTA_LIMIT, res_text or "rate limit exceeded"
            classified = self._match_patterns(f"{subtype} {res_text} {stdout_tail}")
            if classified is not None:
                return classified[0], f"result: {classified[1]}"
            return ExitClass.CRASH, f"result: {res_text or subtype or 'error'}"

        if returncode == 0:
            return ExitClass.SUCCESS, "exit 0"

        # Negative codes on POSIX mean a signal; we send SIGTERM ourselves when a
        # budget trips, so an unexplained one is a deliberate stop somewhere.
        if returncode < 0:
            return ExitClass.CANCELLED, f"terminated by signal {-returncode}"

        classified = self._match_patterns(f"{stderr}\n{stdout_tail}")
        if classified is not None:
            exit_class, evidence = classified
            return exit_class, f"exit {returncode}: {evidence}"

        # Unrecognized is CRASH on purpose: wrong-but-visible beats
        # wrong-and-quiet, and a missed pattern should show up as a crash to
        # investigate rather than a false success.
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
        for line in reversed(stdout_tail.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("type") == "result":
                return message
        return None
