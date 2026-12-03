"""Claude Code as a conversation provider.

The same binary [pegasus/adapters/claude_code.py](../adapters/claude_code.py)
drives for autonomous tasks, exposed here as a `ModelClient` so a chat thread can
use it exactly as it uses an HTTP provider. The conversation engine is unchanged
by its existence, which is the test of whether the provider contract was drawn in
the right place.

**Why a provider and not a second engine.** Claude Code is an execution backend.
PEGASUS still owns the thread, the messages, the context, the model choice and the
cost record; Claude Code owns one turn's execution. Anything else - a browser
talking to the CLI, or a parallel chat path around `ConversationEngine` - would
put conversation state in two places, and the whole pivot exists to stop that.

**No API key is required.** The CLI authenticates itself; a real run on this
machine reported `apiKeySource: "none"` and answered anyway. `available()`
therefore asks whether the binary exists, not whether a credential is exported -
which is why this provider works where the Anthropic API provider does not.

## The wire shape, as observed

Captured from CLI 2.1.236, not assumed. With
`--print --output-format stream-json --verbose --include-partial-messages` each
line is one JSON object:

    {"type":"system","subtype":"init",...}      session_id, model, tools, cwd
    {"type":"system","subtype":"status",...}    "requesting" and friends
    {"type":"rate_limit_event",...}             quota state
    {"type":"stream_event","event":{...}}       raw Anthropic SSE, incl. deltas
    {"type":"assistant","message":{...}}        the assembled message
    {"type":"user","message":{...}}             tool results
    {"type":"result",...}                       cost, usage, permission_denials

`stream_event` is what makes this genuinely live: it carries
`content_block_delta` with `text_delta` (and `thinking_delta` when the model
actually reasons), so text reaches the browser character by character rather than
in one block at the end.

## The boundary this file does NOT cross

**Claude Code runs its own tools.** They do not pass through PEGASUS's
`ToolGateway`. Scope is still enforced, but by a different mechanism: the
`PreToolUse` hook installed below calls back into `pegasus scope hook`, which
decides against the *same* `ScopePolicy` the gateway uses. Read
`docs/CLAUDE-CODE-BOUNDARY.md` before changing any of this - the distinction
between "PEGASUS decided this" and "PEGASUS's gateway executed this" is precise and
must not be blurred in either direction.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from .. import claudeusage, proc
from ..adapters.claude_code import SIGN_IN_HINT, is_auth_failure
from ..enums import BlockKind
from ..models import ContentBlock, Message
from .base import (
    ChunkKind,
    CliModelClient,
    ModelSpec,
    ProviderUnavailable,
    StreamChunk,
    TurnRequest,
    WriteBoundary,
)

#: Keys under which a tool call keeps the thing it is acting on, most specific
#: first. Used only to render a one-line subject for the UI; nothing is decided
#: from it. A tool whose subject is not here shows its name alone, which is
#: honest, rather than a guessed argument.
SUBJECT_KEYS: tuple[str, ...] = (
    "file_path",
    "notebook_path",
    "path",
    "command",
    "pattern",
    "query",
    "url",
    "prompt",
)

#: Runtime statuses worth showing a person. Everything else is dropped rather
#: than surfaced as noise - and none of it is ever called "thinking".
STATUS_LABELS: dict[str, str] = {
    "requesting": "Working",
    "compacting": "Compacting context",
    "tool_use": "Running tools",
}

#: How long to wait for the CLI to produce its first line before deciding it is
#: not going to. Generous: a cold start reads settings, loads plugins and may
#: refresh a token.
FIRST_LINE_TIMEOUT = 120.0


class ClaudeCodeProvider(CliModelClient):
    """Claude Code, the first CLI provider.

    Authentication, binary detection and availability all come from
    `CliModelClient` now; this file keeps only what is specific to *this*
    CLI - its argv, its stream shape and its pricing behaviour.
    """

    name = "claude_code"
    executable = "claude"
    install_hint = "install Claude Code"
    #: `to_wire` installs the PreToolUse hook, so every write asks ScopePolicy first.
    write_boundary = WriteBoundary.HOOK

    def catalog(self) -> list[ModelSpec]:
        """What Claude Code can be asked for.

        Aliases rather than dated ids: `--model opus` asks the CLI for the
        current Opus, which is what a person selecting "Opus" means and what
        keeps working across releases. Prices are left unset - the CLI reports
        what a turn actually cost, including cache-creation tokens no registry
        rate can price, and that figure is recorded instead.
        """
        # `effort_levels` is what the installed CLI actually accepts, taken from
        # its own `--help`, not assumed. It is a *separate* capability from
        # `reasoning_style` because they answer different questions: effort
        # says how deep, the style says whether the Thinking switch means
        # anything. Claude Code decides for itself *whether* to reason, so the
        # switch cannot turn reasoning on - but it does decide whether the
        # reasoning is shown (`--thinking-display summarized`), which is exactly
        # what the switch's tooltip promises for an adaptive model. Before that
        # flag was passed, declaring a style here would have been a control
        # wired to nothing; now leaving it out hides a control that works.
        shared = {
            "tools": True,
            "streaming": True,
            "runtime": "claude_code",
            "reasoning_style": "adaptive",
            "effort_levels": ["low", "medium", "high", "xhigh", "max"],
        }
        # `alias` names the family (and is what the UI labels); `model`, when
        # present, is the exact id passed to `--model`. The CLI's shortcuts lag
        # the newest models (2.1.267 resolved `sonnet` to Sonnet 5 while 5.5
        # existed), so a family is pinned once a newer id is verified to answer
        # through the installed CLI. Opus stays on its shortcut: Opus 5.5 needs
        # Claude Code 2.1.280 or later, and 2.1.267 refuses it with a 400.
        return [
            ModelSpec(
                key="claude-code/opus",
                display_name="Claude Code · Opus",
                context_window=1_000_000,
                capabilities={**shared, "alias": "opus"},
                sort_order=1,
            ),
            ModelSpec(
                key="claude-code/sonnet",
                display_name="Claude Code · Sonnet",
                context_window=1_000_000,
                capabilities={**shared, "alias": "sonnet", "model": "claude-sonnet-5-5"},
                sort_order=2,
            ),
            ModelSpec(
                key="claude-code/haiku",
                display_name="Claude Code · Haiku",
                context_window=200_000,
                capabilities={**shared, "alias": "haiku", "model": "claude-haiku-5-5"},
                sort_order=3,
            ),
        ]

    # ---- building the invocation ------------------------------------------

    def to_wire(self, request: TurnRequest) -> dict[str, Any]:
        """The argv and prompt for one turn.

        Returns a dict rather than a list so the caller can see the parts that
        matter - what was resumed, what the prompt was built from - without
        re-parsing argv. `stream()` is the only consumer.
        """
        options = request.options or {}
        alias = str(request.model.capabilities.get("alias") or "")
        session = options.get("session_id")
        # Resume only when the caller says this native session belongs to this
        # thread. A session id is implementation metadata, never the source of
        # truth; what it has not seen is sent from PEGASUS's history instead.
        resuming = bool(session) and options.get("same_runtime", False)

        history = self.replayable(request.history, request.model.key)
        prompt = CliModelClient.render_prompt(
            history,
            resume=resuming,
            system=request.system,
            since_seq=options.get("since_seq"),
            refresh=options.get("context_refresh"),
        )

        argv: list[str] = [
            "claude",
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            # Without this the CLI emits whole assembled messages and nothing
            # in between, which is the difference between a live transcript and
            # a long pause followed by a wall of text.
            "--include-partial-messages",
        ]
        argv += self._flags(request)
        if resuming:
            argv += ["--resume", str(session)]
        argv.append(prompt)

        return {"argv": argv, "prompt": prompt, "resumed": resuming, "model": alias}

    def _flags(self, request: TurnRequest) -> list[str]:
        """Everything fixed per process: shared by the one-shot argv and the
        long-lived one, so the two can never drift apart on the hook."""
        options = request.options or {}
        caps = request.model.capabilities
        model = str(caps.get("model") or caps.get("alias") or "")
        argv: list[str] = []
        if model:
            argv += ["--model", model]
        # The composer's effort control, reaching the CLI. It was read off the
        # request and then dropped here: the flag exists (`--effort <level>`,
        # low|medium|high|xhigh|max), the UI had a picker for it, and nothing
        # connected the two - so every Claude Code turn ran at the CLI's default
        # whatever the person chose. Refused values never get this far; the
        # socket checks them against the model's own declared list.
        if request.effort:
            argv += ["--effort", request.effort]
        # The Thinking switch, reaching the CLI. Without this the model still
        # reasons - the stream carries a `thinking` block and its deltas - but
        # every delta is an empty string, because in `--print` mode the CLI only
        # asks the API for summaries when a display is set explicitly, and the
        # current models default to omitting them. The switch was therefore
        # wired to nothing: observed against CLI 2.1.236, four empty deltas
        # without the flag and the actual reasoning with it. `summarized` is the
        # word because that is what arrives - a summary of the reasoning, not
        # the raw chain of thought - and the UI says so.
        if request.show_thinking:
            argv += ["--thinking-display", "summarized"]
        settings = options.get("settings")
        if settings:
            argv += ["--settings", json.dumps(settings)]
            # Only meaningful *with* the hook, and load-bearing.
            #
            # Under the CLI's default rules a write in --print mode is refused by
            # Claude Code itself, before PEGASUS's PreToolUse hook is consulted.
            # That looks identical to enforcement from the outside - the file is
            # not written - but it is a vendor default PEGASUS never set and does
            # not control, and it would also stop the model running the project's
            # tests. Believing it was ours is precisely the mistake this codebase
            # has already made once, at the shell boundary.
            #
            # `bypassPermissions` removes the vendor's rules so the hook becomes
            # the boundary. A hook denial is still honoured under it, which is
            # what makes the refusal PEGASUS's own decision rather than a
            # coincidence of configuration.
            #
            # Plan mode (plan phase 6) is the CLI's own `plan` mode, so the model
            # gets Claude Code's planning behaviour. The hook still decides every
            # hooked call in it - PEGASUS refuses the edits, with its own reason -
            # because a hook's allow would otherwise carry straight through.
            plan = options.get("permission_mode") == "plan"
            argv += ["--permission-mode", "plan" if plan else "bypassPermissions"]
        return argv

    # ---- the long-lived session --------------------------------------------
    #
    # Validated against CLI 2.1.267: one process answers turn after turn from
    # stdin, keeps its session and prompt cache (turn 2: 1.1s against 4.8s for
    # a fresh process), resumes under a different --model/--effort, and stops a
    # turn on an `interrupt` control request while staying alive.

    persistent = True
    #: Startup is paid at spawn: a process started early answered its first
    #: turn in 1.4s instead of 4.8s.
    prewarm = True
    #: `usage` is per turn; `total_cost_usd` is the process's running total.
    cumulative_usage = frozenset({"cost"})

    def session_argv(self, request: TurnRequest, resume_id: str | None) -> list[str]:
        argv = [
            "claude",
            "--print",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            *self._flags(request),
        ]
        if resume_id:
            argv += ["--resume", resume_id]
        return argv

    def encode_turn(self, text: str) -> bytes:
        line = {"type": "user", "message": {"role": "user", "content": text}}
        return (json.dumps(line) + "\n").encode("utf-8")

    def interrupt_message(self) -> bytes | None:
        request = {
            "type": "control_request",
            "request_id": f"interrupt-{time.monotonic_ns()}",
            "request": {"subtype": "interrupt"},
        }
        return (json.dumps(request) + "\n").encode("utf-8")

    def new_parser(self) -> _StreamParser:
        return _StreamParser()

    def classify_failure(self, returncode: int, stderr: str, tail: str) -> str:
        return _classify(returncode, stderr, tail)

    # ---- the turn ----------------------------------------------------------

    async def stream(self, request: TurnRequest) -> AsyncIterator[StreamChunk]:
        reason = self.unavailable_reason()
        if reason:
            raise ProviderUnavailable(reason)

        options = request.options or {}
        manager = options.get("runtime_manager")
        if manager is not None:
            async for chunk in manager.turn(self, request):
                yield chunk
            return

        cwd = options.get("cwd")
        wire = self.to_wire(request)

        try:
            process = await proc.popen_async(
                wire["argv"],
                cwd=str(cwd) if cwd else None,
                # Never the server's own stdin. `claude --print` reads piped
                # stdin as extra prompt and waits for EOF, so a dashboard started
                # with a pipe for stdin (a launcher, a service) hung every turn
                # until the 120s first-line timeout. On Windows a blocking read
                # on that shared handle also stalled the dashboard's own `git`
                # calls, which run on the event loop - freezing the whole server.
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=options.get("env"),
            )
        except OSError as exc:
            yield StreamChunk(kind=ChunkKind.ERROR, message=f"could not start claude: {exc}")
            return

        # Handed back so the caller can stop this turn. Cancellation has to reach
        # the *tree*: the CLI starts its own children, and terminating only the
        # process we have a handle on leaves them running with the pipe open.
        cancel = options.get("cancel_token")
        if cancel is not None:
            cancel.attach(process)

        parser = _StreamParser()
        parser.account_key = options.get("account_key")
        try:
            async for line in _lines(process, FIRST_LINE_TIMEOUT):
                for chunk in parser.feed(line):
                    yield chunk
        except asyncio.TimeoutError:
            yield StreamChunk(
                kind=ChunkKind.ERROR,
                message=f"claude produced no output within {FIRST_LINE_TIMEOUT:.0f}s",
            )
            await proc.terminate_tree_async(process, grace=proc.TIMEOUT_GRACE)
            return
        except asyncio.CancelledError:
            # The turn was cancelled from outside. Stop the tree before letting
            # the cancellation propagate, or the CLI outlives the request that
            # started it.
            await proc.terminate_tree_async(process)
            raise
        finally:
            if cancel is not None:
                cancel.detach()

        await process.wait()

        if process.returncode != 0 and not parser.saw_result:
            # A process we killed on purpose is not a failure, and reporting it
            # as "claude exited 1" would make the Stop button look like a crash.
            if cancel is not None and cancel.cancelled:
                yield StreamChunk(
                    kind=ChunkKind.ERROR, message="Stopped at your request."
                )
                for chunk in parser.finish():
                    yield chunk
                return
            stderr = ""
            if process.stderr is not None:
                stderr = (await process.stderr.read()).decode("utf-8", "replace")
            yield StreamChunk(
                kind=ChunkKind.ERROR,
                message=_classify(process.returncode, stderr, parser.tail),
            )
            return

        for chunk in parser.finish():
            yield chunk


# ---------------------------------------------------------------------------
# Parsing
#
# Kept as a class with no I/O so it can be tested against recorded transcripts,
# which is the only way to be sure a version bump has not changed the shape
# underneath us. `stream()` does the process work and nothing else.
# ---------------------------------------------------------------------------


class _StreamParser:
    """Turns Claude Code's JSON lines into normalized chunks.

    Holds the assembled blocks so `finish()` can hand back what the turn
    produced, in PEGASUS's format, regardless of how the CLI chose to report it.
    """

    def __init__(self) -> None:
        self.blocks: list[ContentBlock] = []
        self.session_id: str | None = None
        #: Whose rate-limit window a `rate_limit_info` describes (pegasus/accounts.py).
        self.account_key: str | None = None
        self.saw_result = False
        self.usage: dict[str, int] = {}
        self.cost: float | None = None
        self.stop_reason: str | None = None
        self.error: str | None = None
        #: Last few raw lines, for classifying a death with no result line.
        self.tail: str = ""
        self._tool_names: dict[str, str] = {}

    @property
    def native_session_id(self) -> str | None:
        return self.session_id

    def feed(self, line: str) -> list[StreamChunk]:
        line = line.strip()
        if not line or not line.startswith("{"):
            return []
        self.tail = (self.tail + "\n" + line)[-4000:]
        try:
            message = json.loads(line)
        except ValueError:
            # Malformed output must not end the turn. A version that emits a
            # line we cannot read is a reason to ignore that line, not to throw
            # away the ones around it.
            return []
        if not isinstance(message, dict):
            return []

        session = message.get("session_id")
        if isinstance(session, str):
            self.session_id = session

        match message.get("type"):
            case "system":
                return self._system(message)
            case "stream_event":
                return self._stream_event(message.get("event") or {})
            case "assistant":
                return self._assistant(message)
            case "user":
                return self._user(message)
            case "result":
                return self._result(message)
            case "rate_limit_event":
                return self._rate_limit(message)
            case _:
                # Unknown shapes are ignored rather than guessed at - the same
                # rule the task adapter follows.
                return []

    def _system(self, message: dict[str, Any]) -> list[StreamChunk]:
        if message.get("subtype") == "init":
            # The real model behind the alias, so the picker can say "Sonnet 5".
            from .. import modelversions

            modelversions.record(message.get("model"))
            return [
                StreamChunk(
                    kind=ChunkKind.STATUS,
                    message="Starting",
                    meta={"session_id": self.session_id or "", "cwd": message.get("cwd") or ""},
                )
            ]
        if message.get("subtype") == "status":
            raw = str(message.get("status") or "")
            label = STATUS_LABELS.get(raw)
            # Only statuses we have a human label for are shown. An unmapped one
            # is dropped rather than surfaced raw - "requesting" is progress, but
            # an internal state name in a chat transcript is noise.
            return [StreamChunk(kind=ChunkKind.STATUS, message=label)] if label else []
        return []

    def _rate_limit(self, message: dict[str, Any]) -> list[StreamChunk]:
        info = message.get("rate_limit_info") or {}
        # The only place the window boundary is ever stated. It arrives on an
        # ordinary turn and is gone once the process exits, so it is recorded
        # here rather than recomputed - nothing else can tell the dashboard when
        # a session window actually rolls over. Recording cannot fail a turn.
        if info:
            claudeusage.record_rate_limit(info, self.account_key)
        if info.get("status") and info["status"] != "allowed":
            return [
                StreamChunk(
                    kind=ChunkKind.STATUS,
                    message=f"Rate limit: {info['status']}",
                )
            ]
        return []

    def _stream_event(self, event: dict[str, Any]) -> list[StreamChunk]:
        """The live half: raw Anthropic SSE, forwarded as deltas."""
        if event.get("type") != "content_block_delta":
            return []
        delta = event.get("delta") or {}
        match delta.get("type"):
            case "text_delta":
                text = delta.get("text") or ""
                return [StreamChunk(kind=ChunkKind.TEXT_DELTA, text=text)] if text else []
            case "thinking_delta":
                # Real model reasoning, reported as such by the runtime. This is
                # the only path that may produce THINKING_DELTA.
                text = delta.get("thinking") or ""
                return [StreamChunk(kind=ChunkKind.THINKING_DELTA, text=text)] if text else []
            case _:
                return []

    def _assistant(self, message: dict[str, Any]) -> list[StreamChunk]:
        """The assembled message. Authoritative for what gets stored.

        The deltas above painted it as it arrived; reassembling blocks from them
        by hand is how a tool call's arguments end up subtly truncated.
        """
        chunks: list[StreamChunk] = []
        inner = message.get("message") or {}
        for raw in inner.get("content") or []:
            if not isinstance(raw, dict):
                continue
            kind = raw.get("type")
            if kind == "text" and raw.get("text"):
                block = ContentBlock(kind=BlockKind.TEXT, text=raw["text"])
                self.blocks.append(block)
            elif kind == "thinking":
                block = ContentBlock(
                    kind=BlockKind.THINKING,
                    text=raw.get("thinking") or "",
                    meta={"signature": raw.get("signature") or ""},
                )
                self.blocks.append(block)
            elif kind == "tool_use":
                name = raw.get("name") or ""
                tool_id = raw.get("id") or ""
                self._tool_names[tool_id] = name
                block = ContentBlock(
                    kind=BlockKind.TOOL_USE,
                    tool_id=tool_id,
                    tool_name=name,
                    tool_input=dict(raw.get("input") or {}),
                )
                self.blocks.append(block)
                chunks.append(StreamChunk(kind=ChunkKind.TOOL_START, block=block))
        return chunks

    def _user(self, message: dict[str, Any]) -> list[StreamChunk]:
        """Tool results, which Claude Code produces itself."""
        chunks: list[StreamChunk] = []
        inner = message.get("message") or {}
        for raw in inner.get("content") or []:
            if not isinstance(raw, dict) or raw.get("type") != "tool_result":
                continue
            content = raw.get("content")
            text = content if isinstance(content, str) else json.dumps(content)[:4000]
            tool_id = raw.get("tool_use_id") or ""
            block = ContentBlock(
                kind=BlockKind.TOOL_RESULT,
                tool_id=tool_id,
                tool_name=self._tool_names.get(tool_id, ""),
                content=text,
                is_error=bool(raw.get("is_error")),
            )
            self.blocks.append(block)
            chunks.append(StreamChunk(kind=ChunkKind.TOOL_RESULT, block=block))
        return chunks

    def _result(self, message: dict[str, Any]) -> list[StreamChunk]:
        self.saw_result = True
        usage = message.get("usage") or {}
        self.usage = {
            "input": int(usage.get("input_tokens") or 0),
            "output": int(usage.get("output_tokens") or 0),
            "cache_read": int(usage.get("cache_read_input_tokens") or 0),
        }
        cost = message.get("total_cost_usd")
        if isinstance(cost, (int, float)):
            self.cost = float(cost)
        self.stop_reason = message.get("stop_reason") or message.get("subtype")

        if message.get("is_error") or message.get("subtype") not in (None, "success"):
            detail = str(message.get("result") or message.get("api_error_status") or "")
            subtype = message.get("subtype")
            if is_auth_failure(detail):
                # The one failure a person can fix in ten seconds, if told how.
                # The CLI's own words stay in brackets as evidence.
                self.error = f"{SIGN_IN_HINT} (Claude Code said: {detail.strip()[:200]})"
            elif subtype and subtype != "success":
                self.error = f"{subtype}: {detail}".strip(": ")
            else:
                # `is_error` with subtype "success" is how the CLI reports a turn
                # that ran and failed; "success: ..." read as a contradiction.
                self.error = detail.strip() or "Claude Code reported an error"

        chunks: list[StreamChunk] = []
        # A denial the hook issued is the conversation's business: the person
        # should see that PEGASUS refused something, not wonder why the model
        # changed its mind.
        for denial in message.get("permission_denials") or []:
            if isinstance(denial, dict):
                chunks.append(
                    StreamChunk(
                        kind=ChunkKind.STATUS,
                        message=f"Denied by scope: {denial.get('tool_name') or 'tool'}",
                    )
                )
        return chunks

    def finish(self) -> list[StreamChunk]:
        chunks: list[StreamChunk] = [
            StreamChunk(kind=ChunkKind.BLOCK, block=block) for block in self.blocks
        ]
        if self.error:
            chunks.append(StreamChunk(kind=ChunkKind.ERROR, message=self.error))
        chunks.append(
            StreamChunk(
                kind=ChunkKind.USAGE,
                input_tokens=self.usage.get("input", 0),
                output_tokens=self.usage.get("output", 0),
                cache_read_tokens=self.usage.get("cache_read", 0),
                # The CLI's own figure, which includes cache-creation tokens the
                # registry has no rate for. Trusting a computed price here would
                # under-report a turn by most of its cost.
                cost=self.cost,
                message=self.stop_reason or "",
                meta={"session_id": self.session_id or ""},
            )
        )
        return chunks


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _lines(
    process: asyncio.subprocess.Process, first_timeout: float
) -> AsyncIterator[str]:
    """Yield stdout lines as they arrive.

    The first line gets a deadline and the rest do not: a CLI that never starts
    is a failure worth reporting quickly, while one that is working may legitimately
    think for minutes between lines, and cutting that off would be the bug.
    """
    if process.stdout is None:
        return
    first = True
    while True:
        if first:
            raw = await asyncio.wait_for(process.stdout.readline(), timeout=first_timeout)
            first = False
        else:
            raw = await process.stdout.readline()
        if not raw:
            return
        yield raw.decode("utf-8", "replace")


def _render_prompt(history: list[Message], resume: bool, system: str | None) -> str:
    """What to send the CLI as this turn's prompt.

    The rule now lives on `CliModelClient`, because it is the same for every CLI
    provider rather than a Claude Code detail. Kept as a module function so the
    tests that pin the rendering keep addressing it where it was first written.
    """
    return CliModelClient.render_prompt(history, resume=resume, system=system)


def _classify(returncode: int, stderr: str, tail: str) -> str:
    """Why a run died without a result line.

    Deliberately small: the adapter already owns the full classifier for task
    runs, and a chat turn needs a sentence a person can act on rather than an
    `ExitClass`. An unrecognized failure says so instead of guessing.
    """
    blob = f"{stderr}\n{tail}".lower()
    if is_auth_failure(blob):
        return SIGN_IN_HINT
    if "usage limit" in blob or "rate limit" in blob or "quota" in blob:
        return "Claude Code reported a usage limit. Try again later or switch model."
    first = stderr.strip().splitlines()
    if first:
        return f"claude exited {returncode}: {first[-1][:300]}"
    return f"claude exited {returncode} without producing a result"
