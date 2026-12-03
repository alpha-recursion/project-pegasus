"""Keeping a usage panel instant, when the figures behind it are not.

Both plan readers answer by running a vendor CLI, and measured on this machine
that costs **2.5s for `claude` and 8.5s for `agy`**. The panels polled every
120s against a 15s cache, so almost every poll paid the full price, and
expanding a panel always did - which is the several seconds of skeleton this
module exists to remove.

Three things together make it instant:

  * **The answer is kept on disk**, so it survives a dashboard restart. An
    in-memory cache is empty exactly when somebody first opens the page, which
    is the moment they are watching.
  * **A stale answer is served immediately and refreshed behind it.** Waiting
    8.5s to replace figures that were right three minutes ago is worse than
    showing them and correcting them a moment later. Only a *missing* answer
    blocks, because there is nothing truthful to show instead.
  * **The fresh window is minutes, not seconds.** A subscription's consumption
    does not move meaningfully in fifteen seconds, and the refresh button is
    there for the moment somebody wants certainty.

What this never does is invent a figure. A cache miss with no stored answer
blocks and reports whatever the CLI says, including that it failed; nothing
here fills a gap with a plausible number.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import config

#: How long an answer is treated as current. Chosen above the panel's 120s poll
#: so an ordinary poll is served from memory and starts no refresh at all.
FRESH_SECONDS = 180.0


@dataclass
class _Entry:
    at: float
    payload: dict[str, Any]


class UsageCache:
    """One provider's last known plan usage, cached across processes."""

    def __init__(
        self, name: str, fresh_seconds: float = FRESH_SECONDS, tier: str = "personal"
    ) -> None:
        self.name = name
        self.fresh_seconds = fresh_seconds
        #: Whose folder the cache file lives in: one account's usage is that
        #: tier's data, and wiping Work must take it along.
        self.tier = tier
        self._lock = threading.Lock()
        self._entry: _Entry | None = None
        self._refreshing = False

    # ---- storage ----------------------------------------------------------

    def _path(self):
        return config.tier_home(self.tier) / f"usage-{self.name}.json"

    def _load(self) -> _Entry | None:
        if self._entry is not None:
            return self._entry
        try:
            blob = json.loads(self._path().read_text(encoding="utf-8"))
            payload = blob["payload"]
            if isinstance(payload, dict):
                self._entry = _Entry(at=float(blob.get("at") or 0.0), payload=payload)
        except (OSError, ValueError, KeyError, TypeError):
            # No cache, or one written by a build that shaped it differently.
            # Either way there is nothing to serve and the caller will compute.
            self._entry = None
        return self._entry

    def _store(self, payload: dict[str, Any]) -> None:
        entry = _Entry(at=time.time(), payload=payload)
        self._entry = entry
        try:
            path = self._path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"at": entry.at, "payload": payload}), encoding="utf-8"
            )
        except (OSError, TypeError, ValueError):
            # A cache that cannot be written is not a reason to fail a read.
            pass

    # ---- reading ----------------------------------------------------------

    def read(
        self, compute: Callable[[], Any], force: bool = False
    ) -> tuple[dict[str, Any], bool]:
        """The usage payload, plus whether it is being refreshed behind it.

        `compute` returns anything with `.as_dict()`. It is called on this
        thread only when there is nothing stored, or when `force` asks for it.
        """
        if force:
            payload = compute().as_dict()
            self._store(payload)
            return payload, False

        entry = self._load()
        if entry is None:
            payload = compute().as_dict()
            self._store(payload)
            return payload, False

        if (time.time() - entry.at) < self.fresh_seconds:
            return entry.payload, False

        # Stale: hand back what is known and bring it up to date behind the
        # answer. A failed refresh leaves the previous figures in place, which
        # is the right outcome - they were true when they were taken.
        self._refresh_soon(compute)
        return entry.payload, True

    def _refresh_soon(self, compute: Callable[[], Any]) -> None:
        with self._lock:
            if self._refreshing:
                # One refresh at a time. Several panels polling together must
                # not each spawn their own CLI.
                return
            self._refreshing = True

        def run() -> None:
            try:
                self._store(compute().as_dict())
            except Exception:
                # A background refresh must never take down the request that
                # started it, or the process it runs in.
                pass
            finally:
                with self._lock:
                    self._refreshing = False

        threading.Thread(target=run, name=f"usage-{self.name}", daemon=True).start()
