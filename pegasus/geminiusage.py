"""Gemini *plan* consumption, from the Antigravity CLI's own quota report.

The sibling of [claudeusage.py](claudeusage.py), and deliberately much smaller.
Claude's figures have to be assembled - a percentage from the CLI, token totals
scanned out of transcripts, window boundaries from a rate-limit event. `agy`
answers the whole question in one command, so this module reads it and stops.

**The shapes are imported, not redefined.** `PlanWindow` and `PlanUsage` come
from `claudeusage`, so both providers serve one contract to one endpoint and one
panel. A parallel set of near-identical dataclasses is how two panels end up
disagreeing about what "resets" means.

## The report, as captured

`agy --print /usage` on CLI 1.2.7, tab-separated, four rows::

    Gemini Models          Weekly Limit Remaining      86%   2026-09-23T08:33:31Z
    Gemini Models          Five Hour Limit Remaining   100%  2026-09-21T10:28:41Z
    Claude and GPT models  Weekly Limit Remaining      33%   2026-09-23T08:17:42Z
    Claude and GPT models  Five Hour Limit Remaining   100%  2026-09-21T11:47:54Z

Two things about it are easy to get backwards and expensive to get wrong:

  * **It reports what is REMAINING, not what is used.** `86%` means 86% of the
    week is still available - 14% spent. The panel shows consumption, like
    Claude's, so every figure here is inverted on the way through. Rendering it
    unchanged would tell somebody they had nearly exhausted a quota they had
    barely touched, and the two readings are indistinguishable from the number
    alone.
  * **It covers two quota pools.** `agy` meters its Gemini models separately
    from the Claude and GPT ones it also serves. Only the Gemini rows belong in
    a panel labelled Gemini; summing them would invent a number that describes
    neither.

Like the Claude reader, this costs nothing: `/usage` is a local slash command,
so it reports zero tokens, zero turns and zero cost, and it authenticates
through the CLI's own session rather than anything this process holds.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .claudeusage import PlanUsage, PlanWindow
from .proc import hidden

#: The executable, matching the provider. Imported lazily inside the function
#: that needs it would be tidier, but this module is small enough that the
#: duplication is one word and the import cycle it avoids is real.
EXECUTABLE = "agy"

#: `/usage` is a local command, but the CLI still starts a language server to
#: answer it.
QUERY_TIMEOUT = 60

#: The report is stable for minutes at a time and a panel polls; this keeps a
#: dashboard from spawning the CLI on every read.
CACHE_SECONDS = 15.0

#: Which pool each panel is about. `agy` meters Gemini separately from the
#: Claude and GPT models it also serves.
GEMINI_POOL = "gemini models"

#: The CLI's window names, mapped onto the keys the panel already uses for
#: Claude so one component can render either.
WINDOW_KEYS: tuple[tuple[str, str, str], ...] = (
    ("five hour", "five_hour", "5-hour session"),
    ("weekly", "seven_day", "7-day weekly"),
)


@dataclass
class _Cached:
    at: float
    usage: PlanUsage


_lock = threading.Lock()
_cache: _Cached | None = None


def read_plan_usage(force: bool = False) -> PlanUsage:
    """The Gemini pool's consumption, as the CLI reports it.

    Never raises: a usage panel that can take down the page it decorates is a
    worse failure than a panel that says it does not know.
    """
    global _cache

    with _lock:
        if not force and _cache and (time.time() - _cache.at) < CACHE_SECONDS:
            return _cache.usage

    usage = _read()
    with _lock:
        _cache = _Cached(at=time.time(), usage=usage)
    return usage


def _read() -> PlanUsage:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    executable = shutil.which(EXECUTABLE)
    if not executable:
        return PlanUsage(
            available=False,
            reason=f"the `{EXECUTABLE}` CLI is not on PATH",
            plan=None,
            authoritative=False,
            generated_at=now,
            measured_at=now,
        )

    try:
        result = subprocess.run(
            [executable, "--print", "/usage"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=QUERY_TIMEOUT,
            **hidden(),
        )
    except subprocess.TimeoutExpired:
        return PlanUsage(
            available=False,
            reason=f"`{EXECUTABLE} /usage` did not answer within {QUERY_TIMEOUT}s",
            plan=None,
            authoritative=False,
            generated_at=now,
            measured_at=now,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return PlanUsage(
            available=False,
            reason=f"could not run `{EXECUTABLE} /usage`: {exc}",
            plan=None,
            authoritative=False,
            generated_at=now,
            measured_at=now,
        )

    windows = _parse(result.stdout or "")
    if not windows:
        blob = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
        # The CLI's own words when the session has lapsed, repeated rather than
        # summarised - it is the sentence that tells somebody what to do.
        if "not logged in" in blob or "login" in blob or "unauthenticated" in blob:
            reason = "Antigravity is not signed in. Run `agy` once and log in."
        else:
            reason = "the CLI reported no Gemini quota rows"
        return PlanUsage(
            available=False,
            reason=reason,
            plan=None,
            authoritative=False,
            generated_at=now,
            measured_at=now,
        )

    return PlanUsage(
        available=True,
        reason=None,
        plan=None,
        # The CLI's own percentages, not a ratio computed here.
        authoritative=True,
        windows=windows,
        generated_at=now,
        measured_at=now,
    )


def _parse(text: str) -> list[PlanWindow]:
    """The Gemini rows of `/usage`, as windows the panel can draw.

    Rows for the Claude and GPT pool are dropped rather than merged: they are a
    different quota, and a panel labelled Gemini must not show them.
    """
    by_key: dict[str, PlanWindow] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("\t") if p.strip()]
        if len(parts) < 3:
            continue
        pool, window_name = parts[0].lower(), parts[1].lower()
        if GEMINI_POOL not in pool:
            continue

        key = label = None
        for needle, mapped_key, mapped_label in WINDOW_KEYS:
            if needle in window_name:
                key, label = mapped_key, mapped_label
                break
        if key is None or label is None:
            continue

        match = re.search(r"(\d+(?:\.\d+)?)\s*%", parts[2])
        if not match:
            continue
        remaining = float(match.group(1))
        # The inversion. The CLI states what is left; the panel shows what is
        # gone. Clamped because a provider reporting 103% remaining should not
        # render as negative consumption.
        used = max(0.0, min(100.0, 100.0 - remaining))

        by_key[key] = PlanWindow(
            key=key,
            label=label,
            # `agy` reports a percentage and no token counts. Zero here is not a
            # measurement and the panel does not show it as one - it renders
            # `percent_used`, which is real.
            used_tokens=0,
            limit_tokens=None,
            percent_used=used,
            resets_at=_iso(parts[3]) if len(parts) > 3 else None,
            resets_text=None,
            status=None,
            messages=0,
            sessions=0,
            since="",
        )

    # Session first, then the week - the order the Claude panel uses, so the two
    # panels read the same way down the sidebar.
    return [by_key[k] for _, k, _ in WINDOW_KEYS if k in by_key]


def _iso(value: str) -> str | None:
    """The CLI's reset timestamp, normalised. None when it is not a time."""
    text = value.strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).isoformat(
            timespec="seconds"
        )
    except ValueError:
        return None
