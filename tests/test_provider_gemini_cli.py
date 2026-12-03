"""The Gemini CLI provider, and the CLI/API split it exists to prove.

Every wire-shape payload here was **captured from `agy` 1.2.7 on a real
machine**, not invented. That matters more than usual: the Antigravity task
adapter was written against a fake for the whole build, and the first contact
with the real binary immediately showed a step state the fake never produced
(`ERROR`, which is how a refused tool reports itself). A test written against
an imagined shape would have frozen that gap in place.
"""

from __future__ import annotations

import json

import pytest

from pegasus.enums import BlockKind, MessageRole
from pegasus.models import ContentBlock, Message, Model
from pegasus.providers import AuthKind, CliModelClient, WriteBoundary, registered
from pegasus.providers.anthropic import AnthropicClient
from pegasus.providers.base import ChunkKind
from pegasus.providers.claude_code import ClaudeCodeProvider
from pegasus.providers.gemini_cli import GeminiCliProvider, _StreamParser


# ---------------------------------------------------------------------------
# The split: CLI providers and API providers authenticate independently
# ---------------------------------------------------------------------------


def test_cli_providers_declare_a_session_and_api_providers_a_key():
    assert GeminiCliProvider.auth_kind is AuthKind.CLI_SESSION
    assert ClaudeCodeProvider.auth_kind is AuthKind.CLI_SESSION
    assert AnthropicClient.auth_kind is AuthKind.API_KEY


def test_a_cli_provider_names_no_credential_environment():
    """The bug this split exists to kill: a CLI that has been signed in for
    weeks being reported unusable because an unrelated API key is unset."""
    assert GeminiCliProvider.credential_env == ()
    assert GeminiCliProvider.credential_present() is True


def test_a_missing_api_key_never_disables_the_cli_provider(monkeypatch):
    """Gemini is reachable two ways, and they must not share a fate."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(GeminiCliProvider, "sdk_installed", classmethod(lambda cls: True))

    from pegasus.providers.google import GoogleClient

    assert GoogleClient.unavailable_reason() is not None
    assert GeminiCliProvider.unavailable_reason() is None


def test_availability_follows_the_binary(monkeypatch):
    monkeypatch.setattr(GeminiCliProvider, "sdk_installed", classmethod(lambda cls: False))
    reason = GeminiCliProvider.unavailable_reason()
    assert reason is not None
    assert "agy" in reason and "PATH" in reason

    monkeypatch.setattr(GeminiCliProvider, "sdk_installed", classmethod(lambda cls: True))
    assert GeminiCliProvider.unavailable_reason() is None


def test_an_empty_credential_env_never_produces_a_dangling_sentence():
    """`"no credential: set "` told a person to set nothing in particular.

    It could only be reached by an API provider that named no credential, which
    is a bug - so the message says that instead of trailing off.
    """

    class Broken(AnthropicClient):
        name = "broken"
        credential_env: tuple[str, ...] = ()

    reason = Broken.unavailable_reason()
    assert reason is not None
    assert not reason.rstrip().endswith("set")
    assert "no way to authenticate" in reason


def test_every_cli_provider_is_registered_and_typed():
    cli = {n: c for n, c in registered().items() if issubclass(c, CliModelClient)}
    assert set(cli) == {"claude_code", "gemini_cli"}
    for client in cli.values():
        assert client.executable, f"{client.name} must name its binary"


# ---------------------------------------------------------------------------
# The wire shape, as captured from agy 1.2.7
# ---------------------------------------------------------------------------


def feed(parser: _StreamParser, *lines: str) -> list:
    out = []
    for line in lines:
        out.extend(parser.feed(line))
    return out


INIT = (
    '{"event":"init","conversation_id":"116b74bf","init":{"cwd":"C:\\\\tmp",'
    '"tools":["view_file"],"permission_mode":"request-review"}}'
)


def test_text_deltas_accumulate_across_active_and_done():
    """The captured "pong" turn: `"pong"` on ACTIVE, `"\\n"` on DONE.

    The DONE report carries the *tail* of the answer, not a repeat of it, so
    treating it as a duplicate would truncate every reply by its last fragment.
    """
    parser = _StreamParser()
    chunks = feed(
        parser,
        INIT,
        '{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE",'
        '"step_type":"agent_response","text_delta":"pong"}}',
        '{"event":"step_update","step_update":{"step_index":1,"state":"DONE",'
        '"step_type":"agent_response","text_delta":"\\n",'
        '"usage":{"input_tokens":11735,"output_tokens":32,"cache_read_tokens":0}}}',
    )
    deltas = [c.text for c in chunks if c.kind is ChunkKind.TEXT_DELTA]
    assert deltas == ["pong", "\n"]
    assert "".join(deltas) == "pong\n"


def test_the_stored_text_comes_from_the_result_not_the_deltas():
    parser = _StreamParser()
    feed(
        parser,
        INIT,
        '{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE",'
        '"step_type":"agent_response","text_delta":"po"}}',
        '{"event":"result","result":{"status":"SUCCESS","response":"pong\\n",'
        '"usage":{"input_tokens":11735,"output_tokens":32,"cache_read_tokens":0}}}',
    )
    blocks = [c.block for c in parser.finish() if c.kind is ChunkKind.BLOCK]
    text = [b for b in blocks if b.kind is BlockKind.TEXT]
    assert len(text) == 1
    assert text[0].text == "pong\n"


def test_usage_is_not_counted_twice_across_step_reports():
    """Usage arrives on the terminal report only; adding ACTIVE would double it."""
    parser = _StreamParser()
    feed(
        parser,
        INIT,
        '{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE",'
        '"step_type":"agent_response","usage":{"input_tokens":999,"output_tokens":999}}}',
        '{"event":"step_update","step_update":{"step_index":1,"state":"DONE",'
        '"step_type":"agent_response",'
        '"usage":{"input_tokens":11735,"output_tokens":32,"cache_read_tokens":0}}}',
    )
    usage = next(c for c in parser.finish() if c.kind is ChunkKind.USAGE)
    assert usage.input_tokens == 11735
    assert usage.output_tokens == 32


def test_a_resumed_conversations_running_total_is_not_charged_to_one_turn():
    """`result.usage` is a total for the whole conversation, carried across
    processes. Measured against agy 1.2.9: the first turn of a resumed
    conversation reported 62,838 input tokens for a turn of about 13k. The
    turn's own steps say what the turn cost."""
    parser = _StreamParser()
    feed(
        parser,
        '{"event":"step_update","step_update":{"step_index":9,"state":"DONE",'
        '"step_type":"agent_response","usage":{"input_tokens":12900,"output_tokens":97}}}',
        '{"event":"result","result":{"status":"SUCCESS","response":"PELICAN",'
        '"usage":{"input_tokens":62838,"output_tokens":112}}}',
    )
    usage = next(c for c in parser.finish() if c.kind is ChunkKind.USAGE)
    assert (usage.input_tokens, usage.output_tokens) == (12900, 97)


def test_a_turn_with_several_model_calls_is_charged_for_all_of_them():
    """A tool-using turn is several steps, each its own model call."""
    parser = _StreamParser()
    feed(
        parser,
        '{"event":"step_update","step_update":{"step_index":1,"state":"DONE",'
        '"step_type":"agent_response","usage":{"input_tokens":1000,"output_tokens":10}}}',
        '{"event":"step_update","step_update":{"step_index":3,"state":"DONE",'
        '"step_type":"agent_response","usage":{"input_tokens":1200,"output_tokens":20}}}',
        '{"event":"step_update","step_update":{"step_index":3,"state":"DONE",'
        '"step_type":"agent_response","usage":{"input_tokens":1200,"output_tokens":20}}}',
        '{"event":"result","result":{"status":"SUCCESS","response":"done",'
        '"usage":{"input_tokens":99999,"output_tokens":999}}}',
    )
    usage = next(c for c in parser.finish() if c.kind is ChunkKind.USAGE)
    assert (usage.input_tokens, usage.output_tokens) == (2200, 30)


def test_a_turn_is_never_priced_by_this_runtime():
    """`agy` reports tokens and never a cost. Reporting 0.0 would say the turn
    was free, which is a different claim from "unknown"."""
    parser = _StreamParser()
    feed(
        parser,
        INIT,
        '{"event":"result","result":{"status":"SUCCESS","response":"hi",'
        '"usage":{"input_tokens":10,"output_tokens":2}}}',
    )
    usage = next(c for c in parser.finish() if c.kind is ChunkKind.USAGE)
    assert usage.cost is None


# --- the ERROR state the fake never produced -------------------------------


DENIED_TOOL = (
    '{"event":"step_update","step_update":{"step_index":2,"state":"ERROR",'
    '"step_type":"tool","tool_name":"run_command","tool_info":{"name":"run_command",'
    '"parameters":{"CommandLine":"Get-ChildItem"},'
    '"error":{"type":"TOOL_ERROR","message":"user denied permission to run command"}}}}'
)


def test_a_refused_tool_is_captured_rather_than_dropped():
    """The state that only the real binary produced.

    A denied tool reports `state: "ERROR"`, and the turn still ends SUCCESS
    with an empty response - so if the refusal is not captured here, the person
    watches the model decline to act for no stated reason.
    """
    parser = _StreamParser()
    chunks = feed(parser, INIT, DENIED_TOOL)
    results = [c for c in chunks if c.kind is ChunkKind.TOOL_RESULT]
    assert len(results) == 1
    block = results[0].block
    assert block is not None
    assert block.is_error is True
    assert "denied permission" in block.content


def test_a_denial_survives_a_successful_result():
    """Captured verbatim: status SUCCESS, empty response, denied_actions set."""
    parser = _StreamParser()
    chunks = feed(
        parser,
        INIT,
        DENIED_TOOL,
        '{"event":"result","result":{"status":"SUCCESS","response":"",'
        '"usage":{"input_tokens":11747,"output_tokens":212},'
        '"denied_actions":[{"action":"command","display_name":"RunCommand"}]}}',
    )
    notices = [c.message for c in chunks if c.kind is ChunkKind.STATUS]
    assert any("RunCommand" in m for m in notices)
    assert any("Denied" in m for m in notices)


def _done(tool: str, params: str, output: bool = False) -> str:
    """A terminal tool step in agy 1.2.9's real shape. A read that happened
    carries `output`; a refused one, and a successful write, carry neither
    `output` nor `error`."""
    extra = ',"output":"x"' if output else ""
    return (
        '{"event":"step_update","step_update":{"step_index":2,"state":"DONE",'
        f'"step_type":"tool","tool_name":"{tool}","tool_info":{{"name":"{tool}",'
        f'"parameters":{params}{extra}}}}}}}'
    )


def _result(*denied: tuple[str, str]) -> str:
    actions = ",".join(f'{{"action":"{a}","display_name":"{d}"}}' for a, d in denied)
    return f'{{"event":"result","result":{{"status":"SUCCESS","response":"","denied_actions":[{actions}]}}}}'


READ = '{"AbsolutePath":"D:/repo/frontend/README.md"}'
WRITE = '{"TargetFile":"D:\\\\repo\\\\w.txt"}'


def test_a_refused_step_reported_as_done_is_not_stored_as_a_success():
    """Seen in the dashboard: a denied `view_file` rendered with a green check.
    agy ended the step DONE with no error; only `denied_actions` said it was
    refused, and the file's text never reached the conversation."""
    parser = _StreamParser()
    feed(parser, INIT, _done("view_file", READ), _result(("read_file", "ViewFile")))
    [block] = [b for b in parser.blocks if b.kind is BlockKind.TOOL_RESULT]
    assert block.is_error is True
    assert "Refused" in block.content


def test_a_read_that_returned_output_stays_a_success_even_beside_a_denial():
    parser = _StreamParser()
    feed(parser, INIT, _done("view_file", READ, output=True), _result(("read_file", "ViewFile")))
    [block] = [b for b in parser.blocks if b.kind is BlockKind.TOOL_RESULT]
    assert block.is_error is False


def test_a_write_with_no_output_is_a_success_unless_a_write_was_denied():
    """A landed write and a refused one are identical at step level (measured:
    both DONE, no output, no error). The turn's `denied_actions` decides, and
    a denial of some *other* tool must not condemn it."""
    landed = _StreamParser()
    feed(landed, INIT, _done("write_to_file", WRITE), _result(("read_file", "ViewFile")))
    refused = _StreamParser()
    feed(refused, INIT, _done("write_to_file", WRITE), _result(("write_file", "WriteToFile")))

    assert [b.is_error for b in landed.blocks if b.kind is BlockKind.TOOL_RESULT] == [False]
    assert [b.is_error for b in refused.blocks if b.kind is BlockKind.TOOL_RESULT] == [True]


def _say(index: int, state: str, delta: str) -> str:
    return json.dumps(
        {
            "event": "step_update",
            "step_update": {
                "step_index": index,
                "state": state,
                "step_type": "agent_response",
                "text_delta": delta,
            },
        }
    )


def _tool_step(index: int, state: str) -> str:
    info: dict = {"name": "view_file", "parameters": {"AbsolutePath": f"D:/repo/f{index}"}}
    if state == "DONE":
        info["output"] = "x"
    return json.dumps(
        {
            "event": "step_update",
            "step_update": {
                "step_index": index,
                "state": state,
                "step_type": "tool",
                "tool_name": "view_file",
                "tool_info": info,
            },
        }
    )


# The shape of a real agy 1.2.9 turn: narration, a read, narration, a read,
# then the answer - and `result.response` is exactly the fragments joined.
INTERLEAVED = [
    _say(1, "ACTIVE", "Checking the"),
    _say(1, "ACTIVE", " config now."),
    _say(1, "DONE", "\n"),
    _tool_step(2, "ACTIVE"),
    _tool_step(2, "DONE"),
    _say(3, "ACTIVE", "Now the manifest."),
    _say(3, "DONE", "\n"),
    _tool_step(4, "ACTIVE"),
    _tool_step(4, "DONE"),
    _say(5, "ACTIVE", "printWidth is 90."),
    _say(5, "DONE", "\n"),
]


def _stored(parser: _StreamParser) -> list[tuple[str, str]]:
    return [
        (c.block.kind.value, c.block.text or c.block.tool_name or "")
        for c in parser.finish()
        if c.kind is ChunkKind.BLOCK and c.block is not None
    ]


def test_text_and_tool_calls_are_stored_in_the_order_they_happened():
    """Seen in the dashboard: the whole answer was stored first and every tool
    call after it, so at `turn_end` the cards jumped below the answer they led
    to. The live view draws them in order; the stored message must agree."""
    parser = _StreamParser()
    response = "Checking the config now.\nNow the manifest.\nprintWidth is 90.\n"
    feed(
        parser,
        INIT,
        *INTERLEAVED,
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": response}}),
    )
    assert _stored(parser) == [
        ("TEXT", "Checking the config now.\n"),
        ("TOOL_USE", "view_file"),
        ("TOOL_RESULT", "view_file"),
        ("TEXT", "Now the manifest.\n"),
        ("TOOL_USE", "view_file"),
        ("TOOL_RESULT", "view_file"),
        ("TEXT", "printWidth is 90.\n"),
    ]


def test_a_lost_fragment_falls_back_to_the_stated_answer_after_the_tools():
    """`result.response` stays the authority on what was said. If the pieces do
    not add up to it, the pieces are dropped for it - placed after the tool
    calls, where a final answer belongs, never back on top of them."""
    parser = _StreamParser()
    feed(
        parser,
        INIT,
        *INTERLEAVED,
        json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "The whole answer.\n"}}),
    )
    assert _stored(parser) == [
        ("TOOL_USE", "view_file"),
        ("TOOL_RESULT", "view_file"),
        ("TOOL_USE", "view_file"),
        ("TOOL_RESULT", "view_file"),
        ("TEXT", "The whole answer.\n"),
    ]


def test_a_tool_call_is_announced_when_it_starts():
    parser = _StreamParser()
    chunks = feed(
        parser,
        INIT,
        '{"event":"step_update","step_update":{"step_index":2,"state":"ACTIVE",'
        '"step_type":"tool","tool_name":"view_file","tool_info":{"name":"view_file",'
        '"parameters":{"AbsolutePath":"sample.txt"}}}}',
    )
    starts = [c for c in chunks if c.kind is ChunkKind.TOOL_START]
    assert len(starts) == 1
    assert starts[0].block is not None
    assert starts[0].block.tool_name == "view_file"


def test_the_conversation_id_is_reported_under_the_contracts_name():
    """`agy` calls it a conversation id; the engine persists whatever arrives as
    `session_id`. Emitting only the vendor's name would mean the handle was
    never stored, and every turn would re-send the whole thread."""
    parser = _StreamParser()
    chunks = feed(parser, INIT)
    assert chunks[0].meta["session_id"] == "116b74bf"
    usage = next(c for c in parser.finish() if c.kind is ChunkKind.USAGE)
    assert usage.meta["session_id"] == "116b74bf"


@pytest.mark.parametrize(
    "raw",
    ["", "not json", "[]", '{"event":"unheard_of"}', '{"event":"step_update"}'],
)
def test_unparseable_and_unknown_lines_are_ignored(raw):
    """A line we cannot read is a reason to skip that line, never to lose the
    turn around it."""
    assert _StreamParser().feed(raw) == []


# ---------------------------------------------------------------------------
# The invocation
# ---------------------------------------------------------------------------


#: The families a real `agy models` reported, pinned so the suite never shells
#: out to the CLI: the tests must pass on a machine that has never installed it.
#: 3.1 Pro genuinely has no medium, which is the case that matters.
FAMILIES = [
    ("gemini-3.1-pro", "Gemini 3.1 Pro", ("low", "high")),
    ("gemini-3.8-flash", "Gemini 3.8 Flash", ("low", "medium", "high")),
    # A model `agy` serves with no effort dimension at all.
    ("claude-sonnet-4-6", "Claude Sonnet 4.6 (Thinking)", ()),
]


@pytest.fixture(autouse=True)
def offline_catalog(monkeypatch):
    monkeypatch.setattr(
        "pegasus.providers.gemini_cli._families", lambda: list(FAMILIES)
    )


def model(key: str = "gemini-cli/gemini-3.8-flash") -> Model:
    spec = next(s for s in GeminiCliProvider().catalog() if s.key == key)
    return Model(
        id=1,
        key=spec.key,
        provider_id=1,
        display_name=spec.display_name,
        capabilities=spec.capabilities,
        sort_order=spec.sort_order,
        created_at="2026-09-21T00:00:00+00:00",
        updated_at="2026-09-21T00:00:00+00:00",
    )


def user(text: str) -> Message:
    return Message(
        id=1,
        thread_id=1,
        seq=1,
        role=MessageRole.USER,
        content=[ContentBlock(kind=BlockKind.TEXT, text=text)],
        created_at="2026-09-21T00:00:00+00:00",
    )


def test_the_prompt_is_the_value_of_print_and_goes_last():
    """`agy` takes the prompt as --print's value, unlike Claude Code's
    positional argument. argv[:-2] therefore stays printable."""
    from pegasus.providers.base import TurnRequest

    wire = GeminiCliProvider().to_wire(
        TurnRequest(model=model(), history=[user("hello")])
    )
    argv = wire["argv"]
    assert argv[-2] == "--print"
    assert argv[-1] == wire["prompt"]
    assert "hello" in wire["prompt"]
    assert "--print" not in argv[:-2]


def sent_model(key: str, effort: str | None) -> str:
    from pegasus.providers.base import TurnRequest

    wire = GeminiCliProvider().to_wire(
        TurnRequest(model=model(key), history=[user("hi")], effort=effort)
    )
    argv = wire["argv"]
    assert "--model" in argv
    return argv[argv.index("--model") + 1]


# --- model and effort are separate choices, rejoined only on the wire --------


def test_one_entry_per_model_not_per_model_and_effort():
    """The picker listed the same four models three times over before this.

    `agy` names its models `<family>-<effort>`, but effort is its own control in
    the CLI (`/effort`), so it has to be one here too.
    """
    specs = GeminiCliProvider().catalog()
    keys = [s.key for s in specs]
    assert keys == [
        "gemini-cli/gemini-3.1-pro",
        "gemini-cli/gemini-3.8-flash",
        "gemini-cli/claude-sonnet-4-6",
    ]
    assert not any(
        k.endswith(("gemini-3.8-flash-low", "gemini-3.8-flash-high")) for k in keys
    ), "effort must not be part of an effort-bearing model's key"


def test_only_the_levels_a_model_actually_supports_are_offered():
    """3.1 Pro has no medium. Offering one is a control wired to a rejection."""
    specs = {s.key: s for s in GeminiCliProvider().catalog()}
    assert specs["gemini-cli/gemini-3.1-pro"].capabilities["effort_levels"] == [
        "low",
        "high",
    ]
    assert specs["gemini-cli/gemini-3.8-flash"].capabilities["effort_levels"] == [
        "low",
        "medium",
        "high",
    ]


def test_a_model_without_efforts_declares_none_so_no_control_is_drawn():
    """An effort control with nothing to choose between is a control that
    cannot act - the composer draws it only when levels are declared."""
    spec = next(
        s for s in GeminiCliProvider().catalog() if s.key == "gemini-cli/claude-sonnet-4-6"
    )
    assert "effort_levels" not in spec.capabilities
    assert spec.display_name == "Claude Sonnet 4.6 (Thinking)"


def test_an_effortless_model_is_sent_by_its_whole_id_whatever_effort_is_set():
    """The composer may still hold an effort from the previously selected
    model; it must not be appended to an id that has no effort dimension."""
    for effort in ("low", "medium", "high", None):
        assert sent_model("gemini-cli/claude-sonnet-4-6", effort) == "claude-sonnet-4-6"


def test_model_and_effort_are_recombined_into_the_id_agy_wants():
    assert sent_model("gemini-cli/gemini-3.8-flash", "high") == "gemini-3.8-flash-high"
    assert sent_model("gemini-cli/gemini-3.8-flash", "low") == "gemini-3.8-flash-low"
    assert sent_model("gemini-cli/gemini-3.1-pro", "high") == "gemini-3.1-pro-high"


def test_changing_effort_keeps_the_model():
    """The whole point of the split: low and high are the same model."""
    low = sent_model("gemini-cli/gemini-3.8-flash", "low")
    high = sent_model("gemini-cli/gemini-3.8-flash", "high")
    assert low.rsplit("-", 1)[0] == high.rsplit("-", 1)[0] == "gemini-3.8-flash"


def test_an_unsupported_effort_falls_back_within_the_model_not_to_a_fixed_word():
    """Asking 3.1 Pro for medium must not send `gemini-3.1-pro-medium`, which
    does not exist - and must not silently switch to a Flash model either."""
    sent = sent_model("gemini-cli/gemini-3.1-pro", "medium")
    assert sent in ("gemini-3.1-pro-low", "gemini-3.1-pro-high")
    assert sent.startswith("gemini-3.1-pro")


def test_no_effort_still_produces_a_valid_id():
    assert sent_model("gemini-cli/gemini-3.8-flash", None) == "gemini-3.8-flash-medium"
    assert sent_model("gemini-cli/gemini-3.1-pro", None) == "gemini-3.1-pro-low"


def test_a_session_is_resumed_only_within_the_same_runtime():
    """A conversation id describes a session that never saw the turns another
    model answered in between."""
    from pegasus.providers.base import TurnRequest

    provider = GeminiCliProvider()
    same = provider.to_wire(
        TurnRequest(
            model=model(),
            history=[user("hi")],
            options={"session_id": "abc", "same_runtime": True},
        )
    )
    assert same["resumed"] is True
    assert "--conversation" in same["argv"]

    switched = provider.to_wire(
        TurnRequest(
            model=model(),
            history=[user("hi")],
            options={"session_id": "abc", "same_runtime": False},
        )
    )
    assert switched["resumed"] is False
    assert "--conversation" not in switched["argv"]


def test_permissions_are_never_skipped():
    """`--dangerously-skip-permissions` would remove the CLI's own boundary and
    put nothing in its place - there is no PEGASUS hook on this path."""
    from pegasus.providers.base import TurnRequest

    wire = GeminiCliProvider().to_wire(
        TurnRequest(
            model=model(),
            history=[user("hi")],
            # The engine hands every runtime provider Claude Code's hook blob;
            # this one has no use for it and must not act on it.
            options={"settings": {"hooks": {"PreToolUse": []}}},
        )
    )
    assert "--dangerously-skip-permissions" not in wire["argv"]
    assert "--permission-mode" not in wire["argv"]


# ---------------------------------------------------------------------------
# The write boundary is advisory here, and says so
# ---------------------------------------------------------------------------

POLICY = "## What you may change\n\nYou may edit these paths, and only these:\n\n- notes/**"


def test_the_gemini_cli_path_is_advisory_and_claude_code_is_hooked():
    """Nothing PEGASUS controls judges a write on this path: agy's own headless
    rule refuses by location (all but %TEMP%), never by PEGASUS's grants, and
    `--mode plan` changes none of it. Only Claude Code's hook makes a CLI
    provider enforced."""
    assert GeminiCliProvider.write_boundary is WriteBoundary.ADVISORY
    assert ClaudeCodeProvider.write_boundary is WriteBoundary.HOOK
    assert CliModelClient.write_boundary is WriteBoundary.ADVISORY
    assert AnthropicClient.write_boundary is WriteBoundary.GATEWAY


REPO = r"D:\Projects\Example Frontend"


def test_the_repository_is_named_to_agy_on_every_spawn():
    """agy ignores the process cwd: measured against 1.2.9, every read of the
    repository was soft-denied from a D: cwd *and* a C: one, while its own
    scratch folder read fine. `--add-dir` is the only thing that made the
    repository readable, so it must reach a fresh turn, a resumed one and the
    long-lived process alike - a resumed conversation that never had it gains it."""
    from pegasus.providers.base import TurnRequest

    provider = GeminiCliProvider()
    fresh = TurnRequest(model=model(), history=[user("hi")], options={"read_roots": [REPO]})
    resumed = TurnRequest(
        model=model(),
        history=[user("hi")],
        options={"read_roots": [REPO], "session_id": "abc", "same_runtime": True},
    )
    for argv in (
        provider.to_wire(fresh)["argv"],
        provider.to_wire(resumed)["argv"],
        provider.session_argv(fresh, None),
        provider.session_argv(fresh, "abc"),
    ):
        assert argv.count("--add-dir") == 1
        assert argv[argv.index("--add-dir") + 1] == REPO
        # The prompt is still the value of --print, and still last.
        assert argv[-2] == "--print"


def test_nothing_is_named_when_the_engine_grants_no_reads():
    """Under `strict_reads` the engine sends no root, and the provider invents
    none - a cwd is not a grant, and neither is the repository by default here."""
    from pegasus.providers.base import TurnRequest

    request = TurnRequest(model=model(), history=[user("hi")], options={"cwd": REPO})
    assert "--add-dir" not in GeminiCliProvider().to_wire(request)["argv"]
    assert "--add-dir" not in GeminiCliProvider().session_argv(request, None)


def test_skipping_permissions_is_only_ever_an_explicit_opt_in():
    """Without the flag agy refuses every write outside %TEMP%; with it nothing
    refuses one anywhere. A grant, a mode or a write policy must never imply it -
    only the engine's `skip_permissions` option, which a person set."""
    from pegasus.providers.base import TurnRequest

    provider = GeminiCliProvider()
    flag = "--dangerously-skip-permissions"
    granted = TurnRequest(
        model=model(),
        history=[user("hi")],
        options={"read_roots": [REPO], "write_policy": POLICY},
    )
    assert flag not in provider.to_wire(granted)["argv"]
    assert flag not in provider.session_argv(granted, None)

    opted_in = TurnRequest(model=model(), history=[user("hi")], options={"skip_permissions": True})
    assert flag in provider.to_wire(opted_in)["argv"]
    assert flag in provider.session_argv(opted_in, None)
    # A process started without it must restart to gain it.
    assert provider.session_key(granted) != provider.session_key(opted_in)


def test_no_mode_flag_is_passed_as_if_it_were_a_boundary():
    """`--mode plan` was tested as a candidate boundary and blocks nothing."""
    from pegasus.providers.base import TurnRequest

    wire = GeminiCliProvider().to_wire(
        TurnRequest(model=model(), history=[user("hi")], options={"write_policy": POLICY})
    )
    assert "--mode" not in wire["argv"]


def test_a_resumed_turn_restates_the_current_write_policy():
    """A resumed turn is sent only the newest message, so without this a grant or
    revocation made mid-conversation never reached the model - and here the
    instruction is the only thing between it and the file."""
    from pegasus.providers.base import TurnRequest

    wire = GeminiCliProvider().to_wire(
        TurnRequest(
            model=model(),
            history=[user("edit the notes")],
            options={"session_id": "abc", "same_runtime": True, "write_policy": POLICY},
        )
    )
    assert wire["resumed"] is True
    assert wire["prompt"] == f"{POLICY}\n\n[user]\nedit the notes"
    assert wire["argv"][-1] == wire["prompt"]


def test_a_fresh_turn_carries_the_policy_once():
    """A fresh session already gets the whole packet, write boundary included."""
    from pegasus.providers.base import TurnRequest

    wire = GeminiCliProvider().to_wire(
        TurnRequest(
            model=model(),
            history=[user("edit the notes")],
            system=f"You are working in target.\n\n{POLICY}",
            options={"write_policy": POLICY},
        )
    )
    assert wire["resumed"] is False
    assert wire["prompt"].count(POLICY) == 1


def test_a_packet_built_for_another_model_is_overruled_by_the_true_policy():
    """A switch between the socket building the packet and the engine resolving
    the model can hand Gemini a packet worded for an enforced model."""
    from pegasus.providers.base import TurnRequest

    stale = "## What you may change\n\nAn edit outside them is refused by PEGASUS, not by you"
    wire = GeminiCliProvider().to_wire(
        TurnRequest(model=model(), history=[user("edit")], system=stale, options={"write_policy": POLICY})
    )
    assert wire["prompt"].endswith(POLICY)


def test_the_policy_leads_even_without_a_packet():
    from pegasus.providers.base import TurnRequest

    wire = GeminiCliProvider().to_wire(
        TurnRequest(model=model(), history=[user("edit the notes")], options={"write_policy": POLICY})
    )
    assert wire["prompt"] == f"{POLICY}\n\n[user]\nedit the notes"


#: `agy models` on CLI 1.2.7, captured verbatim - every shape in one list.
AGY_MODELS = [
    ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
    ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low)"),
    ("gemini-3.1-pro-high", "Gemini 3.1 Pro (High)"),
    ("gemini-3.1-pro-low", "Gemini 3.1 Pro (Low)"),
    ("claude-sonnet-4-6", "Claude Sonnet 4.6 (Thinking)"),
    ("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking)"),
    ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"),
]


def grouped():
    from pegasus.providers.gemini_cli import _group

    return {entry[0]: entry for entry in _group(AGY_MODELS)}


def test_effort_bearing_families_collapse_into_one_model():
    by_id = grouped()
    assert by_id["gemini-3.1-pro"][2] == ("low", "high")
    assert by_id["gemini-3.8-flash"][2] == ("low", "medium", "high")
    # The effort is no longer part of the name.
    assert by_id["gemini-3.8-flash"][1] == "Gemini 3.8 Flash"


def test_every_model_the_cli_serves_is_offered_not_only_gemini():
    """`agy` also fronts Claude and GPT-OSS. Withholding them made them
    unreachable through the only provider here that needs no API key."""
    by_id = grouped()
    assert "claude-sonnet-4-6" in by_id
    assert "claude-opus-4-6-thinking" in by_id
    assert "gpt-oss-120b-medium" in by_id


def test_a_model_with_no_effort_suffix_keeps_its_whole_id():
    by_id = grouped()
    assert by_id["claude-sonnet-4-6"][2] == ()
    # "-thinking" only looks like an effort suffix.
    assert by_id["claude-opus-4-6-thinking"][2] == ()
    assert by_id["claude-opus-4-6-thinking"][1] == "Claude Opus 4.6 (Thinking)"


def test_a_stem_with_one_level_is_a_model_not_a_family():
    """`gpt-oss-120b-medium` splits cleanly, but "medium" is the only level on
    offer. Treating it as a family would draw a one-option effort control and,
    far worse, alias it to `gpt-oss-120b` - an id the CLI does not have."""
    by_id = grouped()
    assert "gpt-oss-120b" not in by_id, "aliased to an id agy does not serve"
    assert by_id["gpt-oss-120b-medium"][2] == ()
    assert by_id["gpt-oss-120b-medium"][1] == "GPT-OSS 120B (Medium)"


def test_gemini_is_listed_first():
    """This provider is reached as the Gemini CLI; the rest follow."""
    from pegasus.providers.gemini_cli import _group

    ids = [entry[0] for entry in _group(AGY_MODELS)]
    gemini = [i for i, x in enumerate(ids) if x.startswith("gemini-")]
    others = [i for i, x in enumerate(ids) if not x.startswith("gemini-")]
    assert max(gemini) < min(others)


def test_every_model_declares_itself_a_runtime():
    """Without this the engine loops on TOOL_USE blocks that are a record of
    work already done - the failure that once produced one answer twelve times."""
    for spec in GeminiCliProvider().catalog():
        assert spec.capabilities["runtime"] == "gemini_cli"
