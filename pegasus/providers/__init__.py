"""Model providers: the replaceable half of a conversation.

One module per vendor, each implementing the `ModelClient` contract in
`base.py`. The conversation engine holds a client and never learns which vendor
answered - that asymmetry is what lets a thread change model mid-way.

The registry here is by provider *name* as stored in the `provider` table
('anthropic', 'google', 'openai'), which is also what `message.provider`
records.
"""

from __future__ import annotations

from .base import (
    AuthKind,
    CancelToken,
    ChunkKind,
    CliModelClient,
    ModelClient,
    ProviderError,
    ProviderUnavailable,
    StreamChunk,
    TurnRequest,
    TurnResult,
    WriteBoundary,
)

__all__ = [
    "AuthKind",
    "CancelToken",
    "ChunkKind",
    "CliModelClient",
    "ModelClient",
    "ProviderError",
    "ProviderUnavailable",
    "StreamChunk",
    "TurnRequest",
    "TurnResult",
    "WriteBoundary",
    "client_for",
    "registered",
]


def _builtin() -> dict[str, type[ModelClient]]:
    """Imported lazily so a missing optional SDK cannot break `import pegasus`.

    `pegasus run` drives a vendor CLI and never calls a provider API; making the
    package fail to import because an unrelated extra is absent would take the
    orchestration engine down with the conversation layer.
    """
    from .anthropic import AnthropicClient
    from .claude_code import ClaudeCodeProvider
    from .gemini_cli import GeminiCliProvider
    from .google import GoogleClient
    from .openai import OpenAIClient

    return {
        AnthropicClient.name: AnthropicClient,
        ClaudeCodeProvider.name: ClaudeCodeProvider,
        GeminiCliProvider.name: GeminiCliProvider,
        GoogleClient.name: GoogleClient,
        OpenAIClient.name: OpenAIClient,
    }


def registered() -> dict[str, type[ModelClient]]:
    return dict(_builtin())


def client_for(provider_name: str) -> ModelClient:
    """The client for a provider name, or `ProviderUnavailable` saying why.

    Never returns a stub that fails later: a provider that cannot answer should
    say so at selection time, where a person can read it, rather than at the
    moment somebody presses Send.
    """
    known = _builtin()
    factory = known.get(provider_name)
    if factory is None:
        raise ProviderUnavailable(
            f"no client for provider {provider_name!r}; "
            f"known providers: {', '.join(sorted(known)) or 'none'}"
        )
    return factory()
