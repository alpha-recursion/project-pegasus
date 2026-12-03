"""The provider boundary, and the rule model switching rests on.

`replayable()` is the most important function in the conversation layer: it
decides what a *different* model is allowed to see of a conversation another
model produced. Getting it wrong is not a visible crash - it is a 400 from one
provider, silently ignored content on another, and a conversation that
mysteriously loses its thread. So it is tested here in its own right, not
through a provider.

No test in this module contacts a provider. A real call is a paid, non-
deterministic integration test and belongs in a separate run; what must be
deterministic is the translation, which is where the bugs live.
"""

from __future__ import annotations

import pytest

from pegasus.enums import BlockKind, MessageRole
from pegasus.models import ContentBlock, Message, Model
from pegasus.providers import ProviderUnavailable, client_for, registered
from pegasus.providers.anthropic import (
    CAP_MID_SYSTEM,
    CAP_REASONING,
    REASONING_ADAPTIVE,
    REASONING_BUDGET,
    AnthropicClient,
)
from pegasus.providers.base import ModelClient, TurnRequest


def message(
    seq: int,
    role: MessageRole,
    blocks: list[ContentBlock],
    model_key: str | None = None,
) -> Message:
    return Message(
        id=seq,
        thread_id=1,
        seq=seq,
        role=role,
        content=blocks,
        model_key=model_key,
        created_at="2026-09-11T00:00:00+00:00",
    )


def model(key: str, **caps) -> Model:
    return Model(
        id=1,
        key=key,
        provider_id=1,
        display_name=key,
        max_output=64_000,
        capabilities=caps,
        created_at="2026-09-11T00:00:00+00:00",
        updated_at="2026-09-11T00:00:00+00:00",
    )


# ---------------------------------------------------------------------------
# replayable(): the cross-model rule
# ---------------------------------------------------------------------------


def test_thinking_reaches_the_model_that_produced_it():
    history = [
        message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="q")]),
        message(
            2,
            MessageRole.ASSISTANT,
            [
                ContentBlock(kind=BlockKind.THINKING, text="reasoning"),
                ContentBlock(kind=BlockKind.TEXT, text="a"),
            ],
            model_key="claude-opus-5",
        ),
    ]

    kept = ModelClient.replayable(history, "claude-opus-5")

    assert [b.kind for b in kept[1].content] == [BlockKind.THINKING, BlockKind.TEXT]


def test_thinking_is_dropped_for_a_different_model():
    """The switch itself. Thinking blocks carry signatures valid only for their
    own model; replaying them elsewhere is ignored at best and a 400 at worst."""
    history = [
        message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="q")]),
        message(
            2,
            MessageRole.ASSISTANT,
            [
                ContentBlock(kind=BlockKind.THINKING, text="reasoning"),
                ContentBlock(kind=BlockKind.TEXT, text="a"),
            ],
            model_key="claude-opus-5",
        ),
    ]

    kept = ModelClient.replayable(history, "gemini-3-pro")

    assert [b.kind for b in kept[1].content] == [BlockKind.TEXT]
    assert kept[1].text == "a"


def test_the_stored_transcript_is_never_mutated():
    """Dropping happens at serialization time, so switching *back* restores what
    the original model wrote. A store that dropped on write would make the
    switch lossy in one direction and silently so."""
    original = message(
        1,
        MessageRole.ASSISTANT,
        [
            ContentBlock(kind=BlockKind.THINKING, text="reasoning"),
            ContentBlock(kind=BlockKind.TEXT, text="a"),
        ],
        model_key="claude-opus-5",
    )
    history = [original]

    ModelClient.replayable(history, "gemini-3-pro")

    assert [b.kind for b in original.content] == [BlockKind.THINKING, BlockKind.TEXT]
    # ...and asking again for the original model still gets everything.
    back = ModelClient.replayable(history, "claude-opus-5")
    assert [b.kind for b in back[0].content] == [BlockKind.THINKING, BlockKind.TEXT]


def test_an_assistant_turn_that_was_only_thinking_is_omitted_entirely():
    """Dropping its thinking leaves an empty assistant message, which every
    supported provider rejects with a 400. The turn has nothing to say to a
    different model, so it does not go."""
    history = [
        message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="q")]),
        message(
            2,
            MessageRole.ASSISTANT,
            [ContentBlock(kind=BlockKind.THINKING, text="just reasoning")],
            model_key="claude-opus-5",
        ),
        message(3, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="still there?")]),
    ]

    kept = ModelClient.replayable(history, "gemini-3-pro")

    assert [m.seq for m in kept] == [1, 3]


def test_an_empty_user_turn_is_kept():
    """Dropping what a person typed would be a different bug. A user message
    carries no model-bound blocks, so it is never the one at risk - this guards
    the emptiness check from over-reaching."""
    history = [message(1, MessageRole.USER, [])]

    assert len(ModelClient.replayable(history, "any-model")) == 1


def test_tool_traffic_survives_a_switch():
    """Tool calls are not model-bound. A conversation where one model read a
    file and a second explains it is the ordinary case, not an edge case."""
    history = [
        message(
            1,
            MessageRole.ASSISTANT,
            [
                ContentBlock(
                    kind=BlockKind.TOOL_USE,
                    tool_id="t1",
                    tool_name="read_file",
                    tool_input={"path": "a.py"},
                )
            ],
            model_key="claude-opus-5",
        ),
        message(
            2,
            MessageRole.USER,
            [ContentBlock(kind=BlockKind.TOOL_RESULT, tool_id="t1", content="x = 1")],
        ),
    ]

    kept = ModelClient.replayable(history, "gpt-5")

    assert [b.kind for b in kept[0].content] == [BlockKind.TOOL_USE]
    assert [b.kind for b in kept[1].content] == [BlockKind.TOOL_RESULT]
    assert ModelClient.has_tool_traffic(kept) is True


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def test_a_missing_credential_is_reported_not_raised(monkeypatch):
    """The model picker shows every provider and says which are ready. A
    dropdown that hid unavailable ones would leave somebody wondering where
    their provider went."""
    for name in AnthropicClient.credential_env:
        monkeypatch.delenv(name, raising=False)

    assert AnthropicClient.available() is False
    reason = AnthropicClient.unavailable_reason()
    assert "ANTHROPIC_API_KEY" in reason


def test_a_present_credential_makes_it_available(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    assert AnthropicClient.available() is True
    assert AnthropicClient.unavailable_reason() is None


def test_an_unknown_provider_names_what_is_known():
    with pytest.raises(ProviderUnavailable) as exc:
        client_for("nope")
    assert "anthropic" in str(exc.value)


def test_the_provider_name_matches_what_a_transcript_stores():
    """`message.provider` is written from this. Changing it orphans history,
    which is why it is not a display string."""
    assert AnthropicClient.name == "anthropic"
    assert "anthropic" in registered()


# ---------------------------------------------------------------------------
# Anthropic translation
# ---------------------------------------------------------------------------


def test_adaptive_models_get_no_token_budget():
    """A token budget is rejected with a 400 on the current generation. This is
    the single most likely thing to be carried over from older code."""
    request = TurnRequest(
        model=model("claude-opus-5", **{CAP_REASONING: REASONING_ADAPTIVE}),
        history=[message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="hi")])],
    )

    body = AnthropicClient().to_wire(request)

    assert body["thinking"] == {"type": "adaptive"}
    assert "budget_tokens" not in body["thinking"]


def test_showing_reasoning_is_opt_in():
    """Left at the default the blocks stream with empty text, which reads as a
    long pause rather than as reasoning."""
    m = model("claude-opus-5", **{CAP_REASONING: REASONING_ADAPTIVE})
    user = [message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="hi")])]

    quiet = AnthropicClient().to_wire(TurnRequest(model=m, history=user))
    shown = AnthropicClient().to_wire(
        TurnRequest(model=m, history=user, show_thinking=True)
    )

    assert "display" not in quiet["thinking"]
    assert shown["thinking"]["display"] == "summarized"


def test_budget_style_models_get_a_budget_below_max_tokens():
    """The older shape, still required by some models and rejected by the newer
    ones. A budget at or above max_tokens is an error."""
    request = TurnRequest(
        model=model("claude-haiku-4-5", **{CAP_REASONING: REASONING_BUDGET}),
        history=[message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="hi")])],
        show_thinking=True,
        max_tokens=16_000,
    )

    body = AnthropicClient().to_wire(request)

    assert body["thinking"]["type"] == "enabled"
    assert body["thinking"]["budget_tokens"] < body["max_tokens"]


def test_a_system_turn_folds_forward_when_the_model_cannot_take_one():
    """An operator instruction must not be dropped because the target model has
    no mid-conversation system role. It folds into the next user turn instead."""
    history = [
        message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="first")]),
        message(2, MessageRole.SYSTEM, [ContentBlock(kind=BlockKind.TEXT, text="be terse")]),
        message(3, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="second")]),
    ]
    request = TurnRequest(
        model=model("claude-sonnet-5", **{CAP_MID_SYSTEM: False}), history=history
    )

    body = AnthropicClient().to_wire(request)

    assert [m["role"] for m in body["messages"]] == ["user", "user"]
    assert "be terse" in body["messages"][1]["content"][0]["text"]


def test_a_system_turn_stays_a_system_turn_where_it_is_supported():
    history = [
        message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="first")]),
        message(2, MessageRole.SYSTEM, [ContentBlock(kind=BlockKind.TEXT, text="be terse")]),
    ]
    request = TurnRequest(
        model=model("claude-opus-5", **{CAP_MID_SYSTEM: True}), history=history
    )

    body = AnthropicClient().to_wire(request)

    assert [m["role"] for m in body["messages"]] == ["user", "system"]


def test_max_tokens_never_exceeds_the_model_ceiling():
    request = TurnRequest(
        model=model("claude-haiku-4-5"),
        history=[message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="hi")])],
        max_tokens=1_000_000,
    )

    assert AnthropicClient().to_wire(request)["max_tokens"] == 64_000


def test_a_code_block_is_sent_as_fenced_text():
    """Anthropic has no code block type. Fencing is the faithful rendering, and
    it round-trips back as TEXT - which is honest about what was sent."""
    request = TurnRequest(
        model=model("claude-opus-5"),
        history=[
            message(
                1,
                MessageRole.USER,
                [ContentBlock(kind=BlockKind.CODE, text="x = 1", language="python")],
            )
        ],
    )

    body = AnthropicClient().to_wire(request)
    text = body["messages"][0]["content"][0]["text"]

    assert text.startswith("```python")
    assert "x = 1" in text


def test_an_unsignable_thinking_block_is_dropped_rather_than_sent_invalid():
    """A thinking block with no signature would be rejected. Losing the block
    costs the reasoning; sending it costs the turn."""
    request = TurnRequest(
        model=model("claude-opus-5"),
        history=[
            message(
                1,
                MessageRole.ASSISTANT,
                [
                    ContentBlock(kind=BlockKind.THINKING, text="no signature"),
                    ContentBlock(kind=BlockKind.TEXT, text="answer"),
                ],
                model_key="claude-opus-5",
            )
        ],
    )

    body = AnthropicClient().to_wire(request)

    assert [b["type"] for b in body["messages"][0]["content"]] == ["text"]


def test_tool_blocks_translate_to_the_wire_shape():
    request = TurnRequest(
        model=model("claude-opus-5"),
        history=[
            message(
                1,
                MessageRole.ASSISTANT,
                [
                    ContentBlock(
                        kind=BlockKind.TOOL_USE,
                        tool_id="t1",
                        tool_name="read_file",
                        tool_input={"path": "a.py"},
                    )
                ],
                model_key="claude-opus-5",
            ),
            message(
                2,
                MessageRole.USER,
                [ContentBlock(kind=BlockKind.TOOL_RESULT, tool_id="t1", content="x = 1")],
            ),
        ],
    )

    body = AnthropicClient().to_wire(request)

    call = body["messages"][0]["content"][0]
    assert (call["type"], call["id"], call["name"]) == ("tool_use", "t1", "read_file")
    result = body["messages"][1]["content"][0]
    assert (result["type"], result["tool_use_id"]) == ("tool_result", "t1")


def test_the_catalog_prices_in_dollars_per_million_tokens():
    """The registry stores what providers publish. Storing per-token would make
    every row a float with six leading zeros and every check a hand conversion."""
    catalog = {spec.key: spec for spec in AnthropicClient().catalog()}

    assert catalog["claude-opus-5"].input_price == 5.0
    assert catalog["claude-opus-5"].output_price == 25.0
    assert catalog["claude-opus-5"].context_window == 1_000_000


def test_every_catalog_entry_declares_a_reasoning_style():
    """`to_wire` branches on it, and a missing style silently means "no
    thinking" - which would look like a model that had quietly got worse."""
    for spec in AnthropicClient().catalog():
        assert spec.capabilities.get(CAP_REASONING) in {
            REASONING_ADAPTIVE,
            REASONING_BUDGET,
        }, spec.key


# ---------------------------------------------------------------------------
# Conformance: rules every provider must obey
#
# `replayable()` is concrete in the base class, but calling it is each client's
# responsibility - a provider that reads `request.history` directly would send
# another model's thinking and nothing would say so until a 400 arrived from a
# vendor in production. These tests run over every *registered* client, so a
# provider added later is bound by them without anybody remembering to opt in.
# ---------------------------------------------------------------------------


@pytest.fixture(params=sorted(registered()))
def any_client(request) -> ModelClient:
    return registered()[request.param]()


def test_every_provider_says_what_holds_its_writes(any_client):
    """A runtime runs its own tools, so it is enforced only if it installs a hook;
    an API model's calls all pass through the gateway. A provider added later
    inherits the honest default rather than a claim nobody checked."""
    from pegasus.providers import CliModelClient, WriteBoundary

    boundary = type(any_client).write_boundary
    if isinstance(any_client, CliModelClient):
        assert boundary in {WriteBoundary.HOOK, WriteBoundary.ADVISORY}
    else:
        assert boundary is WriteBoundary.GATEWAY


def test_no_provider_replays_another_models_thinking(any_client):
    """The one rule that must hold for every provider, checked on the serialized
    body rather than on intent."""
    history = [
        message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="q")]),
        message(
            2,
            MessageRole.ASSISTANT,
            [
                ContentBlock(
                    kind=BlockKind.THINKING, text="secret", meta={"signature": "sig"}
                ),
                ContentBlock(kind=BlockKind.TEXT, text="a"),
            ],
            model_key="some-other-model",
        ),
        message(3, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="q2")]),
    ]
    spec = any_client.catalog()[0]
    target = model(spec.key, **spec.capabilities)

    body = any_client.to_wire(TurnRequest(model=target, history=history))

    assert "secret" not in _flatten(body), (
        f"{any_client.name} replayed another model's thinking"
    )


def test_every_provider_carries_the_conversation_into_its_request(any_client):
    """A turn that serializes to nothing cannot be answered.

    Asserted on the *content* rather than on a key shape, because the two kinds
    of provider legitimately differ: an API provider builds `messages`, a
    runtime provider builds an argv and a prompt. What both must do is carry
    what the person said.
    """
    history = [
        message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="unmistakable-marker")])
    ]
    spec = any_client.catalog()[0]
    body = any_client.to_wire(
        TurnRequest(model=model(spec.key, **spec.capabilities), history=history)
    )

    assert body, f"{any_client.name} produced an empty request"
    assert "unmistakable-marker" in _flatten(body), (
        f"{any_client.name} dropped the user's message"
    )


def test_every_provider_can_answer_whether_it_is_usable(any_client):
    """`available()` must have a definite basis.

    Not "declares credential_env": Claude Code holds its own credential and
    declares none, which is correct and is why it works on a machine with no API
    key. What every provider must do is give a usable answer - available, or a
    reason a person can act on.
    """
    assert any_client.name
    if any_client.available():
        assert any_client.unavailable_reason() is None
    else:
        assert any_client.unavailable_reason(), (
            f"{any_client.name} is unavailable without saying why"
        )


def _flatten(value) -> str:
    """Every string anywhere in a request body, so a leak cannot hide inside a
    nested content block."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(_flatten(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return " ".join(_flatten(v) for v in value)
    return ""
