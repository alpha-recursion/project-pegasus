"""The Anthropic provider.

The only file that knows Anthropic's wire shape. Everything it exports is in
PEGASUS's vocabulary, so the conversation engine above it is unchanged when a
second provider arrives - the same claim `adapters/base.py` makes about the two
CLI adapters, and tested the same way.

Two things here are easy to get wrong and are therefore stated in code rather
than assumed:

- **Thinking configuration is per-model, not per-provider.** The current
  generation takes `{"type": "adaptive"}` and *rejects* a token budget with a
  400; older models require the budget and reject adaptive. The registry carries
  which one a model speaks.
- **Thinking blocks are replayed only to the model that produced them.** That is
  `ModelClient.replayable`, which this client must call and does.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from ..enums import BlockKind, MessageRole
from ..models import ContentBlock, Message
from .base import (
    ChunkKind,
    ModelClient,
    ModelSpec,
    ProviderUnavailable,
    StreamChunk,
    TurnRequest,
)

#: How a model wants extended thinking configured.
#:
#: `adaptive` - the model decides depth; a token budget is rejected with a 400.
#: `budget`   - a fixed budget is required for thinking and adaptive is unknown.
#: `none`     - the model has no reasoning mode.
REASONING_ADAPTIVE = "adaptive"
REASONING_BUDGET = "budget"
REASONING_NONE = "none"

#: Fixed budget for models that still require one. Must be below `max_tokens`.
BUDGET_TOKENS = 8_000

#: Roles that may carry a mid-conversation system message. Not every current
#: model accepts one, and sending it where it is unsupported is a 400 - so the
#: capability is a registry fact and the fallback folds it into the next user
#: turn rather than dropping an operator instruction on the floor.
CAP_MID_SYSTEM = "mid_conversation_system"
CAP_REASONING = "reasoning_style"


class AnthropicClient(ModelClient):
    name = "anthropic"
    credential_env = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

    @classmethod
    def sdk_installed(cls) -> bool:
        try:
            import anthropic  # noqa: F401
        except ImportError:
            return False
        return True

    # ---- catalog ----------------------------------------------------------

    def catalog(self) -> list[ModelSpec]:
        """Shipped defaults. Prices are USD per million tokens.

        Deliberately a short list of the current generation rather than every
        model ever served: the registry is a menu a person picks from, and a
        dropdown of twenty near-identical entries is how somebody ends up on a
        retired model by accident. Older models remain reachable by configuring
        a row.
        """
        common = {"tools": True, "vision": True, "streaming": True}
        return [
            ModelSpec(
                key="claude-opus-5",
                display_name="Claude Opus 5",
                context_window=1_000_000,
                max_output=128_000,
                input_price=5.0,
                output_price=25.0,
                capabilities={
                    **common,
                    CAP_REASONING: REASONING_ADAPTIVE,
                    CAP_MID_SYSTEM: True,
                },
                sort_order=10,
            ),
            ModelSpec(
                key="claude-sonnet-5",
                display_name="Claude Sonnet 5",
                context_window=1_000_000,
                max_output=128_000,
                input_price=2.0,
                output_price=10.0,
                capabilities={
                    **common,
                    CAP_REASONING: REASONING_ADAPTIVE,
                    # Sonnet 5 does not accept a mid-conversation system message.
                    CAP_MID_SYSTEM: False,
                },
                sort_order=20,
            ),
            ModelSpec(
                key="claude-haiku-4-5",
                display_name="Claude Haiku 4.5",
                context_window=200_000,
                max_output=64_000,
                input_price=1.0,
                output_price=5.0,
                capabilities={
                    **common,
                    CAP_REASONING: REASONING_BUDGET,
                    CAP_MID_SYSTEM: False,
                },
                sort_order=30,
            ),
        ]

    # ---- translation ------------------------------------------------------

    def _block_to_wire(self, block: ContentBlock) -> dict[str, Any] | None:
        """One normalized block -> one Anthropic content block.

        `None` means "this target cannot express it", and the caller drops it.
        Returning None rather than raising is deliberate: an unrepresentable
        block should cost that block, not the whole conversation.
        """
        if block.kind is BlockKind.TEXT:
            return {"type": "text", "text": block.text or ""}

        if block.kind is BlockKind.CODE:
            # Anthropic has no code block; fenced text is the faithful rendering
            # and round-trips back as TEXT, which is honest about what was sent.
            fence = block.language or ""
            return {"type": "text", "text": f"```{fence}\n{block.text or ''}\n```"}

        if block.kind is BlockKind.THINKING:
            # Only ever reached for the producing model - `replayable` removed it
            # otherwise. The signature is required for the replay to be accepted.
            signature = block.meta.get("signature")
            if not signature:
                return None
            return {
                "type": "thinking",
                "thinking": block.text or "",
                "signature": signature,
            }

        if block.kind is BlockKind.TOOL_USE:
            return {
                "type": "tool_use",
                "id": block.tool_id or "",
                "name": block.tool_name or "",
                "input": block.tool_input or {},
            }

        if block.kind is BlockKind.TOOL_RESULT:
            return {
                "type": "tool_result",
                "tool_use_id": block.tool_id or "",
                "content": block.content or "",
                "is_error": block.is_error,
            }

        if block.kind is BlockKind.IMAGE:
            if block.data:
                return {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": block.media_type or "image/png",
                        "data": block.data,
                    },
                }
            return None

        if block.kind is BlockKind.FILE:
            if block.data and (block.media_type or "").endswith("pdf"):
                return {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": block.data,
                    },
                }
            return None

        return None

    def _messages_to_wire(
        self, history: list[Message], mid_system: bool
    ) -> list[dict[str, Any]]:
        wire: list[dict[str, Any]] = []
        #: Folded forward when the target cannot take a system turn mid-thread.
        pending_system: list[str] = []

        for message in history:
            if message.role is MessageRole.SYSTEM:
                text = message.text
                if not text:
                    continue
                if mid_system and wire:
                    wire.append({"role": "system", "content": text})
                else:
                    pending_system.append(text)
                continue

            content = [
                block
                for block in (self._block_to_wire(b) for b in message.content)
                if block is not None
            ]
            if pending_system and message.role is MessageRole.USER:
                joined = "\n\n".join(pending_system)
                content.insert(0, {"type": "text", "text": f"[operator]\n{joined}"})
                pending_system = []
            if not content:
                continue
            role = "user" if message.role is MessageRole.USER else "assistant"
            wire.append({"role": role, "content": content})

        return wire

    def to_wire(self, request: TurnRequest) -> dict[str, Any]:
        model = request.model
        caps = model.capabilities
        history = self.replayable(request.history, model.key)

        body: dict[str, Any] = {
            "model": model.key,
            "max_tokens": min(request.max_tokens, model.max_output or request.max_tokens),
            "messages": self._messages_to_wire(history, bool(caps.get(CAP_MID_SYSTEM))),
        }
        if request.system:
            body["system"] = request.system
        if request.tools:
            body["tools"] = request.tools

        style = caps.get(CAP_REASONING, REASONING_NONE)
        if style == REASONING_ADAPTIVE:
            thinking: dict[str, Any] = {"type": "adaptive"}
            if request.show_thinking:
                # Without this the blocks stream with empty text, which reads as
                # a long pause rather than as reasoning.
                thinking["display"] = "summarized"
            body["thinking"] = thinking
            if request.effort:
                body["output_config"] = {"effort": request.effort}
        elif style == REASONING_BUDGET and request.show_thinking:
            budget = min(BUDGET_TOKENS, max(1024, body["max_tokens"] - 1024))
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}

        return body

    def _block_from_wire(self, block: Any) -> ContentBlock | None:
        kind = getattr(block, "type", None)
        if kind == "text":
            return ContentBlock(kind=BlockKind.TEXT, text=block.text)
        if kind == "thinking":
            return ContentBlock(
                kind=BlockKind.THINKING,
                text=getattr(block, "thinking", "") or "",
                # Kept so this block can be replayed to the same model later.
                # Opaque to PEGASUS; never shown and never sent elsewhere.
                meta={"signature": getattr(block, "signature", "") or ""},
            )
        if kind == "tool_use":
            return ContentBlock(
                kind=BlockKind.TOOL_USE,
                tool_id=block.id,
                tool_name=block.name,
                tool_input=dict(block.input or {}),
            )
        return None

    # ---- the turn ---------------------------------------------------------

    async def stream(self, request: TurnRequest) -> AsyncIterator[StreamChunk]:
        reason = self.unavailable_reason()
        if reason:
            raise ProviderUnavailable(reason)

        import anthropic

        client = anthropic.AsyncAnthropic()
        body = self.to_wire(request)

        try:
            async with client.messages.stream(**body) as stream:
                async for event in stream:
                    etype = getattr(event, "type", "")
                    if etype != "content_block_delta":
                        continue
                    delta = event.delta
                    dtype = getattr(delta, "type", "")
                    if dtype == "text_delta":
                        yield StreamChunk(kind=ChunkKind.TEXT_DELTA, text=delta.text)
                    elif dtype == "thinking_delta":
                        yield StreamChunk(
                            kind=ChunkKind.THINKING_DELTA,
                            text=getattr(delta, "thinking", "") or "",
                        )

                # The assembled message is authoritative for what gets stored.
                # Reassembling blocks from deltas by hand is how a tool call's
                # arguments end up subtly truncated.
                final = await stream.get_final_message()

            for raw in final.content:
                block = self._block_from_wire(raw)
                if block is not None:
                    yield StreamChunk(kind=ChunkKind.BLOCK, block=block)

            usage = final.usage
            yield StreamChunk(
                kind=ChunkKind.USAGE,
                input_tokens=getattr(usage, "input_tokens", 0) or 0,
                output_tokens=getattr(usage, "output_tokens", 0) or 0,
                cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
                message=final.stop_reason or "",
            )
        except anthropic.APIStatusError as exc:
            # Yielded, not raised: the engine persists a FAILED turn holding
            # whatever text did arrive, which is both what the user should see
            # and what makes the failure diagnosable afterwards.
            yield StreamChunk(
                kind=ChunkKind.ERROR,
                message=f"{exc.__class__.__name__}: {getattr(exc, 'message', str(exc))}",
            )
        except anthropic.APIConnectionError as exc:
            yield StreamChunk(
                kind=ChunkKind.ERROR, message=f"could not reach Anthropic: {exc}"
            )
        finally:
            await client.close()
