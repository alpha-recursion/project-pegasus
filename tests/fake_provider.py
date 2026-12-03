"""A scriptable provider, the sibling of `fake_agent.py`.

Same reasoning as the agent fakes: the *engine* must be deterministic and
offline, so turns are tested against a client that can be told exactly how to
behave - including how to fail. Real provider calls are paid and
non-deterministic and belong in their own run.

It implements the real `ModelClient` contract rather than mocking it, so a
change to the contract breaks these tests rather than quietly passing them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from pegasus.enums import BlockKind
from pegasus.models import ContentBlock
from pegasus.providers.base import (
    ChunkKind,
    ModelClient,
    ModelSpec,
    StreamChunk,
    TurnRequest,
)


class ScriptedClient(ModelClient):
    """Answers whatever it was told to answer.

    `script` is a list of turns; each turn is consumed once, so a test can set
    up a multi-turn conversation. When the script runs out the client repeats a
    default reply rather than erroring - a test that needed one more turn than it
    scripted should fail on its assertion, not on the fixture.
    """

    name = "scripted"
    credential_env = ("SCRIPTED_KEY",)

    def __init__(
        self,
        script: list[str] | None = None,
        fail_with: str | None = None,
        partial_before_failing: str = "",
        thinking: str = "",
        usage: tuple[int, int, int] = (100, 50, 0),
        tool_rounds: list[list[tuple[str, dict[str, Any]]]] | None = None,
    ) -> None:
        self.script = list(script or [])
        self.fail_with = fail_with
        self.partial_before_failing = partial_before_failing
        self.thinking = thinking
        self.usage = usage
        #: One entry per round of tool use: a list of (tool_name, input) the
        #: model "asks for". Consumed in order, so a test can script a model that
        #: reads a file, then edits it, then answers. When empty the model
        #: answers with text, which is what ends the loop.
        self.tool_rounds = list(tool_rounds or [])
        #: Every request this client was handed, so a test can assert on what the
        #: engine actually sent.
        self.requests: list[TurnRequest] = []
        #: Every serialized body, which is what the *model* would have seen.
        #: Recorded because that is where the replay rules apply - asserting on
        #: `requests` alone would pass even for a client that never filtered.
        self.bodies: list[dict[str, Any]] = []

    # ---- availability is controllable, not environmental -------------------

    @classmethod
    def sdk_installed(cls) -> bool:
        return True

    @classmethod
    def credential_present(cls) -> bool:
        return True

    def catalog(self) -> list[ModelSpec]:
        return [
            ModelSpec(key="scripted-1", display_name="Scripted One", input_price=1.0,
                      output_price=2.0, max_output=4096),
        ]

    def to_wire(self, request: TurnRequest) -> dict[str, Any]:
        return {
            "model": request.model.key,
            "messages": [
                {"role": m.role.value, "content": [b.kind.value for b in m.content]}
                for m in self.replayable(request.history, request.model.key)
            ],
        }

    async def stream(self, request: TurnRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        # A real client serializes before sending; so does this one, or the
        # replay rules would go untested precisely where they matter.
        self.bodies.append(self.to_wire(request))

        if self.thinking:
            for piece in _chunks(self.thinking):
                yield StreamChunk(kind=ChunkKind.THINKING_DELTA, text=piece)

        if self.fail_with:
            for piece in _chunks(self.partial_before_failing):
                yield StreamChunk(kind=ChunkKind.TEXT_DELTA, text=piece)
            yield StreamChunk(kind=ChunkKind.ERROR, message=self.fail_with)
            return

        if self.tool_rounds:
            for index, (name, arguments) in enumerate(self.tool_rounds.pop(0)):
                yield StreamChunk(
                    kind=ChunkKind.BLOCK,
                    block=ContentBlock(
                        kind=BlockKind.TOOL_USE,
                        tool_id=f"call-{len(self.requests)}-{index}",
                        tool_name=name,
                        tool_input=arguments,
                    ),
                )
            yield StreamChunk(
                kind=ChunkKind.USAGE,
                input_tokens=self.usage[0],
                output_tokens=self.usage[1],
                cache_read_tokens=self.usage[2],
                message="tool_use",
            )
            return

        reply = self.script.pop(0) if self.script else "default reply"
        for piece in _chunks(reply):
            yield StreamChunk(kind=ChunkKind.TEXT_DELTA, text=piece)

        if self.thinking:
            yield StreamChunk(
                kind=ChunkKind.BLOCK,
                block=ContentBlock(
                    kind=BlockKind.THINKING,
                    text=self.thinking,
                    meta={"signature": "sig-from-scripted"},
                ),
            )
        yield StreamChunk(
            kind=ChunkKind.BLOCK,
            block=ContentBlock(kind=BlockKind.TEXT, text=reply),
        )
        yield StreamChunk(
            kind=ChunkKind.USAGE,
            input_tokens=self.usage[0],
            output_tokens=self.usage[1],
            cache_read_tokens=self.usage[2],
            message="end_turn",
        )


class ExplodingClient(ScriptedClient):
    """Raises instead of yielding an ERROR chunk.

    A provider SDK that throws something unforeseen is not the same failure as
    one that reports an API error, and the engine has to survive both - so both
    are exercised.
    """

    name = "exploding"

    async def stream(self, request: TurnRequest) -> AsyncIterator[StreamChunk]:
        self.requests.append(request)
        for piece in _chunks(self.partial_before_failing):
            yield StreamChunk(kind=ChunkKind.TEXT_DELTA, text=piece)
        raise RuntimeError("the SDK blew up")


def _chunks(text: str, size: int = 4) -> list[str]:
    """Split into deltas the way a real stream arrives, so nothing under test
    can accidentally depend on a whole reply landing at once."""
    return [text[i : i + size] for i in range(0, len(text), size)]
