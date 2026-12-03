"""Gemini through the Antigravity CLI (`agy`), as a conversation provider.

The second CLI provider, and therefore the first real test of whether
`CliModelClient` was drawn in the right place. It shares authentication,
binary detection and prompt rendering with Claude Code and overlaps it nowhere
else - `agy`'s wire format differs from Claude Code's in almost every detail.

**No API key.** `agy` holds its own Google session; `GEMINI_API_KEY` is the
*API* provider's business and is deliberately not consulted here. This is the
whole point of the split: the same Gemini models are reachable two ways, and a
missing API key must not disable the way that never needed one.

## The wire shape, as captured

Taken from `agy` 1.2.7 on this machine, not from documentation and not from the
fake. `--print <prompt> --output-format stream-json` gives one JSON object per
line:

    {"event":"init","conversation_id":...,"init":{cwd,tools,model,permission_mode}}
    {"event":"step_update","step_update":{step_index,state,step_type,...}}
    {"event":"result","result":{status,response,usage,denied_actions}}

Four divergences from Claude Code matter, and each one is a thing the adapter
layer had to learn separately:

  * **The envelope key is `event`, not `type`**, and the payload hangs off a
    key named after the event rather than being inline.
  * **A step is reported repeatedly with a `state`.** ACTIVE while it runs,
    DONE when it finishes - and **ERROR**, which the fake never produced and
    which is how a refused tool reports itself. `usage` arrives only on the
    final report, so counting it on every state would multiply it.
  * **`text_delta` is a true increment on every state, including DONE.** A
    "pong" turn arrived as `"pong"` on ACTIVE then `"\\n"` on DONE; the two
    concatenated are exactly `result.response`. Treating the DONE one as a
    repeat would drop the last fragment of every answer.
  * **It never reports cost.** Only tokens, plus a `thinking_tokens` count. So
    no turn here is priced from the runtime, and `cost` stays None rather than
    being reported as a confident $0.

## What this provider does NOT control

`agy` has no per-tool permission callback - permissions are static rules in its
own global settings file, which is why `adapters/antigravity.py` states
`permission_hook=False` outright rather than probing for one. There is
therefore **no PEGASUS hook on this path**: the `settings` blob the engine
builds for Claude Code is Claude-Code-shaped and is ignored here.

**So PEGASUS bounds no file write on this path.** What refuses one is agy's
own headless rule, and it is keyed on *where* a file is, not on PEGASUS's
grants. Measured against `agy` 1.2.9: the system temp directory is a built-in
read+write grant from any cwd, and everything else is soft-denied - writes
always, granted path or not, and reads unless named with `--add-dir` (see
`_read_root_args`). The 1.2.8 measurement that writes "succeeded inside a
grant, outside it, outside the repository" was taken in repositories under
%TEMP%, i.e. inside that built-in grant. `--mode plan` changes none of this.
The provider therefore declares `WriteBoundary.ADVISORY`, and the grants reach
the model only as instructions, restated on every turn. Never describe this
path as enforced.

`agy`'s own headless rule covers the shell only: `run_command` cannot prompt in
`--print` mode, so it is auto-denied, with `result.status` still `"SUCCESS"`
and the refusal visible only as `tool_info.error` plus a `denied_actions`
entry. That refusal is the vendor's, not PEGASUS's. It is never bypassed with
`--dangerously-skip-permissions`, and it is surfaced, so a person sees that
something was refused rather than a model quietly accomplishing nothing.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from .. import config, proc
from ..enums import BlockKind
from ..models import ContentBlock
from .base import (
    ChunkKind,
    CliModelClient,
    ModelSpec,
    ProviderUnavailable,
    StreamChunk,
    TurnRequest,
    WriteBoundary,
)

#: Keys a tool call keeps its subject under, most specific first. Used only to
#: render a one-line subject for the UI; nothing is decided from it. `agy` names
#: some of these differently from Claude Code (`CommandLine`), which is why this
#: is its own list rather than a shared one.
SUBJECT_KEYS: tuple[str, ...] = (
    "AbsolutePath",
    "TargetFile",
    "file_path",
    "path",
    "CommandLine",
    "command",
    "Query",
    "query",
    "SearchTerm",
    "Url",
    "url",
)

#: How long to wait for the first line before deciding the CLI is not coming.
#: Matches the Claude Code provider: a cold start may load plugins and refresh
#: a token.
FIRST_LINE_TIMEOUT = 120.0

#: Effort levels, weakest first. `agy` encodes the level in the model id
#: (`gemini-3.8-flash-high`) rather than taking it as a separate argument, so
#: this is also the suffix table used to split an id into family + effort.
EFFORT_ORDER: tuple[str, ...] = ("low", "medium", "high")

#: `agy models` costs about five seconds and a network round trip, and it is
#: called while the dashboard is starting. The answer changes only when the CLI
#: is updated, so it is cached for a day rather than paid for on every boot.
MODELS_CACHE_NAME = "gemini-cli-models.json"
MODELS_CACHE_SECONDS = 24 * 60 * 60
MODELS_QUERY_TIMEOUT = 30

#: Used only when `agy models` cannot be reached *and* no cached answer exists,
#: so the picker is never simply empty on a machine where the CLI is installed.
#: Deliberately the families rather than every id: it is a floor, not a copy of
#: the catalogue, and a stale copy that looked authoritative would be worse than
#: an obviously minimal one.
FALLBACK_FAMILIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("gemini-3.1-pro", "Gemini 3.1 Pro", ("low", "high")),
    ("gemini-3.8-flash", "Gemini 3.8 Flash", ("low", "medium", "high")),
)

#: `result.status` values that mean the turn did not succeed. SUCCESS is absent
#: because it is the pass case, and an unknown status is treated as a failure
#: rather than assumed fine - wrong-but-visible, the rule the adapters follow.
OK_STATUS = "SUCCESS"


class GeminiCliProvider(CliModelClient):
    """Gemini models, executed by the locally installed and signed-in `agy`."""

    name = "gemini_cli"
    executable = "agy"
    install_hint = "install the Antigravity CLI and run `agy` once to sign in"
    #: `agy` has no per-call callback, and `--mode plan` blocks nothing (see above).
    write_boundary = WriteBoundary.ADVISORY
    #: Measured against agy 1.2.9: headless mode refuses every `run_command`
    #: (`--sandbox` too), and the model is never offered `list_dir`,
    #: `find_by_name` or `grep_search` in any `--mode`. `view_file` works, but
    #: only with an exact path - so PEGASUS supplies the paths.
    shell_available = False

    def catalog(self) -> list[ModelSpec]:
        """The Gemini families the installed `agy` actually offers.

        **One entry per model, not per model-and-effort.** `agy` names its
        models `gemini-3.8-flash-high`, so the effort is a suffix on the id -
        but it is a *separate choice* in the CLI's own interface, with its own
        `/effort` command. Shipping every combination as its own model made the
        picker list the same four models three times over and left no way to
        change effort without appearing to change model. The families are the
        models; `effort_levels` carries the rest, and `to_wire` puts the two
        back together into the id `agy` wants.

        The levels are per-family because they genuinely differ: 3.1 Pro offers
        low and high with no medium, and offering a medium that the CLI would
        reject is a control wired to a 400.

        Read from `agy models` rather than hardcoded, so a CLI update that adds
        a model is picked up without a release here.

        **Everything the binary serves is offered, not only Gemini.** `agy`
        also fronts Claude and GPT-OSS models, and withholding them made them
        unreachable through the one provider on this machine that needs no API
        key - a capability nobody is told about is a capability nobody has.
        Provenance survives it: `message.model_key` records which model
        answered and `message.provider` records the route it came by, so a
        Claude turn through this CLI is recorded as exactly that.

        Each is named as the CLI names it, so the list reads like `agy`'s own
        picker rather than a re-labelled version of it.

        Prices are left unset - these turns are billed against a Google AI
        subscription, not per token, so any rate here would be fiction.
        """
        shared = {
            "tools": True,
            "streaming": True,
            # Declares that this provider executes its own tools. The engine
            # reads it to stop after one call: a runtime's TOOL_USE blocks are a
            # record of what it already did, and looping on them re-runs every
            # call and re-asks the model - the failure that once cost $0.31 to
            # produce the same answer twelve times.
            "runtime": "gemini_cli",
        }
        out: list[ModelSpec] = []
        for order, (alias, display, efforts) in enumerate(_families(), start=1):
            capabilities: dict[str, Any] = {**shared, "alias": alias}
            # Declared only where there is a choice. An effort control with one
            # option is a control that cannot do anything.
            if efforts:
                capabilities["effort_levels"] = list(efforts)
            out.append(
                ModelSpec(
                    key=f"gemini-cli/{alias}",
                    # The CLI's own name for the model. The picker groups by
                    # provider, so the group heading already says how this was
                    # reached - repeating it per row read "Gemini CLI · Claude
                    # Sonnet 4.6", which describes nothing that exists.
                    display_name=display,
                    context_window=1_000_000,
                    capabilities=capabilities,
                    sort_order=order,
                )
            )
        return out

    # ---- building the invocation ------------------------------------------

    def to_wire(self, request: TurnRequest) -> dict[str, Any]:
        """The argv and prompt for one turn.

        Returns a dict rather than a list so a caller can see what was resumed
        and what the prompt was built from without re-parsing argv.
        """
        options = request.options or {}
        # The family, plus the effort chosen separately, recombined into the id
        # `agy` actually accepts. The two are separate controls in the UI for
        # the same reason they are separate in the CLI - and they have to be
        # rejoined here because the wire format has only one field for them.
        alias = _model_id(request.model, request.effort)
        session = options.get("conversation_id") or options.get("session_id")
        # Resume only within the same runtime, for the reason the Claude Code
        # provider resumes only within its own: a conversation id from a
        # previous turn describes a session that never saw the turns another
        # model answered in between.
        resuming = bool(session) and options.get("same_runtime", False)

        history = self.replayable(request.history, request.model.key)
        prompt = self.render_prompt(
            history,
            resume=resuming,
            system=request.system,
            since_seq=options.get("since_seq"),
            refresh=options.get("context_refresh"),
        )
        policy = options.get("write_policy")
        # Nothing enforces the grants here, so the current ones travel with every turn.
        if policy and resuming and prompt != self.newest_user_text(history):
            # A catch-up is already labelled; the policy leads it, unless the
            # refreshed packet inside it already states it.
            refresh = options.get("context_refresh") or ""
            if policy not in refresh:
                prompt = f"{policy}\n\n{prompt}"
        elif policy and resuming:
            prompt = f"{policy}\n\n[user]\n{prompt}"
        elif policy and not request.system:
            prompt = f"{policy}\n\n{prompt}"
        elif policy and policy not in request.system:
            # The packet was built for another model (a switch mid-send); the true policy speaks last.
            prompt = f"{prompt}\n\n{policy}"

        argv: list[str] = [self.executable, "--output-format", "stream-json"]
        if alias:
            argv += ["--model", alias]
        if resuming:
            argv += ["--conversation", str(session)]
        argv += _read_root_args(options)
        argv += _permission_args(options)
        # The prompt is the *value* of --print here, not a positional argument -
        # the first divergence from Claude Code, and the reason this cannot
        # reuse that provider's argv builder. It still goes last, so argv[:-2]
        # stays a printable, promptless command line.
        argv += ["--print", prompt]

        return {"argv": argv, "prompt": prompt, "resumed": resuming, "model": alias}

    # ---- the long-lived session --------------------------------------------
    #
    # Validated against agy 1.2.9: one process answers turn after turn from
    # stdin and keeps its conversation (turn 2 answered in ~2.4-3.5s against ~12s
    # for a fresh process), and `--conversation` resumes it under another model.
    # Two measured differences from Claude Code shape this:
    #
    #   * Its first-turn cost is paid when the first message arrives, not at
    #     spawn - a process started 20s early still took 11.5s - so it is
    #     started lazily and never prewarmed.
    #   * `result.usage` is a running total for the whole conversation, across
    #     processes; the parser therefore takes a turn's usage from its steps,
    #     which are per turn, and nothing needs diffing here.
    #
    # No turn-level interrupt was found, so stopping a turn stops the process;
    # the next turn resumes the conversation by id.

    persistent = True
    prewarm = False

    def session_argv(self, request: TurnRequest, resume_id: str | None) -> list[str]:
        argv: list[str] = [
            self.executable,
            "--output-format",
            "stream-json",
            "--input-format",
            "stream-json",
        ]
        alias = _model_id(request.model, request.effort)
        if alias:
            argv += ["--model", alias]
        if resume_id:
            argv += ["--conversation", resume_id]
        argv += _read_root_args(request.options or {})
        argv += _permission_args(request.options or {})
        # Print mode is what makes it headless; the turns come from stdin.
        argv += ["--print", ""]
        return argv

    def encode_turn(self, text: str) -> bytes:
        # `event`, not `type`: the shape agy's decoder demands, found by its own
        # error messages ("missing the \"event\" field").
        line = {"event": "user", "message": {"role": "user", "content": text}}
        return (json.dumps(line) + "\n").encode("utf-8")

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
                # Never the server's own stdin, for the reason the Claude Code
                # provider gives: a CLI that reads piped stdin as extra prompt
                # waits for EOF, which hangs the turn and, on Windows, the
                # event loop with it.
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=options.get("env"),
            )
        except OSError as exc:
            yield StreamChunk(
                kind=ChunkKind.ERROR, message=f"could not start {self.executable}: {exc}"
            )
            return

        cancel = options.get("cancel_token")
        if cancel is not None:
            cancel.attach(process)

        parser = _StreamParser()
        try:
            async for line in _lines(process, FIRST_LINE_TIMEOUT):
                for chunk in parser.feed(line):
                    yield chunk
        except asyncio.TimeoutError:
            yield StreamChunk(
                kind=ChunkKind.ERROR,
                message=(
                    f"{self.executable} produced no output within "
                    f"{FIRST_LINE_TIMEOUT:.0f}s"
                ),
            )
            await proc.terminate_tree_async(process, grace=proc.TIMEOUT_GRACE)
            return
        except asyncio.CancelledError:
            await proc.terminate_tree_async(process)
            raise
        finally:
            if cancel is not None:
                cancel.detach()

        await process.wait()

        if process.returncode != 0 and not parser.saw_result:
            if cancel is not None and cancel.cancelled:
                yield StreamChunk(kind=ChunkKind.ERROR, message="Stopped at your request.")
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
# No I/O, so it can be tested against recorded transcripts - the only way to
# notice that a version bump changed the shape underneath us.
# ---------------------------------------------------------------------------


class _StreamParser:
    """Turns `agy`'s JSON lines into normalized chunks."""

    def __init__(self) -> None:
        self.blocks: list[ContentBlock] = []
        self.conversation_id: str | None = None
        self.saw_result = False
        self.usage: dict[str, int] = {}
        self.status: str | None = None
        self.error: str | None = None
        self.response: str = ""
        self.tail: str = ""
        #: step_index -> tool name, so a DONE/ERROR report can be matched to the
        #: ACTIVE one that named the tool.
        self._tools: dict[int, str] = {}
        #: step_index -> that step's own usage, from its terminal report. Keyed
        #: so a step reported twice is still counted once.
        self._step_usage: dict[int, dict[str, int]] = {}
        #: Tool results that ended DONE with neither `output` nor `error`. agy
        #: reports a refused step that way too, so these are only settled once
        #: `denied_actions` arrives with the result.
        self._unconfirmed: list[ContentBlock] = []
        #: step_index -> the TEXT block that step is writing. Placed in `blocks`
        #: when its first fragment arrives, so text and tool calls are stored in
        #: the order they happened - the order the live view already draws.
        self._segments: dict[int, ContentBlock] = {}

    def _segment(self, index: int) -> ContentBlock:
        block = self._segments.get(index)
        if block is None:
            block = ContentBlock(kind=BlockKind.TEXT, text="")
            self._segments[index] = block
            self.blocks.append(block)
        return block

    def feed(self, line: str) -> list[StreamChunk]:
        line = line.strip()
        if not line or not line.startswith("{"):
            return []
        self.tail = (self.tail + "\n" + line)[-4000:]
        try:
            message = json.loads(line)
        except ValueError:
            # A line we cannot read is a reason to ignore that line, never to
            # discard the ones around it.
            return []
        if not isinstance(message, dict):
            return []

        conversation = message.get("conversation_id")
        if isinstance(conversation, str):
            self.conversation_id = conversation

        match message.get("event"):
            case "init":
                return self._init(message.get("init") or {})
            case "step_update":
                return self._step(message.get("step_update") or {})
            case "result":
                return self._result(message.get("result") or {})
            case _:
                # Unknown shapes are ignored rather than guessed at.
                return []

    def _init(self, init: dict[str, Any]) -> list[StreamChunk]:
        return [
            StreamChunk(
                kind=ChunkKind.STATUS,
                message="Starting",
                # `session_id` is the contract's generic name for "the vendor
                # handle worth remembering", which is what the engine persists
                # as `thread.provider_session`. `agy` calls it a conversation
                # id; emitting only its name would mean the engine never stored
                # it and every turn silently re-sent the whole thread.
                meta={
                    "session_id": self.conversation_id or "",
                    "cwd": init.get("cwd") or "",
                },
            )
        ]

    def _step(self, step: dict[str, Any]) -> list[StreamChunk]:
        """One step report.

        `text_delta` is emitted on every state because it is a genuine
        increment each time - the DONE report carries the tail of the answer,
        not a repeat of it. Everything *countable* is taken from the terminal
        states only, which is the opposite rule and the reason they are read
        separately.
        """
        chunks: list[StreamChunk] = []

        text = step.get("text_delta")
        if isinstance(text, str) and text:
            chunks.append(StreamChunk(kind=ChunkKind.TEXT_DELTA, text=text))
            if step.get("step_type") != "tool":
                self._segment(int(step.get("step_index") or 0)).text += text

        state = str(step.get("state") or "").upper()

        if step.get("step_type") == "tool":
            chunks.extend(self._tool(step, state))

        # Usage arrives on the terminal report only. Adding it on ACTIVE as well
        # would count every step twice. Each step reports its own model call, so
        # a turn's usage is the sum of its steps.
        if state in ("DONE", "ERROR"):
            usage = step.get("usage") or {}
            if isinstance(usage, dict) and usage:
                self._step_usage[int(step.get("step_index") or 0)] = _tokens(usage)
                self.usage = {
                    key: sum(u[key] for u in self._step_usage.values())
                    for key in ("input", "output", "cache_read")
                }
        return chunks

    def _tool(self, step: dict[str, Any], state: str) -> list[StreamChunk]:
        """A tool call this runtime executed itself.

        ERROR is handled here and not folded into DONE because it is how a
        *refused* tool reports itself, and the refusal is the whole signal: the
        turn still ends `SUCCESS` with an empty response, so a reader who is
        not shown the denial sees the model decline to do anything for no
        stated reason.
        """
        index = int(step.get("step_index") or 0)
        info = step.get("tool_info") or {}
        if not isinstance(info, dict):
            info = {}
        name = str(info.get("name") or step.get("tool_name") or "")
        params = info.get("parameters")
        if not isinstance(params, dict):
            params = {}

        if state == "ACTIVE":
            self._tools[index] = name
            block = ContentBlock(
                kind=BlockKind.TOOL_USE,
                tool_id=str(index),
                tool_name=name,
                tool_input=dict(params),
            )
            self.blocks.append(block)
            return [StreamChunk(kind=ChunkKind.TOOL_START, block=block)]

        if state not in ("DONE", "ERROR"):
            return []

        error = info.get("error")
        detail = ""
        if isinstance(error, dict):
            detail = str(error.get("message") or error.get("type") or "")
        failed = state == "ERROR" or bool(detail)

        block = ContentBlock(
            kind=BlockKind.TOOL_RESULT,
            tool_id=str(index),
            tool_name=name or self._tools.get(index, ""),
            content=detail[:4000] if failed else _subject(params),
            is_error=failed,
        )
        if not failed and "output" not in info:
            self._unconfirmed.append(block)
        self.blocks.append(block)
        return [StreamChunk(kind=ChunkKind.TOOL_RESULT, block=block)]

    @property
    def native_session_id(self) -> str | None:
        return self.conversation_id

    def _result(self, result: dict[str, Any]) -> list[StreamChunk]:
        self.saw_result = True
        self.status = str(result.get("status") or "")
        # A warm turn in a long-lived process gets no `init` line; the result
        # still names the conversation.
        nested = result.get("conversation_id")
        if isinstance(nested, str) and nested:
            self.conversation_id = nested

        # `result.usage` is a running total for the whole *conversation*, not
        # this turn: measured against agy 1.2.9, a resumed conversation's first
        # turn reported every earlier turn's tokens again (62,838 for a ~13k
        # turn). The steps' own reports are this turn's; the result is used only
        # when no step reported any.
        usage = result.get("usage") or {}
        if isinstance(usage, dict) and usage and not self._step_usage:
            self.usage = _tokens(usage)

        response = result.get("response")
        if isinstance(response, str):
            self.response = response

        if self.status and self.status != OK_STATUS:
            self.error = f"{self.executable_name} ended with status {self.status}"

        chunks: list[StreamChunk] = []
        denied_actions = [d for d in result.get("denied_actions") or [] if isinstance(d, dict)]

        # A refused step does not always arrive as ERROR. Measured against agy
        # 1.2.9, a denied read or write can end DONE with no error, identical to
        # a successful *write* (which also carries no `output`); only this list
        # tells them apart. Left alone, a refused read was stored - and shown -
        # as a successful one. Over-marking a write that did land is the safe
        # direction: wrong-but-visible beats wrong-and-quiet.
        refused = {_snake(str(d.get("display_name") or "")) for d in denied_actions}
        for block in self._unconfirmed:
            if block.tool_name in refused:
                block.is_error = True
                block.content = (
                    "Refused by the CLI's own permissions. agy reported this step "
                    "as completed, but it returned nothing."
                )

        # A denial is the conversation's business. Without this the turn reads
        # as the model having simply chosen not to act.
        for denied in denied_actions:
            if isinstance(denied, dict):
                label = denied.get("display_name") or denied.get("action") or "action"
                chunks.append(
                    StreamChunk(
                        kind=ChunkKind.STATUS,
                        message=f"Denied by the CLI's own permissions: {label}",
                    )
                )
        return chunks

    #: Named separately so the error sentence does not hard-code the binary in
    #: two places.
    executable_name = "agy"

    def finish(self) -> list[StreamChunk]:
        """What the turn produced, in PEGASUS's format, in the order it happened.

        Text is stored where it was written - before, between and after the tool
        calls - because storing the whole answer first put every tool call
        underneath it, so the cards jumped below the answer at `turn_end`.

        `result.response` is still the authority on *what* the text is: measured
        against agy 1.2.9 it is exactly the steps' fragments joined. If they
        disagree, a fragment went missing, and the stated string is kept - after
        the tool calls, where a final answer belongs - rather than the pieces.
        """
        segments = list(self._segments.values())
        if self.saw_result and "".join(b.text or "" for b in segments) != self.response:
            pieces = {id(b) for b in segments}
            self.blocks = [b for b in self.blocks if id(b) not in pieces]
            if self.response:
                self.blocks.append(ContentBlock(kind=BlockKind.TEXT, text=self.response))

        chunks: list[StreamChunk] = []
        for block in self.blocks:
            if block.kind is BlockKind.TEXT and not (block.text or "").strip():
                continue
            chunks.append(StreamChunk(kind=ChunkKind.BLOCK, block=block))

        if self.error:
            chunks.append(StreamChunk(kind=ChunkKind.ERROR, message=self.error))

        chunks.append(
            StreamChunk(
                kind=ChunkKind.USAGE,
                input_tokens=self.usage.get("input", 0),
                output_tokens=self.usage.get("output", 0),
                cache_read_tokens=self.usage.get("cache_read", 0),
                # Deliberately None: `agy` reports tokens and never a cost, so
                # there is no runtime figure to believe. Reporting 0.0 would
                # state that the turn was free.
                cost=None,
                message=self.status or "",
                meta={"session_id": self.conversation_id or ""},
            )
        )
        return chunks


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _snake(display_name: str) -> str:
    """`ViewFile` -> `view_file`: `denied_actions` names a tool by its display
    name, and a step names it by its tool name."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", display_name).lower()


def _tokens(usage: dict[str, Any]) -> dict[str, int]:
    return {
        "input": int(usage.get("input_tokens") or 0),
        "output": int(usage.get("output_tokens") or 0),
        "cache_read": int(usage.get("cache_read_tokens") or 0),
    }


def _permission_args(options: dict[str, Any]) -> list[str]:
    """`--dangerously-skip-permissions`, only when the engine passed the opt-in.

    Without it `agy` auto-denies every write outside the system temp directory in
    headless mode, whatever PEGASUS granted. With it nothing refuses a write
    anywhere - not `agy`, and PEGASUS has no hook on this path to take its place.
    It is therefore a deliberate, person-set choice (the `gemini_cli_skip_permissions`
    setting), never a default and never inferred from a grant.
    """
    return ["--dangerously-skip-permissions"] if options.get("skip_permissions") else []


def _read_root_args(options: dict[str, Any]) -> list[str]:
    """`--add-dir` for each directory the engine lets `agy` read.

    Measured against agy 1.2.9: the process cwd does *not* make a directory
    agy's workspace - its active workspace is `~/.gemini/antigravity-cli/scratch`
    - so every read of the repository was soft-denied as non-workspace access,
    on any drive. Only `--add-dir` grants it, for reads only (writes are still
    soft-denied), matched by whole path segment, and on every spawn: a resumed
    conversation that never had it gains it. `trustedWorkspaces` is the
    "trust this folder" prompt for workspace customizations and grants nothing.
    """
    argv: list[str] = []
    for root in options.get("read_roots") or ():
        argv += ["--add-dir", str(root)]
    return argv


def _model_id(model: Any, effort: str | None) -> str:
    """`family` + chosen effort -> the id `agy` accepts.

    Falls back within the family's *own* declared levels rather than to a fixed
    word: "medium" does not exist for 3.1 Pro, and sending it would be rejected
    by the CLI for a reason the person never chose.
    """
    capabilities = getattr(model, "capabilities", None) or {}
    family = str(capabilities.get("alias") or "")
    if not family:
        return ""
    levels = [str(x) for x in (capabilities.get("effort_levels") or [])]
    if not levels:
        # A family with no declared levels is already a complete id.
        return family
    chosen = effort if effort in levels else ("medium" if "medium" in levels else levels[0])
    return f"{family}-{chosen}"


def _split(model_id: str) -> tuple[str, str] | None:
    """`gemini-3.8-flash-high` -> (`gemini-3.8-flash`, `high`), or None."""
    for level in EFFORT_ORDER:
        suffix = f"-{level}"
        if model_id.endswith(suffix):
            return model_id[: -len(suffix)], level
    return None


def _cache_path() -> Path:
    return config.home() / MODELS_CACHE_NAME


def _query_models(executable: str) -> list[tuple[str, str]]:
    """`agy models` as (id, display name) pairs.

    Returns empty rather than raising: a model list that cannot be fetched is a
    reason to fall back, never a reason to fail starting the dashboard.
    """
    try:
        result = subprocess.run(
            [executable, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=MODELS_QUERY_TIMEOUT,
            **proc.hidden(),
        )
    except (OSError, subprocess.SubprocessError):
        return []

    rows: list[tuple[str, str]] = []
    for line in (result.stdout or "").splitlines():
        # Tab-separated: "<id>\t<display name>". The status chatter the CLI
        # writes while fetching has no tab and is skipped by the same test.
        if "\t" not in line:
            continue
        model_id, _, display = line.partition("\t")
        model_id, display = model_id.strip(), display.strip()
        if model_id and display:
            rows.append((model_id, display))
    return rows


def _families() -> list[tuple[str, str, tuple[str, ...]]]:
    """The Gemini families on offer, as (family id, display name, efforts).

    Cached on disk because the query costs ~5s and a network round trip while
    the dashboard is starting, and the answer only changes when the CLI is
    updated. A stale cache is preferred to no answer; the fallback is used only
    when there has never been one.
    """
    path = _cache_path()
    cached: list[tuple[str, str]] = []
    try:
        if path.exists():
            blob = json.loads(path.read_text(encoding="utf-8"))
            cached = [(str(r[0]), str(r[1])) for r in blob.get("rows") or []]
            if time.time() - float(blob.get("at") or 0) < MODELS_CACHE_SECONDS and cached:
                return _group(cached)
    except (OSError, ValueError, TypeError, IndexError):
        cached = []

    executable = shutil.which(GeminiCliProvider.executable)
    rows = _query_models(executable) if executable else []
    if rows:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"at": time.time(), "rows": [list(r) for r in rows]}),
                encoding="utf-8",
            )
        except OSError:
            # A cache that cannot be written is not a reason to fail.
            pass
        return _group(rows)

    if cached:
        # Stale, but real. Better than a floor that may not describe this CLI.
        return _group(cached)
    return list(FALLBACK_FAMILIES)


def _group(rows: list[tuple[str, str]]) -> list[tuple[str, str, tuple[str, ...]]]:
    """`agy models` -> one entry per *model*, as (alias, display, efforts).

    Two shapes come back from the CLI and they are not interchangeable:

      * **An effort-bearing family.** Several ids sharing a stem that differ
        only by a `-low|-medium|-high` suffix. These collapse into one model
        whose effort is a separate control, and the alias is the stem.
      * **A standalone model.** Anything else - `claude-sonnet-4-6`, or
        `claude-opus-4-6-thinking`, whose suffix only looks like one. The alias
        is the whole id and there is no effort control.

    **A stem with exactly one level is standalone, not a family.**
    `gpt-oss-120b-medium` splits cleanly, but "medium" is the only level on
    offer, so treating it as a family would draw an effort control with one
    option and - worse - make the alias `gpt-oss-120b`, an id the CLI does not
    have. One level is not a choice.
    """
    families: dict[str, dict[str, Any]] = {}
    standalone: list[tuple[str, str]] = []

    for model_id, display in rows:
        split = _split(model_id)
        if not split:
            standalone.append((model_id, display))
            continue
        stem, level = split
        entry = families.setdefault(stem, {"display": "", "levels": {}})
        entry["levels"][level] = (model_id, display)
        if not entry["display"]:
            # "Gemini 3.8 Flash (High)" -> "Gemini 3.8 Flash". The parenthesis
            # is the effort, which is no longer part of the model's name.
            entry["display"] = display.split("(")[0].strip() or stem

    out: list[tuple[str, str, tuple[str, ...]]] = []
    for stem, entry in families.items():
        levels = tuple(level for level in EFFORT_ORDER if level in entry["levels"])
        if len(levels) >= 2:
            out.append((stem, str(entry["display"]), levels))
            continue
        # A single level: keep the CLI's own id and its own name, parenthesis
        # included - "(Medium)" is this model's identity, not a control.
        only_id, only_display = entry["levels"][levels[0]]
        standalone.append((only_id, only_display))

    out.extend((model_id, display, ()) for model_id, display in standalone)
    # Gemini first, because this provider is reached as the Gemini CLI, then
    # whatever else the binary serves. Within Gemini: Pro before Flash, newest
    # first, which is the order the CLI itself lists them in.
    out.sort(key=lambda item: (not item[0].startswith("gemini-"), item[0]))
    out.sort(
        key=lambda item: (
            not item[0].startswith("gemini-"),
            0 if "pro" in item[0] else 1,
            _version_key(item[0]),
        )
    )
    return out


def _version_key(family: str) -> tuple[float, str]:
    """Newest first within a tier: `gemini-3.8-flash` before `gemini-3.6-flash`."""
    for part in family.split("-"):
        try:
            return (-float(part), family)
        except ValueError:
            continue
    return (0.0, family)


def _subject(params: dict[str, Any]) -> str:
    """A one-line subject for a finished tool call, or empty."""
    for key in SUBJECT_KEYS:
        value = params.get(key)
        if isinstance(value, str) and value:
            return value[:300]
    return ""


async def _lines(
    process: asyncio.subprocess.Process, first_timeout: float
) -> AsyncIterator[str]:
    """Yield stdout lines as they arrive.

    Only the first line gets a deadline: a CLI that never starts is worth
    reporting quickly, while one that is working may legitimately think for
    minutes between lines.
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


def _classify(returncode: int, stderr: str, tail: str) -> str:
    """Why a run died without a result line.

    A sentence a person can act on rather than an `ExitClass` - the task
    adapter owns the full classifier. The auth wording is `agy`'s own: its log
    says "You are not logged into Antigravity" when the session has lapsed.
    """
    blob = f"{stderr}\n{tail}".lower()
    if "not logged in" in blob or "unauthenticated" in blob or "login" in blob:
        return "Antigravity is not signed in. Run `agy` once and log in."
    if "resource_exhausted" in blob or "quota" in blob or "rate limit" in blob:
        return "Antigravity reported a usage limit. Try again later or switch model."
    if "permission" in blob and "headless" in blob:
        # The CLI's own explanation of an auto-denial, which is not a crash.
        return (
            "A tool needed a permission the CLI cannot prompt for in headless "
            "mode, so it was denied. Add an allow-rule in Antigravity's "
            "settings.json to let it proceed."
        )
    first = stderr.strip().splitlines()
    if first:
        return f"agy exited {returncode}: {first[-1][:300]}"
    return f"agy exited {returncode} without producing a result"
