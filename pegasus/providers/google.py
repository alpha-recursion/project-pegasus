"""The Google (Gemini) provider.

The second API provider, and therefore the first real test of whether the
`ModelClient` contract was drawn in the right place: nothing above this file
changed to accommodate it. That is the same claim `adapters/base.py` makes about
its two CLI adapters, and it is checked the same way - by the conformance suite
in `tests/test_providers.py`, which runs over every registered provider.

Three things differ from Anthropic and each is handled here rather than leaking
upward:

- **The assistant role is called `model`.** A conversation stored with
  `MessageRole.ASSISTANT` is translated on the way out and back.
- **Content lives in `parts`, not `content`.** Text, function calls and function
  responses are all parts, distinguished by which key they carry.
- **Reasoning is a flag on a part, not a block type.** A part with
  `thought: true` is the model's own reasoning; that is the only thing mapped to
  `THINKING_DELTA`.
"""

from __future__ import annotations

import json
import os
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


class GoogleClient(ModelClient):
    name = "google"
    credential_env = ("GEMINI_API_KEY", "GOOGLE_API_KEY")

    @classmethod
    def sdk_installed(cls) -> bool:
        try:
            from google import genai  # noqa: F401
        except ImportError:
            return False
        return True

    @classmethod
    def unavailable_reason(cls) -> str | None:
        if not cls.sdk_installed():
            return "google-genai is not installed (uv sync --extra chat)"
        if not cls.credential_present():
            return "no credential: set GEMINI_API_KEY or GOOGLE_API_KEY"
        return None

    def catalog(self) -> list[ModelSpec]:
        common = {"tools": True, "vision": True, "streaming": True}
        return [
            ModelSpec(
                key="gemini-3-pro",
                display_name="Gemini 3 Pro",
                context_window=1_000_000,
                max_output=64_000,
                input_price=1.25,
                output_price=10.0,
                capabilities={**common, "reasoning": True},
                sort_order=40,
            ),
            ModelSpec(
                key="gemini-3-flash",
                display_name="Gemini 3 Flash",
                context_window=1_000_000,
                max_output=64_000,
                input_price=0.30,
                output_price=2.50,
                capabilities={**common, "reasoning": True},
                sort_order=50,
            ),
        ]

    # ---- translation ------------------------------------------------------

    def _part(self, block: ContentBlock) -> dict[str, Any] | None:
        """One normalized block -> one Gemini part.

        `None` means this target cannot express it, and the caller drops that
        block rather than failing the turn.
        """
        if block.kind is BlockKind.TEXT:
            return {"text": block.text or ""}
        if block.kind is BlockKind.CODE:
            fence = block.language or ""
            return {"text": f"```{fence}\n{block.text or ''}\n```"}
        if block.kind is BlockKind.TOOL_USE:
            return {
                "functionCall": {
                    "name": block.tool_name or "",
                    "args": block.tool_input or {},
                }
            }
        if block.kind is BlockKind.TOOL_RESULT:
            return {
                "functionResponse": {
                    "name": block.tool_name or "",
                    "response": {"result": block.content or ""},
                }
            }
        if block.kind is BlockKind.IMAGE and block.data:
            return {
                "inlineData": {
                    "mimeType": block.media_type or "image/png",
                    "data": block.data,
                }
            }
        # THINKING never reaches here: `replayable` drops it for a different
        # model, and Gemini does not accept another vendor's reasoning anyway.
        return None

    def to_wire(self, request: TurnRequest) -> dict[str, Any]:
        history = self.replayable(request.history, request.model.key)

        contents: list[dict[str, Any]] = []
        system_texts: list[str] = []
        for message in history:
            if message.role is MessageRole.SYSTEM:
                # Gemini has one system instruction for the whole request rather
                # than a turn in the transcript, so operator messages are
                # collected and sent together instead of dropped.
                if message.text:
                    system_texts.append(message.text)
                continue
            parts = [p for p in (self._part(b) for b in message.content) if p is not None]
            if not parts:
                continue
            contents.append(
                {
                    "role": "user" if message.role is MessageRole.USER else "model",
                    "parts": parts,
                }
            )

        if request.system:
            system_texts.insert(0, request.system)

        config: dict[str, Any] = {
            "maxOutputTokens": min(
                request.max_tokens, request.model.max_output or request.max_tokens
            )
        }
        if system_texts:
            config["systemInstruction"] = "\n\n".join(system_texts)
        if request.tools:
            # PEGASUS's neutral spec is `name`/`description`/`input_schema`;
            # Gemini wants `parameters`. Renamed here, not upstream.
            config["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": tool["name"],
                            "description": tool.get("description", ""),
                            "parameters": tool.get("input_schema", {}),
                        }
                        for tool in request.tools
                    ]
                }
            ]

        return {"model": request.model.key, "contents": contents, "config": config}

    # ---- the turn ---------------------------------------------------------

    async def stream(self, request: TurnRequest) -> AsyncIterator[StreamChunk]:
        reason = self.unavailable_reason()
        if reason:
            raise ProviderUnavailable(reason)

        from google import genai

        client = genai.Client(
            api_key=os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        )
        body = self.to_wire(request)

        text_parts: list[str] = []
        calls: list[ContentBlock] = []
        usage = {"input": 0, "output": 0}

        try:
            stream = await client.aio.models.generate_content_stream(
                model=body["model"], contents=body["contents"], config=body["config"]
            )
            async for event in stream:
                for candidate in getattr(event, "candidates", None) or []:
                    content = getattr(candidate, "content", None)
                    for part in getattr(content, "parts", None) or []:
                        call = getattr(part, "function_call", None)
                        if call is not None:
                            calls.append(
                                ContentBlock(
                                    kind=BlockKind.TOOL_USE,
                                    tool_id=getattr(call, "id", "") or call.name,
                                    tool_name=call.name,
                                    tool_input=dict(getattr(call, "args", None) or {}),
                                )
                            )
                            continue
                        text = getattr(part, "text", None)
                        if not text:
                            continue
                        # `thought` is the only reliable signal that this is the
                        # model's reasoning rather than its answer.
                        if getattr(part, "thought", False):
                            yield StreamChunk(kind=ChunkKind.THINKING_DELTA, text=text)
                        else:
                            text_parts.append(text)
                            yield StreamChunk(kind=ChunkKind.TEXT_DELTA, text=text)

                meta = getattr(event, "usage_metadata", None)
                if meta is not None:
                    usage = {
                        "input": getattr(meta, "prompt_token_count", 0) or 0,
                        "output": getattr(meta, "candidates_token_count", 0) or 0,
                    }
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
        for call in calls:
            yield StreamChunk(kind=ChunkKind.BLOCK, block=call)
        yield StreamChunk(
            kind=ChunkKind.USAGE,
            input_tokens=usage["input"],
            output_tokens=usage["output"],
            message="tool_use" if calls else "end_turn",
        )
