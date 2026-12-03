"""Personal and Work, kept apart (docs/PLAN-ACCOUNTS-AND-TIERS.md, phase 3.5b).

**A tier is where data is stored, not a label on it.** Work is a whole Pegasus
home of its own (`config.tier_home("work")`: its own database, accounts and
attachments), so Personal code cannot read Work data by forgetting a filter -
it never opens that database. `Store.tier` says which one a store is, and every
project read from it carries that tier.

The seal is two-way and has no override:

- a turn whose account is in another tier than its project is refused before
  any prompt is built (`accounts.account_for_turn`), and a provider with no
  account in the project's tier is refused rather than falling back to the
  machine's own login;
- the frozen orchestration layer (tasks, runs, agents) is Personal-only, so a
  Work store refuses to create a task (`Store.create_task`);
- a project's name and folder are unique across both tiers, so a request that
  names a project reaches exactly one store.

This module depends on nothing else in Pegasus, so every layer can raise and
recognise the same refusal.
"""

from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path

#: Kept in step with `config.TIERS`; repeated here so this module imports nothing.
TIERS: tuple[str, ...] = ("personal", "work")

#: Every refusal's message starts with this, so `userfacing.explain` can say
#: what happened in plain words without parsing anything else.
SEAL_PREFIX = "Tier seal: "

#: The tier the current API request is about, set by the API's tier router from
#: the project the request names (or `?tier=` for routes that name none). Read
#: by `opened()` to pick the database. Personal unless something says otherwise,
#: which is exactly today's behaviour.
current: ContextVar[str] = ContextVar("pegasus_tier", default="personal")

TIER_LABEL = {"personal": "Personal", "work": "Work"}


class TierRefused(Exception):
    """Something would cross between Personal and Work. Never overridable."""

    def __init__(self, reason: str) -> None:
        super().__init__(SEAL_PREFIX + reason)
        self.reason = reason


def check(tier: str) -> str:
    if tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r}; expected one of {', '.join(TIERS)}")
    return tier


def db_paths(personal_db: Path) -> dict[str, Path]:
    """Each tier's database, given the Personal one.

    Work's lives in a `work` folder beside it, which is `config.tier_home("work")`
    when the Personal database is the default `home()/pegasus.db` - so the scope
    hook, handed `--home <tier home>`, opens the same file the API does.
    """
    return {"personal": personal_db, "work": personal_db.parent / "work" / personal_db.name}
