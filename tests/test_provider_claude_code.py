"""The Claude Code provider: invocation, parsing, and what it must never claim.

The parser is tested against **lines captured from the real CLI 2.1.236**, not
from documentation and not from a guess. That is the only way a version bump
shows up as a failing test rather than as a chat window that mysteriously stops
streaming.

What is deliberately not here: a test that runs the real binary. Those exist as
scripted end-to-end runs because they cost money and need an authenticated
install; this module keeps the *translation* deterministic and offline, exactly
as `fake_agent.py` does for the task adapter.
"""

from __future__ import annotations

import json

import pytest

from pegasus.enums import BlockKind, MessageRole
from pegasus.models import ContentBlock, Message, Model
from pegasus.providers import ChunkKind, WriteBoundary
from pegasus.providers.base import TurnRequest
from pegasus.providers.claude_code import (
    ClaudeCodeProvider,
    _render_prompt,
    _StreamParser,
)

SESSION = "38bb6ffc-cebc-4e5e-a5f6-2393d4162fff"


def line(payload: dict) -> str:
    return json.dumps(payload) + "\n"


#: Captured verbatim from CLI 2.1.236. Trimmed of fields nothing reads, but the
#: *shape* - the nesting, the key names, the wrapping of SSE inside
#: `stream_event` - is exactly what the binary emits.
INIT = {
    "type": "system", "subtype": "init", "session_id": SESSION,
    "cwd": "/repo", "model": "claude-opus-5", "permissionMode": "default",
    "claude_code_version": "2.1.236", "apiKeySource": "none",
}
STATUS = {"type": "system", "subtype": "status", "status": "requesting", "session_id": SESSION}
TEXT_DELTA = {
    "type": "stream_event", "session_id": SESSION,
    "event": {"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": "OK"}},
}
THINKING_DELTA = {
    "type": "stream_event", "session_id": SESSION,
    "event": {"type": "content_block_delta", "index": 0,
              "delta": {"type": "thinking_delta", "thinking": "hmm"}},
}
ASSISTANT = {
    "type": "assistant", "session_id": SESSION,
    "message": {"model": "claude-opus-5", "role": "assistant",
                "content": [{"type": "text", "text": "OK"}],
                "usage": {"input_tokens": 2, "output_tokens": 4}},
}
TOOL_USE = {
    "type": "assistant", "session_id": SESSION,
    "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_1", "name": "Read",
         "input": {"file_path": "src/app.py"}}]},
}
TOOL_RESULT = {
    "type": "user", "session_id": SESSION,
    "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "x = 1"}]},
}
RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "session_id": SESSION,
    "stop_reason": "end_turn", "total_cost_usd": 0.39362700000000006, "num_turns": 1,
    "usage": {"input_tokens": 2, "output_tokens": 4, "cache_read_input_tokens": 0},
    "permission_denials": [], "result": "OK",
}


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def test_no_api_key_is_required(monkeypatch):
    """The whole reason this provider exists on a machine with no key: the CLI
    holds its own credential. A real run reported `apiKeySource: "none"` and
    answered anyway."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(ClaudeCodeProvider, "sdk_installed", classmethod(lambda cls: True))

    assert ClaudeCodeProvider.available() is True
    assert ClaudeCodeProvider.unavailable_reason() is None


def test_a_missing_binary_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(ClaudeCodeProvider, "sdk_installed", classmethod(lambda cls: False))
    assert "PATH" in ClaudeCodeProvider.unavailable_reason()


# ---------------------------------------------------------------------------
# Invocation
# ---------------------------------------------------------------------------


def model(key: str = "claude-code/opus", **caps) -> Model:
    return Model(
        id=1, key=key, provider_id=1, display_name=key,
        capabilities={"runtime": "claude_code", "alias": "opus", **caps},
        created_at="2026-09-11T00:00:00+00:00", updated_at="2026-09-11T00:00:00+00:00",
    )


def message(seq: int, role: MessageRole, text: str, model_key: str | None = None) -> Message:
    return Message(
        id=seq, thread_id=1, seq=seq, role=role, model_key=model_key,
        content=[ContentBlock(kind=BlockKind.TEXT, text=text)],
        created_at="2026-09-11T00:00:00+00:00",
    )


def test_the_invocation_asks_for_streaming_with_deltas():
    """`--include-partial-messages` is what makes this live rather than a long
    pause followed by a wall of text. Without it the CLI emits only assembled
    messages."""
    wire = ClaudeCodeProvider().to_wire(
        TurnRequest(model=model(), history=[message(1, MessageRole.USER, "hi")])
    )
    argv = wire["argv"]

    assert "--print" in argv
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in argv
    assert "--include-partial-messages" in argv


def test_the_model_alias_is_passed_through():
    """A person choosing "Opus" means the current Opus. Aliases keep working
    across releases where a dated id would not."""
    wire = ClaudeCodeProvider().to_wire(
        TurnRequest(model=model(alias="sonnet"), history=[message(1, MessageRole.USER, "hi")])
    )
    assert wire["argv"][wire["argv"].index("--model") + 1] == "sonnet"


def test_the_effort_reaches_the_cli():
    """The composer's effort picker, arriving as a flag.

    `--effort <level>` is a real flag on the installed CLI (low, medium, high,
    xhigh, max) and `TurnRequest.effort` was carried all the way to `to_wire`
    and then dropped. The picker existed, the flag existed, and nothing joined
    them - so every Claude Code turn ran at the CLI's default whatever was
    chosen, which is the failure this codebase names as a control wired to
    nothing.
    """
    wire = ClaudeCodeProvider().to_wire(
        TurnRequest(
            model=model(),
            history=[message(1, MessageRole.USER, "hi")],
            effort="xhigh",
        )
    )
    argv = wire["argv"]
    assert argv[argv.index("--effort") + 1] == "xhigh"


def test_no_effort_means_no_flag():
    """The other half. Sending `--effort` with an empty value, or defaulting it
    here, would override whatever the CLI would otherwise choose - and a turn
    that quietly ran at a level nobody asked for is indistinguishable from one
    that honoured the request."""
    wire = ClaudeCodeProvider().to_wire(
        TurnRequest(model=model(), history=[message(1, MessageRole.USER, "hi")])
    )
    assert "--effort" not in wire["argv"]


def test_the_thinking_switch_asks_for_the_reasoning_to_be_shown():
    """Without an explicit display, the CLI in `--print` mode streams a
    `thinking` block whose every delta is an empty string: the model reasoned
    and nobody could see it. Observed against CLI 2.1.236 - four empty deltas
    without the flag, the reasoning with it. The switch said "show reasoning"
    and was wired to nothing."""
    wire = ClaudeCodeProvider().to_wire(
        TurnRequest(
            model=model(),
            history=[message(1, MessageRole.USER, "hi")],
            show_thinking=True,
        )
    )
    argv = wire["argv"]
    assert argv[argv.index("--thinking-display") + 1] == "summarized"


def test_thinking_off_leaves_the_display_to_the_cli():
    wire = ClaudeCodeProvider().to_wire(
        TurnRequest(model=model(), history=[message(1, MessageRole.USER, "hi")])
    )
    assert "--thinking-display" not in wire["argv"]


def test_a_summarized_thinking_stream_is_forwarded_as_thinking():
    """The shape the flag produces, recorded from the real binary: a thinking
    block opens, `thinking_delta`s carry text, and the assembled message holds
    the whole of it. Both halves must come through - the deltas paint the live
    turn, the assembled block is what gets stored."""
    from pegasus.providers.base import ChunkKind
    from pegasus.providers.claude_code import _StreamParser

    parser = _StreamParser()
    lines = [
        {"type": "stream_event", "event": {"type": "content_block_start", "index": 0,
                                           "content_block": {"type": "thinking", "thinking": "", "signature": ""}}},
        {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                           "delta": {"type": "thinking_delta", "thinking": "The fundamental "}}},
        {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                           "delta": {"type": "thinking_delta", "thinking": "solution is (8,3)."}}},
        {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "The fundamental solution is (8,3).", "signature": "sig"},
            {"type": "text", "text": "(1,0), (8,3), (127,48)"},
        ]}},
    ]
    chunks = [c for line in lines for c in parser.feed(json.dumps(line))]
    assert "".join(c.text for c in chunks if c.kind is ChunkKind.THINKING_DELTA) == (
        "The fundamental solution is (8,3)."
    )
    stored = [c.block for c in parser.finish() if c.kind is ChunkKind.BLOCK]
    assert [b.kind for b in stored] == [BlockKind.THINKING, BlockKind.TEXT]
    assert stored[0].text == "The fundamental solution is (8,3)."


def test_the_catalog_declares_the_levels_the_cli_takes():
    """Probed from `--help`, not assumed (Risk 10). The UI reads this to decide
    which levels to offer, so a model that does not declare them offers none -
    which is what hid the picker on the only provider that works without an API
    key."""
    for spec in ClaudeCodeProvider().catalog():
        assert spec.capabilities["effort_levels"] == [
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        ]


def test_settings_bring_the_permission_mode_with_them():
    """Load-bearing, and the subject of docs/CLAUDE-CODE-BOUNDARY.md: under the
    CLI's default rules a write is refused by Claude Code before PEGASUS's hook
    is consulted, which looks like enforcement and is not ours."""
    wire = ClaudeCodeProvider().to_wire(
        TurnRequest(
            model=model(),
            history=[message(1, MessageRole.USER, "hi")],
            options={"settings": {"hooks": {}}},
        )
    )
    argv = wire["argv"]

    assert "--settings" in argv
    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"


def test_no_permission_mode_without_a_hook():
    """Bypassing the vendor's rules is only safe *because* the hook replaces
    them. Doing it with no hook configured would remove the boundary rather
    than relocate it."""
    wire = ClaudeCodeProvider().to_wire(
        TurnRequest(model=model(), history=[message(1, MessageRole.USER, "hi")])
    )
    assert "--permission-mode" not in wire["argv"]


# ---------------------------------------------------------------------------
# History and resume
# ---------------------------------------------------------------------------


def test_a_fresh_session_receives_the_whole_conversation():
    """PEGASUS's stored messages are the source of truth, and a new CLI session
    knows nothing. This is also what makes a model switch work."""
    history = [
        message(1, MessageRole.USER, "first question"),
        message(2, MessageRole.ASSISTANT, "first answer", model_key="claude-code/opus"),
        message(3, MessageRole.USER, "second question"),
    ]
    prompt = _render_prompt(history, resume=False, system=None)

    assert "first question" in prompt
    assert "first answer" in prompt
    assert "second question" in prompt


def test_resuming_sends_only_the_new_turn():
    """Claude Code still holds the rest in its own session; re-sending it would
    duplicate the conversation inside the model's context."""
    history = [
        message(1, MessageRole.USER, "first question"),
        message(2, MessageRole.ASSISTANT, "first answer", model_key="claude-code/opus"),
        message(3, MessageRole.USER, "second question"),
    ]
    assert _render_prompt(history, resume=True, system=None) == "second question"


def test_resume_is_refused_when_the_runtime_changed():
    """A session id from a previous Claude Code turn has never seen the turns
    another model produced in between. Resuming it would silently drop them."""
    request = TurnRequest(
        model=model(),
        history=[message(1, MessageRole.USER, "hi")],
        options={"session_id": SESSION, "same_runtime": False},
    )
    wire = ClaudeCodeProvider().to_wire(request)

    assert wire["resumed"] is False
    assert "--resume" not in wire["argv"]


def test_resume_is_used_when_the_runtime_is_the_same():
    request = TurnRequest(
        model=model(),
        history=[message(1, MessageRole.USER, "hi")],
        options={"session_id": SESSION, "same_runtime": True},
    )
    wire = ClaudeCodeProvider().to_wire(request)

    assert wire["resumed"] is True
    assert wire["argv"][wire["argv"].index("--resume") + 1] == SESSION


def test_claude_code_is_held_by_its_hook_not_by_a_restated_policy():
    """The advisory restatement is Gemini's substitute for a hook Claude Code
    already has. Its resumed prompt stays exactly the new turn."""
    request = TurnRequest(
        model=model(),
        history=[message(1, MessageRole.USER, "hi")],
        options={"session_id": SESSION, "same_runtime": True, "write_policy": "## What you may change"},
    )
    wire = ClaudeCodeProvider().to_wire(request)

    assert ClaudeCodeProvider.write_boundary is WriteBoundary.HOOK
    assert wire["prompt"] == "hi"
    assert not any("What you may change" in part for part in wire["argv"])


# ---------------------------------------------------------------------------
# Parsing the real wire shape
# ---------------------------------------------------------------------------


def feed(parser: _StreamParser, *payloads: dict) -> list:
    chunks = []
    for payload in payloads:
        chunks.extend(parser.feed(line(payload)))
    return chunks


def test_text_deltas_arrive_as_deltas():
    """The live half. These are what reach the browser character by character."""
    chunks = feed(_StreamParser(), TEXT_DELTA)

    assert [c.kind for c in chunks] == [ChunkKind.TEXT_DELTA]
    assert chunks[0].text == "OK"


def test_only_real_reasoning_becomes_thinking():
    """§7: never fabricate reasoning. A `thinking_delta` is the runtime telling
    us the model reasoned; a status line is not, and must not wear the label."""
    thinking = feed(_StreamParser(), THINKING_DELTA)
    status = feed(_StreamParser(), STATUS)

    assert [c.kind for c in thinking] == [ChunkKind.THINKING_DELTA]
    assert [c.kind for c in status] == [ChunkKind.STATUS]
    assert status[0].message == "Working"


def test_an_unmapped_status_is_dropped_rather_than_shown_raw():
    """An internal state name in a chat transcript is noise, not progress."""
    unknown = {"type": "system", "subtype": "status", "status": "some_internal_state"}
    assert feed(_StreamParser(), unknown) == []


def test_a_tool_call_is_reported_as_it_starts():
    chunks = feed(_StreamParser(), TOOL_USE)

    assert [c.kind for c in chunks] == [ChunkKind.TOOL_START]
    block = chunks[0].block
    assert (block.tool_name, block.tool_id) == ("Read", "toolu_1")
    assert block.tool_input == {"file_path": "src/app.py"}


def test_a_tool_result_is_matched_back_to_its_call():
    """So the UI can say "Read src/app.py ✓" rather than showing an anonymous
    tick next to a result whose call has scrolled away."""
    parser = _StreamParser()
    feed(parser, TOOL_USE)
    chunks = feed(parser, TOOL_RESULT)

    assert [c.kind for c in chunks] == [ChunkKind.TOOL_RESULT]
    assert chunks[0].block.tool_name == "Read"
    assert chunks[0].block.is_error is False


def test_the_assembled_message_is_what_gets_stored():
    """Deltas paint; the assembled message is authoritative. Rebuilding blocks
    from deltas by hand is how a tool call's arguments get truncated."""
    parser = _StreamParser()
    feed(parser, TEXT_DELTA, TEXT_DELTA, ASSISTANT, RESULT)

    blocks = [c.block for c in parser.finish() if c.kind is ChunkKind.BLOCK]
    assert [b.kind for b in blocks] == [BlockKind.TEXT]
    assert blocks[0].text == "OK"


def test_the_runtime_reports_its_own_cost():
    """Claude Code's figure includes cache-creation tokens no registry rate can
    price. A computed cost would under-report a turn by most of its spend - the
    observed run cost $0.39 on 4 output tokens."""
    parser = _StreamParser()
    feed(parser, RESULT)
    usage = next(c for c in parser.finish() if c.kind is ChunkKind.USAGE)

    assert usage.cost == pytest.approx(0.393627)
    assert usage.input_tokens == 2
    assert usage.output_tokens == 4


def test_the_session_id_is_carried_for_the_next_turn():
    parser = _StreamParser()
    feed(parser, INIT, RESULT)
    usage = next(c for c in parser.finish() if c.kind is ChunkKind.USAGE)

    assert usage.meta["session_id"] == SESSION


def test_a_scope_denial_is_surfaced_to_the_person():
    """A person should see that PEGASUS refused something, not wonder why the
    model changed its mind."""
    denied = {**RESULT, "permission_denials": [{"tool_name": "Edit"}]}
    chunks = feed(_StreamParser(), denied)

    assert any(
        c.kind is ChunkKind.STATUS and "Denied by scope" in c.message for c in chunks
    )


def test_an_error_result_becomes_an_error_chunk():
    failed = {**RESULT, "is_error": True, "subtype": "error_during_execution",
              "result": "something went wrong"}
    parser = _StreamParser()
    feed(parser, failed)

    errors = [c.message for c in parser.finish() if c.kind is ChunkKind.ERROR]
    assert errors == ["error_during_execution: something went wrong"]


def test_a_signed_out_cli_says_how_to_sign_in():
    """Captured from CLI 2.1.267 with an expired login: `is_error` true, subtype
    "success", the reason in `result`. Stored as "success: Failed to
    authenticate..." it told nobody what to do."""
    from pegasus.adapters.claude_code import SIGN_IN_HINT

    signed_out = {**RESULT, "is_error": True, "subtype": "success",
                  "result": "Failed to authenticate: OAuth session expired and could not be refreshed"}
    parser = _StreamParser()
    feed(parser, signed_out)

    (error,) = [c.message for c in parser.finish() if c.kind is ChunkKind.ERROR]
    assert error.startswith(SIGN_IN_HINT)
    assert "OAuth session expired" in error
    assert not error.startswith("success")


def test_a_failed_turn_reported_as_success_is_not_prefixed_with_success():
    odd = {**RESULT, "is_error": True, "subtype": "success", "result": "the tool crashed"}
    parser = _StreamParser()
    feed(parser, odd)

    assert [c.message for c in parser.finish() if c.kind is ChunkKind.ERROR] == ["the tool crashed"]


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------


def test_malformed_output_does_not_end_the_turn():
    """A version that emits a line we cannot read is a reason to ignore that
    line, not to throw away the ones around it."""
    parser = _StreamParser()
    parser.feed("{not json at all\n")
    parser.feed("\n")
    parser.feed("some plain text the CLI printed\n")
    chunks = feed(parser, TEXT_DELTA)

    assert [c.kind for c in chunks] == [ChunkKind.TEXT_DELTA]


def test_an_unknown_line_type_is_ignored_rather_than_guessed_at():
    assert feed(_StreamParser(), {"type": "something_new_in_a_later_version"}) == []


def test_a_turn_with_no_result_line_is_noticed():
    """`saw_result` is what tells `stream()` whether a non-zero exit needs
    classifying or whether the turn simply ended."""
    parser = _StreamParser()
    feed(parser, INIT, TEXT_DELTA)
    assert parser.saw_result is False

    feed(parser, RESULT)
    assert parser.saw_result is True
