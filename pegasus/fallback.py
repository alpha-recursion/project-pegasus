"""Automatic fallback on a usage limit (plan phase 7, docs/PLAN-CHAT-FIRST.md §10).

When a chat turn fails because its model reached a usage limit, and the person
turned fallback on for that chat, the engine switches the chat to the other
vendor's model, writes a note in the transcript, and sends the turn again -
once. This module decides *whether* and *to what*; the engine does the switch
(`ConversationEngine.respond`), and the switch itself is the ordinary one
(`select_model`), so the runtime's catch-up keeps it one conversation.

Rules, each decided by the owner on 2026-11-17 or by the plan:

- **Models, never accounts.** It always crosses to the *other vendor* (Claude
  Code <-> Gemini CLI). Another model of the same vendor runs on the same
  account and meets the same limit, and nothing here may pick another account:
  account switching stays manual (docs/PLAN-ACCOUNTS-AND-TIERS.md §4.2). This
  is continuity across vendors, not a way around one account's limit.
- **Off by default, per chat.** `thread.fallback` is '' until a person turns it on.
- **Which model:** the chat's own `fallback_model` when it belongs to the other
  vendor, else the `fallback_from_<provider>` setting, else that vendor's
  preferred default.
- **Both directions**: Claude -> Gemini and Gemini -> Claude.
- **One per turn.** The re-sent turn is never itself checked; a second limit is
  shown as an ordinary failure.
- **It stays.** The chat remains on the fallback model; the transcript note
  offers "Switch back", which is the ordinary model switch.
- **Not in Work projects.** Work has no Gemini (owner, 2026-11-14), so there is
  nothing to fall back to in either direction, and the toggle says so.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .db.store import Store
from .models import Model, Project, Thread

#: The vendor a usage limit hands over to. Only these two take part.
OTHER: dict[str, str] = {"claude_code": "gemini_cli", "gemini_cli": "claude_code"}

#: The setting naming the fallback for a turn that failed on this vendor.
SETTING_FOR: dict[str, str] = {
    "claude_code": "fallback_from_claude_code",
    "gemini_cli": "fallback_from_gemini_cli",
}

#: What each vendor falls back *to* when nothing is configured, in order of
#: preference; the first enabled one wins, else the vendor's first enabled model.
PREFERRED_TARGET: dict[str, tuple[str, ...]] = {
    "claude_code": ("claude-code/sonnet", "claude-code/opus", "claude-code/haiku"),
    "gemini_cli": (),
}

#: Short names for the transcript note and the toggle's reasons.
VENDOR: dict[str, str] = {"claude_code": "Claude", "gemini_cli": "Gemini"}

#: `SYSTEM` rows written by a fallback carry this stop_reason, and the model
#: that hit the limit as their `model_key`, so the transcript can offer
#: "Switch back" without parsing the note's prose.
NOTE_REASON = "quota_fallback"


@dataclass(frozen=True)
class Availability:
    available: bool
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"available": self.available, "reason": self.reason}


@dataclass(frozen=True)
class Switch:
    """A fallback the engine should make."""

    from_model: Model
    from_provider: str
    to_model: Model
    to_provider: str

    @property
    def note(self) -> str:
        return (
            f"{VENDOR.get(self.from_provider, self.from_model.display_name)} hit its usage "
            f"limit - continuing on {self.to_model.display_name}."
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "from_model": self.from_model.key,
            "from_provider": self.from_provider,
            "to_model": self.to_model.key,
            "to_provider": self.to_provider,
            "note": self.note,
        }


def provider_of(store: Store, model: Model | None) -> str | None:
    if model is None:
        return None
    row = store.conn.execute(
        "SELECT name FROM provider WHERE id = ?", (model.provider_id,)
    ).fetchone()
    return str(row["name"]) if row else None


def is_usage_limit(error: str | None, provider: str | None) -> bool:
    """Whether a turn's error is a usage limit, read exactly the way the error
    card reads it - so the toggle can never fire on a failure the person is
    shown as something else (a sign-in, a missing folder, a stop)."""
    if not error:
        return False
    from . import userfacing

    return userfacing.explain(error, provider)["title"] == "Usage limit reached"


def availability(project: Project) -> Availability:
    """Whether fallback can work in this project at all. Both vendors must be
    allowed in its tier: the same seal a turn meets (`accounts.account_for_turn`)."""
    from . import accounts
    from .tiers import TierRefused

    # Gemini first: in Work it is absent by design, which is the reason to give.
    for provider in ("gemini_cli", "claude_code"):
        try:
            accounts.account_for_turn(provider, project.tier)
        except TierRefused:
            if provider == "gemini_cli":
                return Availability(
                    False,
                    "Gemini is off in Work projects, so there is no other model to continue on.",
                )
            return Availability(
                False, f"{VENDOR[provider]} has no account in this project's tier."
            )
        except Exception as exc:  # an unreadable account list must not break a chat
            return Availability(False, f"Accounts could not be read: {exc}")
    return Availability(True)


def target_for(store: Store, thread: Thread, from_provider: str) -> Model | None:
    """The model a turn that failed on `from_provider` falls back to, or None."""
    to_provider = OTHER.get(from_provider)
    if to_provider is None:
        return None

    def usable(key: str | None) -> Model | None:
        if not key:
            return None
        model = store.find_model(key)
        if model is None or not model.enabled or provider_of(store, model) != to_provider:
            return None
        return model

    chosen = usable(thread.fallback_model)
    if chosen is None:
        chosen = usable(store.get_setting(SETTING_FOR[from_provider], None))
    if chosen is None:
        for key in PREFERRED_TARGET.get(to_provider, ()):
            chosen = usable(key)
            if chosen is not None:
                break
    if chosen is None:
        chosen = next(
            (m for m in choices(store, to_provider)), None
        )
    return chosen


def choices(store: Store, provider: str) -> list[Model]:
    """The enabled models of one vendor, in the registry's order."""
    return [m for m in store.list_models(enabled_only=True) if provider_of(store, m) == provider]


def plan(
    store: Store, project: Project, thread: Thread, failed: Model | None, error: str | None
) -> tuple[Switch | None, str]:
    """The switch to make after a failed turn, or None and why not.

    Pure decision: nothing is written. The engine still has to resolve the
    target (installed, signed in) before it switches, and it never calls this
    for a turn that was itself a fallback.
    """
    if thread.fallback != "on":
        return None, "fallback is off in this chat"
    from_provider = provider_of(store, failed)
    if failed is None or from_provider is None:
        return None, "the failed model is unknown"
    if not is_usage_limit(error, from_provider):
        return None, "not a usage limit"
    if from_provider not in OTHER:
        return None, f"{from_provider} does not take part in fallback"
    allowed = availability(project)
    if not allowed.available:
        return None, allowed.reason or "unavailable"
    target = target_for(store, thread, from_provider)
    if target is None:
        return None, f"no {VENDOR[OTHER[from_provider]]} model is enabled"
    return (
        Switch(
            from_model=failed,
            from_provider=from_provider,
            to_model=target,
            to_provider=OTHER[from_provider],
        ),
        "",
    )


def view(store: Store, project: Project, thread: Thread) -> dict[str, Any]:
    """What the chat's toggle shows: on/off, why it cannot be on, and which
    model each direction would continue on."""
    allowed = availability(project)
    targets: dict[str, Any] = {}
    if allowed.available:
        for provider in OTHER:
            model = target_for(store, thread, provider)
            targets[provider] = (
                {"key": model.key, "display_name": model.display_name} if model else None
            )
    return {
        **allowed.as_dict(),
        "on": thread.fallback == "on" and allowed.available,
        "fallback_model": thread.fallback_model,
        "targets": targets,
        "choices": {
            provider: [{"key": m.key, "display_name": m.display_name} for m in choices(store, provider)]
            for provider in OTHER
        }
        if allowed.available
        else {},
    }
