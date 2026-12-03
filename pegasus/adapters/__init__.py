"""Agent adapters.

One class per coding agent, so CLI flag churn is contained in a single file
(README Risk 10). Registering a new agent means adding a class here - nothing in
the orchestrator learns a vendor's name.
"""

from __future__ import annotations

from .antigravity import AntigravityAdapter
from .base import (
    AdapterError,
    AgentAdapter,
    AgentRunner,
    CapabilityMissing,
    Capabilities,
    LaunchContext,
    RunOutcome,
    StreamEvent,
)
from .claude_code import ClaudeCodeAdapter

#: Adapter key -> class. The key is what `agent.adapter` stores, so it is part of
#: the data model and must stay stable once written to a database.
REGISTRY: dict[str, type[AgentAdapter]] = {
    ClaudeCodeAdapter.key: ClaudeCodeAdapter,
    AntigravityAdapter.key: AntigravityAdapter,
}


def get_adapter_class(key: str) -> type[AgentAdapter]:
    try:
        return REGISTRY[key]
    except KeyError:
        known = ", ".join(sorted(REGISTRY)) or "(none)"
        raise AdapterError(f"unknown adapter {key!r}; known adapters: {known}") from None


def available() -> list[str]:
    return sorted(REGISTRY)


__all__ = [
    "REGISTRY",
    "AdapterError",
    "AgentAdapter",
    "AgentRunner",
    "AntigravityAdapter",
    "Capabilities",
    "CapabilityMissing",
    "ClaudeCodeAdapter",
    "LaunchContext",
    "RunOutcome",
    "StreamEvent",
    "available",
    "get_adapter_class",
]
