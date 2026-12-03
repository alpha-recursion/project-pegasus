"""The OpenAI provider.

The third provider, and the one whose shape differs most from PEGASUS's
normalized format - which makes it the useful check that the format is genuinely
neutral rather than Anthropic's with different names.

What is different, and handled here:

- **A tool result is its own message**, with `role: "tool"`, rather than a block
  inside a user turn. One normalized user message holding three tool results
  therefore becomes three wire messages.
- **Tool calls hang off the assistant message** as `tool_calls`, and their
  arguments are a JSON *string*, not an object.
- **Reasoning is not returned.** The reasoning models think, bill for it, and do
  not hand back the content. There is therefore no `THINKING_DELTA` from this
  provider - inventing one would fabricate reasoning, which the design rules out.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from ..enums import BlockKind, MessageRole
from ..models import ContentBlock
from .base import (
    ChunkKind,
    ModelClient,
    ModelSpec,
    ProviderUnavailable,
    StreamChunk,
    TurnRequest,
)


class OpenAIClient(ModelClient):
    name = "openai"
    credential_env = ("OPENAI_API_KEY",)

    @classmethod
    def sdk_installed(cls) -> bool:
        try:
            import openai  # noqa: F401
        except ImportError:
            return False
        return True

    @classmethod
    def unavailable_reason(cls) -> str | None:
        if not cls.sdk_installed():
            return "the openai SDK is not installed (uv sync --extra chat)"
        if not cls.credential_present():
            return "no credential: set OPENAI_API_KEY"
        return None

    def catalog(self) -> list[ModelSpec]:
        common = {"tools": True, "vision": True, "streaming": True}
        return [
            ModelSpec(
                key="gpt-5.1",
                display_name="GPT-5.1",
                context_window=400_000,
                max_output=128_000,
                input_price=1.25,
                output_price=10.0,
                # Reasoning happens and is billed; it is not returned. Declared
                # so nothing downstream offers to display what cannot be shown.
                capabilities={**common, "reasoning": True, "reasoning_visible": False},
                sort_order=60,
            ),
            ModelSpec(
                key="gpt-5.1-mini",
                display_name="GPT-5.1 mini",
                context_window=400_000,
                max_output=128_000,
                input_price=0.25,
                output_price=2.0,
                capabilities={**common, "reasoning": True, "reasoning_visible": False},
                sort_order=70,
            ),
        ]

    # ---- translation ------------------------------------------------------

    def to_wire(self, request: TurnRequest) -> dict[str, Any]:
        history = self.replayable(request.history, request.model.key)
        messages: list[dict[str, Any]] = []

        if request.system:
            messages.append({"role": "system", "content": request.system})

        for message in history:
            if message.role is MessageRole.SYSTEM:
                if message.text:
                    messages.append({"role": "system", "content": message.text})
                continue

            # Tool results become their own `role: "tool"` messages, so they are
            # split out before the rest of the turn is assembled.
            results = [b for b in message.content if b.kind is BlockKind.TOOL_RESULT]
            others = [b for b in message.content if b.kind is not BlockKind.TOOL_RESULT]

            if message.role is MessageRole.USER:
                for block in results:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": block.tool_id or "",
                            "content": block.content or "",
                        }
                    )
                content = self._user_content(others)
                if content:
                    messages.append({"role": "user", "content": content})
                continue

            text = "\n".join(
                b.text for b in others if b.kind is BlockKind.TEXT and b.text
            )
            calls = [b for b in others if b.kind is BlockKind.TOOL_USE]
            if not text and not calls:
                continue
            assistant: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                assistant["tool_calls"] = [
                    {
                        "id": block.tool_id or "",
                        "type": "function",
                        "function": {
                            "name": block.tool_name or "",
                            # A JSON *string*, not an object. Sending a dict here
                            # is rejected.
                            "arguments": json.dumps(block.tool_input or {}),
                        },
                    }
                    for block in calls
                ]
            messages.append(assistant)

        body: dict[str, Any] = {
            "model": request.model.key,
            "messages": messages,
            "max_completion_tokens": min(
                request.max_tokens, request.model.max_output or request.max_tokens
            ),
        }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": tool.get("input_schema", {}),
                    },
                }
                for tool in request.tools
            ]
        if request.effort:
            body["reasoning_effort"] = request.effort
        return body

    def _user_content(self, blocks: list[ContentBlock]) -> Any:
        """Plain text where possible, a part list where an image is present.

        A string is preferred because it is what the API expects for the common
        case and keeps request bodies readable in a log.
        """
        images = [b for b in blocks if b.kind is BlockKind.IMAGE and b.data]
        text = "\n".join(
            (f"```{b.language or ''}\n{b.text}\n```" if b.kind is BlockKind.CODE else b.text or "")
            for b in blocks
            if b.kind in (BlockKind.TEXT, BlockKind.CODE) and b.text
        )
        if not images:
            return text
        parts: list[dict[str, Any]] = []
        if text:
            parts.append({"type": "text", "text": text})
        for image in images:
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{image.media_type or 'image/png'};base64,{image.data}"
                    },
                }
            )
        return parts

    # ---- the turn ---------------------------------------------------------

    async def stream(self, request: TurnRequest) -> AsyncIterator[StreamChunk]:
        reason = self.unavailable_reason()
        if reason:
            raise ProviderUnavailable(reason)

        import openai

        client = openai.AsyncOpenAI()
        body = self.to_wire(request)

        text_parts: list[str] = []
        #: Tool calls arrive in fragments keyed by index, with the name on the
        #: first and the arguments spread across many. Assembled here.
        pending: dict[int, dict[str, str]] = {}
        usage = {"input": 0, "output": 0, "cache_read": 0}
        finish: str | None = None

        try:
            stream = await client.chat.completions.create(
                **body, stream=True, stream_options={"include_usage": True}
            )
            async for event in stream:
                if getattr(event, "usage", None):
                    usage = {
                        "input": event.usage.prompt_tokens or 0,
                        "output": event.usage.completion_tokens or 0,
                        "cache_read": getattr(
                            getattr(event.usage, "prompt_tokens_details", None),
                            "cached_tokens",
                            0,
                        ) or 0,
                    }
                for choice in event.choices or []:
                    if choice.finish_reason:
                        finish = choice.finish_reason
                    delta = choice.delta
                    if delta is None:
                        continue
                    if delta.content:
                        text_parts.append(delta.content)
                        yield StreamChunk(kind=ChunkKind.TEXT_DELTA, text=delta.content)
                    for fragment in delta.tool_calls or []:
                        slot = pending.setdefault(
                            fragment.index, {"id": "", "name": "", "arguments": ""}
                        )
                        if fragment.id:
                            slot["id"] = fragment.id
                        function = getattr(fragment, "function", None)
                        if function is not None:
                            if function.name:
                                slot["name"] = function.name
                            if function.arguments:
                                slot["arguments"] += function.arguments
        except Exception as exc:  # noqa: BLE001 - an ordinary failure is a chunk
            yield StreamChunk(
                kind=ChunkKind.ERROR, message=f"{exc.__class__.__name__}: {exc}"
            )
            return

        if text_parts:
            yield StreamChunk(
                kind=ChunkKind.BLOCK,
                block=ContentBlock(kind=BlockKind.TEXT, text="".join(text_parts)),
            )
        for slot in pending.values():
            yield StreamChunk(
                kind=ChunkKind.BLOCK,
                block=ContentBlock(
                    kind=BlockKind.TOOL_USE,
                    tool_id=slot["id"],
                    tool_name=slot["name"],
                    tool_input=_loads(slot["arguments"]),
                ),
            )
        yield StreamChunk(
            kind=ChunkKind.USAGE,
            input_tokens=usage["input"],
            output_tokens=usage["output"],
            cache_read_tokens=usage["cache_read"],
            message=finish or "",
        )


def _loads(raw: str) -> dict[str, Any]:
    """Arguments arrive as a JSON string assembled from fragments.

    A truncated stream leaves it unparseable; an empty dict is the honest
    answer there, because the alternative is failing the whole turn over one
    malformed call.
    """
    try:
        parsed = json.loads(raw or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
