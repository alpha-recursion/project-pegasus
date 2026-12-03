"""The model registry: which models exist, and which can actually answer.

One place where model rows come from, so the UI never carries a hardcoded list
and adding a model is a row rather than a release (§8 of the product direction).

The registry answers two different questions, and keeping them apart matters:

    listed      is this model in the catalogue at all?
    available   could it answer right now, on this machine?

A model can be listed and unavailable - no credential, SDK not installed - and
the picker shows it that way rather than hiding it. A dropdown that silently
omitted a provider would leave somebody wondering where it went, which is the
one failure mode worse than an explicit "set ANTHROPIC_API_KEY".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .db.store import Store
from .enums import ModelSource
from .models import Model
from .providers import ModelClient, ProviderUnavailable, WriteBoundary, client_for, registered


@dataclass(frozen=True)
class ModelOption:
    """A registry row plus whether it can be used, as the picker needs it."""

    model: Model
    provider: str
    available: bool
    reason: str | None = None
    #: The tier of the store this option was read from: whose account
    #: `signed_in` describes, and whose seal `available` already applied.
    tier: str = "personal"

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.model.key,
            "display_name": self.model.display_name,
            "provider": self.provider,
            "context_window": self.model.context_window,
            "max_output": self.model.max_output,
            "input_price": self.model.input_price,
            "output_price": self.model.output_price,
            "capabilities": self.model.capabilities,
            # Resolved here so the UI never re-derives whether a boundary is real.
            "write_boundary": str(_boundary_of(self.provider)),
            "enabled": self.model.enabled,
            "available": self.available,
            "reason": self.reason,
            # Separate from `available`, which means "installed": whether the
            # CLI's own login is live, as last checked (accounts.peek - never a
            # turn, never a wait). None when unknown or not a CLI provider.
            "signed_in": _signed_in(self.provider, self.tier),
        }


def _signed_in(provider: str, tier: str = "personal") -> bool | None:
    """Whether the account this tier's turns would use is signed in."""
    from . import accounts

    try:
        account = accounts.default_for(provider, tier) if provider in accounts.PROBES else None
        return accounts.peek(account.key) if account is not None else None
    except Exception:  # the model list must never fail over a status probe
        return None


def _sealed(provider: str, tier: str) -> str | None:
    """Why the tier seal refuses this provider here, or None. The same rule the
    engine applies (`accounts.account_for_turn`), so the picker can never offer
    a model the engine would then refuse."""
    from . import accounts
    from .tiers import TierRefused

    try:
        accounts.account_for_turn(provider, tier)
    except TierRefused as exc:
        return exc.reason
    except Exception:  # an unreadable registry must not empty the picker
        return None
    return None


def sync_builtin_models(store: Store) -> list[Model]:
    """Seed the registry from every provider's shipped catalogue.

    Safe to run on every startup: entries land as BUILTIN, so anything an
    operator configured survives, and `enabled` is never touched. A provider
    whose SDK is absent still contributes its catalogue - the registry describes
    what exists, and installing the SDK later should not be the moment models
    appear.
    """
    written: list[Model] = []
    for name in registered():
        provider = store.upsert_provider(name)
        try:
            client = client_for(name)
        except ProviderUnavailable:
            continue
        specs = client.catalog()
        # Retire BUILTIN rows this provider has stopped offering, before adding
        # the current ones. Without this a catalogue that *changes shape* leaves
        # both shapes in the picker - which is exactly what happened when the
        # Gemini models went from one entry per model-and-effort to one per
        # model. Guarded against an empty catalogue inside the store.
        store.prune_builtin_models(provider.id, [spec.key for spec in specs])
        for spec in specs:
            written.append(
                store.upsert_model(
                    key=spec.key,
                    provider_id=provider.id,
                    display_name=spec.display_name,
                    context_window=spec.context_window,
                    max_output=spec.max_output,
                    input_price=spec.input_price,
                    output_price=spec.output_price,
                    capabilities=spec.capabilities,
                    source=ModelSource.BUILTIN,
                    sort_order=spec.sort_order,
                )
            )
    return written


def _provider_names(store: Store) -> dict[int, str]:
    return {
        int(row["id"]): str(row["name"])
        for row in store.conn.execute("SELECT id, name FROM provider")
    }


def _boundary_of(provider: str) -> WriteBoundary:
    # A provider with no code here runs nothing PEGASUS can vouch for.
    factory = registered().get(provider)
    return factory.write_boundary if factory else WriteBoundary.ADVISORY


def write_boundary(store: Store, model: Model | None) -> WriteBoundary:
    """How this model's file writes are held to a conversation's grants."""
    if model is None:
        return WriteBoundary.ADVISORY
    return _boundary_of(_provider_names(store).get(model.provider_id, ""))


def shell_available(store: Store, model: Model | None) -> bool:
    """Whether this model can list and search the repository with a shell."""
    if model is None:
        return True
    factory = registered().get(_provider_names(store).get(model.provider_id, ""))
    return factory.shell_available if factory else True


def options(store: Store, enabled_only: bool = True) -> list[ModelOption]:
    """Every model the picker should show, with its availability resolved.

    Availability is computed per provider rather than per model - it depends on
    an SDK and a credential, neither of which varies by model - so a registry of
    twenty models costs one check per provider.
    """
    names = _provider_names(store)
    verdicts: dict[str, tuple[bool, str | None]] = {}

    out: list[ModelOption] = []
    for model in store.list_models(enabled_only=enabled_only):
        provider = names.get(model.provider_id, "")
        if provider not in verdicts:
            try:
                client = client_for(provider)
            except ProviderUnavailable as exc:
                verdicts[provider] = (False, str(exc))
            else:
                reason = client.unavailable_reason()
                verdicts[provider] = (reason is None, reason)
            sealed = _sealed(provider, store.tier)
            if sealed:
                verdicts[provider] = (False, sealed)
        ok, reason = verdicts[provider]
        out.append(
            ModelOption(model=model, provider=provider, available=ok, reason=reason, tier=store.tier)
        )
    return out


def resolve(store: Store, key: str) -> tuple[Model, ModelClient]:
    """The model and the client that can answer for it.

    Raises rather than substituting a working model for a broken one. Silently
    answering as a different model than the person selected would make the
    transcript say something untrue about who said what, which is the one thing
    the conversation layer must never do.
    """
    model = store.find_model(key)
    if model is None:
        raise ProviderUnavailable(f"no model {key!r} in the registry")
    if not model.enabled:
        raise ProviderUnavailable(f"model {key!r} is disabled")

    row = store.conn.execute(
        "SELECT name FROM provider WHERE id = ?", (model.provider_id,)
    ).fetchone()
    if row is None:
        raise ProviderUnavailable(f"model {key!r} has no provider")

    client = client_for(str(row["name"]))
    reason = client.unavailable_reason()
    if reason:
        raise ProviderUnavailable(f"{key}: {reason}")
    return model, client


def default_model(store: Store) -> Model | None:
    """What a new thread starts on.

    An available model wins over an unavailable one regardless of sort order:
    starting every new conversation on something that cannot answer would make
    the product look broken on first run. Within that, the registry's own order
    decides.
    """
    available = [o for o in options(store) if o.available]
    if available:
        return available[0].model
    listed = store.list_models(enabled_only=True)
    return listed[0] if listed else None
