"""Google and OpenAI: the translations that differ most from PEGASUS's format.

The conformance suite in `test_providers.py` already runs over these two and
proves the shared rules hold. What is tested here is the opposite - the places
where each vendor's shape genuinely diverges, because those are what a neutral
format is for and what would silently break if somebody "simplified" the
translation later.
"""

from __future__ import annotations

import json

from pegasus.enums import BlockKind, MessageRole
from pegasus.models import ContentBlock, Message, Model
from pegasus.providers.base import TurnRequest
from pegasus.providers.google import GoogleClient
from pegasus.providers.openai import OpenAIClient

TOOLS = [
    {
        "name": "read_file",
        "description": "Read a file.",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }
]


def model(key: str, **caps) -> Model:
    return Model(
        id=1, key=key, provider_id=1, display_name=key, max_output=8000,
        capabilities=caps, created_at="2026-09-11T00:00:00+00:00",
        updated_at="2026-09-11T00:00:00+00:00",
    )


def msg(seq: int, role: MessageRole, blocks: list[ContentBlock], model_key: str | None = None):
    return Message(
        id=seq, thread_id=1, seq=seq, role=role, content=blocks, model_key=model_key,
        created_at="2026-09-11T00:00:00+00:00",
    )


def text(s: str) -> ContentBlock:
    return ContentBlock(kind=BlockKind.TEXT, text=s)


#: One conversation that exercises every divergence at once: a system turn, a
#: tool call, and a tool result.
CONVERSATION = [
    msg(1, MessageRole.USER, [text("read the file")]),
    msg(
        2,
        MessageRole.ASSISTANT,
        [
            ContentBlock(
                kind=BlockKind.TOOL_USE, tool_id="call_1", tool_name="read_file",
                tool_input={"path": "a.py"},
            )
        ],
        model_key="m",
    ),
    msg(
        3,
        MessageRole.USER,
        [ContentBlock(kind=BlockKind.TOOL_RESULT, tool_id="call_1",
                      tool_name="read_file", content="x = 1")],
    ),
    msg(4, MessageRole.SYSTEM, [text("be terse")]),
    msg(5, MessageRole.USER, [text("what does it do?")]),
]


# ---------------------------------------------------------------------------
# Google
# ---------------------------------------------------------------------------


def test_google_calls_the_assistant_role_model():
    """Gemini has no "assistant". A conversation stored with ASSISTANT has to
    arrive as `model`, or the model reads its own prior turns as the user's."""
    body = GoogleClient().to_wire(
        TurnRequest(model=model("gemini-3-pro"), history=CONVERSATION)
    )
    assert [c["role"] for c in body["contents"]] == ["user", "model", "user", "user"]


def test_google_collects_system_turns_into_one_instruction():
    """Gemini takes a single system instruction for the request rather than a
    turn in the transcript. Dropping the operator message would be the easy bug;
    collecting it is the correct one."""
    body = GoogleClient().to_wire(
        TurnRequest(model=model("gemini-3-pro"), history=CONVERSATION, system="global rule")
    )
    instruction = body["config"]["systemInstruction"]

    assert "global rule" in instruction
    assert "be terse" in instruction
    # ...and it is not left sitting in the transcript as a turn.
    assert all("be terse" not in json.dumps(c) for c in body["contents"])


def test_google_renames_the_tool_schema_key():
    """PEGASUS's neutral spec says `input_schema`; Gemini wants `parameters`.
    Renamed in the provider, never upstream."""
    body = GoogleClient().to_wire(
        TurnRequest(model=model("gemini-3-pro"), history=CONVERSATION, tools=TOOLS)
    )
    declaration = body["config"]["tools"][0]["functionDeclarations"][0]

    assert declaration["name"] == "read_file"
    assert "parameters" in declaration
    assert "input_schema" not in declaration


def test_google_carries_tool_traffic_as_parts():
    body = GoogleClient().to_wire(
        TurnRequest(model=model("gemini-3-pro"), history=CONVERSATION)
    )
    flat = json.dumps(body)

    assert "functionCall" in flat
    assert "functionResponse" in flat


# ---------------------------------------------------------------------------
# OpenAI
# ---------------------------------------------------------------------------


def test_openai_splits_tool_results_into_their_own_messages():
    """The largest divergence. A tool result is a `role: "tool"` message, not a
    block inside a user turn - so one normalized message becomes one wire
    message per result."""
    body = OpenAIClient().to_wire(
        TurnRequest(model=model("gpt-5.1"), history=CONVERSATION)
    )
    roles = [m["role"] for m in body["messages"]]

    assert roles == ["user", "assistant", "tool", "system", "user"]
    tool_message = next(m for m in body["messages"] if m["role"] == "tool")
    assert tool_message["tool_call_id"] == "call_1"
    assert tool_message["content"] == "x = 1"


def test_openai_sends_tool_arguments_as_a_json_string():
    """A dict here is rejected. This is the kind of detail that only shows up
    against the real API, so it is pinned in a test instead."""
    body = OpenAIClient().to_wire(
        TurnRequest(model=model("gpt-5.1"), history=CONVERSATION)
    )
    call = next(m for m in body["messages"] if m.get("tool_calls"))["tool_calls"][0]

    assert isinstance(call["function"]["arguments"], str)
    assert json.loads(call["function"]["arguments"]) == {"path": "a.py"}


def test_openai_three_results_become_three_messages():
    history = [
        msg(
            1,
            MessageRole.USER,
            [
                ContentBlock(kind=BlockKind.TOOL_RESULT, tool_id=f"c{i}", content=str(i))
                for i in range(3)
            ],
        )
    ]
    body = OpenAIClient().to_wire(TurnRequest(model=model("gpt-5.1"), history=history))

    assert [m["role"] for m in body["messages"]] == ["tool", "tool", "tool"]


def test_openai_uses_the_newer_token_parameter():
    """`max_tokens` is rejected by the reasoning models; the replacement is
    `max_completion_tokens`."""
    body = OpenAIClient().to_wire(
        TurnRequest(model=model("gpt-5.1"), history=CONVERSATION, max_tokens=99_999)
    )

    assert "max_tokens" not in body
    assert body["max_completion_tokens"] == 8000  # clamped to the model ceiling


def test_openai_never_claims_to_show_reasoning():
    """The reasoning models think, bill for it, and do not return it. Declaring
    `reasoning_visible: False` stops anything downstream offering to display
    what cannot be shown - which would be fabricated reasoning."""
    for spec in OpenAIClient().catalog():
        assert spec.capabilities["reasoning"] is True
        assert spec.capabilities["reasoning_visible"] is False


def test_openai_survives_truncated_tool_arguments():
    """Arguments arrive as fragments. A stream cut mid-call leaves them
    unparseable, and failing the whole turn over one malformed call is worse
    than reporting an empty argument set."""
    from pegasus.providers.openai import _loads

    assert _loads('{"path": "a.py"}') == {"path": "a.py"}
    assert _loads('{"path": "a.p') == {}
    assert _loads("") == {}
    assert _loads("[1, 2]") == {}


# ---------------------------------------------------------------------------
# The shared rule, checked per provider on a realistic conversation
# ---------------------------------------------------------------------------


def test_neither_provider_replays_another_models_thinking():
    history = [
        msg(
            1,
            MessageRole.ASSISTANT,
            [
                ContentBlock(kind=BlockKind.THINKING, text="private-reasoning",
                             meta={"signature": "sig"}),
                text("the answer"),
            ],
            model_key="claude-opus-5",
        ),
        msg(2, MessageRole.USER, [text("go on")]),
    ]

    google = json.dumps(GoogleClient().to_wire(
        TurnRequest(model=model("gemini-3-pro"), history=history)))
    openai = json.dumps(OpenAIClient().to_wire(
        TurnRequest(model=model("gpt-5.1"), history=history)))

    assert "private-reasoning" not in google
    assert "private-reasoning" not in openai
    # ...and the answer itself still crosses.
    assert "the answer" in google
    assert "the answer" in openai
