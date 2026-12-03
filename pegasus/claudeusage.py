"""Claude *plan* consumption — the account, not this conversation.

The percentage comes from the CLI itself
----------------------------------------
``claude --print /usage`` answers with the same figures the Claude app shows::

    Current session: 83% used · resets Sep 16, 10:10pm (Asia/Kolkata)
    Current week (all models): 20% used · resets Sep 22, 9:29am (Asia/Kolkata)

That is the authoritative number and it is free: the CLI reports
``total_cost_usd: 0``, ``num_turns: 0`` and zero tokens, because it is a local
command rather than a model call. It also uses the CLI's own session, so nothing
here ever reads, stores or transmits a credential.

**It cannot be derived.** Summing tokens from the transcripts gives 3.1M in the
session window and 18.6M in the week, which against the CLI's 83%/20% implies
two ceilings an order of magnitude apart — Claude weights consumption by model
tier (an Opus turn costs far more of the plan than a Sonnet one) rather than
counting raw tokens. So a token total against any single ceiling is not an
approximation of this figure; it is a different measurement that happens to be
a percentage. Earlier versions of this module did exactly that, and reported
61% while the account was really at 83%.

Three further sources feed the surrounding detail, and keeping them apart is the
whole point:

1. **Measured consumption** — ``~/.claude/projects/<slug>/<session>.jsonl``.
   Claude Code writes one transcript per session and every assistant line
   carries the real ``message.usage`` the API returned. Summing these covers
   *every* Claude Code session on the machine, which is the scope a plan limit
   is rated against. This is the numerator, and it is measured, not estimated.

2. **Window boundaries** — the CLI's ``rate_limit_event``. Captured from the
   real binary (2.1.236)::

       {"type":"rate_limit_event","rate_limit_info":{
           "status":"allowed","resetsAt":1789576800,
           "rateLimitType":"five_hour","isUsingOverage":false}}

   It gives which window is in force and when it resets. It does **not** give a
   consumed-versus-allowed figure.

3. **Plan identity** — ``~/.claude/.credentials.json`` carries
   ``subscriptionType`` ("pro") and ``rateLimitTier``. Read for labelling only;
   no token is ever read, logged or sent anywhere by this module.

When the CLI cannot answer
-------------------------
If `claude` is missing, times out, or prints something this parser does not
recognise, `percent_used` stays `None` and the UI says "Unavailable". It is
never filled in from the token estimate: a number that is wrong in the same
units is worse than an honest gap, because it reads as authoritative.

This module never reports conversation telemetry. What one thread spent lives in
Pegasus's own `message` table and is served separately — mixing the two would
make a per-thread number look like an account-level one.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import config, proc

#: The two windows Claude rates a subscription on.
WINDOWS: dict[str, tuple[str, timedelta]] = {
    "five_hour": ("5-hour session", timedelta(hours=5)),
    "seven_day": ("7-day weekly", timedelta(days=7)),
}

#: Re-reading 250MB of transcripts on every poll would make this panel the most
#: expensive thing on the page. Invalidated by the newest mtime in the tree, so
#: a fresh turn is picked up at once and an idle minute costs one stat() per file.
CACHE_SECONDS = 15.0

#: Where the CLI's last-seen rate-limit snapshot is kept. A cache of somebody
#: else's state, so it lives beside Pegasus's other state and never in the
#: database: it has no history worth migrating and is rebuilt by the next turn.
SNAPSHOT_NAME = "claude-rate-limit.json"


@dataclass
class PlanWindow:
    """One rating window's consumption against the plan."""

    key: str
    label: str
    #: Measured from the transcripts. Always real.
    used_tokens: int
    #: Operator-supplied ceiling. None when nobody has set one.
    limit_tokens: int | None
    #: None whenever there is no authoritative denominator. Never defaulted to
    #: zero: "no data" and "none used" are opposite claims.
    percent_used: float | None
    #: ISO timestamp the window rolls over, from `rate_limit_event`. Drives a
    #: live countdown. None when that event has not been seen for this window.
    resets_at: str | None
    #: The CLI's own phrasing ("Sep 22, 9:29am (Asia/Kolkata)"), shown when no
    #: timestamp is available to count down from.
    resets_text: str | None
    #: The CLI's own word: "allowed", or why not.
    status: str | None
    messages: int
    sessions: int
    since: str


@dataclass
class PlanUsage:
    available: bool
    reason: str | None
    #: "pro", "max", … purely for labelling.
    plan: str | None
    #: True once a real quota source exists. False means percentages are only
    #: as good as the configured ceilings, and the UI must say so.
    authoritative: bool
    windows: list[PlanWindow] = field(default_factory=list)
    generated_at: str = ""
    #: When the underlying transcripts were last scanned, for "last updated".
    measured_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class _Cached:
    at: float = 0.0
    newest_mtime: float = 0.0
    totals: dict[str, dict[str, int]] = field(default_factory=dict)
    measured_at: str = ""


_CACHE = _Cached()
_CACHE_LOCK = threading.Lock()


def claude_home(account: Any = None) -> Path:
    """Where the CLI keeps its state.

    For an account with a login folder of its own (pegasus/accounts.py), that
    folder: it is what the CLI is handed as `CLAUDE_CONFIG_DIR`, so its
    transcripts and plan live there. Otherwise `CLAUDE_CONFIG_DIR`, else
    `~/.claude`. Read at call time so tests can move it."""
    folder = getattr(account, "folder", None)
    if folder is not None:
        return Path(folder)
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(override) if override else Path.home() / ".claude"


# ── The CLI's rate-limit snapshot ──────────────────────────────────────────


def _snapshot_path(account_key: str | None = None) -> Path:
    """One snapshot per account: a window belongs to a login, and two accounts'
    reset times are unrelated. No key is the pre-accounts single file."""
    if not account_key:
        return config.home() / SNAPSHOT_NAME
    from . import accounts

    try:
        tier = accounts.get(account_key).tier
    except (KeyError, RuntimeError):
        tier = "personal"
    return accounts.accounts_root(tier) / f"{account_key}.rate-limit.json"


def record_rate_limit(info: dict[str, Any], account_key: str | None = None) -> None:
    """Remember the CLI's last `rate_limit_info`.

    Called from the Claude Code provider as turns stream. Every failure is
    swallowed: a dashboard nicety must never be able to fail a conversation.
    """
    try:
        kind = info.get("rateLimitType")
        if not isinstance(kind, str):
            return
        path = _snapshot_path(account_key)
        current: dict[str, Any] = {}
        if path.exists():
            try:
                current = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                current = {}
        # Merge, never replace. An event that omits a field - or carries one
        # this code cannot parse - must not erase what a previous event already
        # established. Overwriting wholesale meant one status-only update wiped
        # the reset time the panel exists to show, and the panel then reported
        # "Reset time unknown" about a window it had already been told about.
        previous = current.get(kind) or {}
        entry = dict(previous) if isinstance(previous, dict) else {}
        resets_at = _iso_from_epoch(info.get("resetsAt"))
        if resets_at is not None:
            entry["resets_at"] = resets_at
        if isinstance(info.get("status"), str):
            entry["status"] = info["status"]
        if "isUsingOverage" in info:
            entry["using_overage"] = bool(info["isUsingOverage"])
        entry["observed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        entry.setdefault("resets_at", None)
        entry.setdefault("status", None)
        current[kind] = entry
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(current, indent=1), encoding="utf-8")
    except Exception:
        return


def _read_snapshot(account_key: str | None = None) -> dict[str, Any]:
    try:
        return json.loads(_snapshot_path(account_key).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _iso_from_epoch(value: Any) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError):
        return None


# ── The CLI's own usage report ─────────────────────────────────────────────

#: `claude --print /usage` takes about 3.5s (CLI start-up), which is far too slow
#: for a dashboard poll. The answer moves in single percentage points, so a
#: minute-old reading is still a true one.
REPORT_CACHE_SECONDS = 60.0
REPORT_TIMEOUT_SECONDS = 25.0

#: "Current session: 83% used · resets Sep 16, 10:10pm (Asia/Kolkata)"
#: Deliberately loose about the separator and the tail: the percentage and which
#: window it belongs to are what matter, and a CLI release is free to reword the
#: rest. Anything unrecognised yields None rather than a guess (Risk 10).
_SESSION_RE = re.compile(r"current\s+session\s*:?\s*(\d+(?:\.\d+)?)\s*%", re.I)
_WEEK_RE = re.compile(r"current\s+week[^:\n]*:?\s*(\d+(?:\.\d+)?)\s*%", re.I)
_RESETS_RE = re.compile(r"resets?\s+([^\n·]+?)\s*$", re.I)


@dataclass
class _Report:
    at: float = 0.0
    percent: dict[str, float] = field(default_factory=dict)
    resets_text: dict[str, str] = field(default_factory=dict)
    ok: bool = False
    reason: str | None = None


_REPORT = _Report()
_REPORT_LOCK = threading.Lock()
#: One cached report per account key; `_REPORT` is the no-account one.
_REPORTS: dict[str, _Report] = {}


def read_cli_report(force: bool = False, account: Any = None) -> _Report:
    """Ask the CLI what the plan is at - for one account's login.

    Free and credential-free: `/usage` is a local command, so the CLI reports
    zero tokens, zero turns and zero cost for it, and it authenticates with its
    own session rather than anything this process holds.

    It runs with the account's environment (`accounts.account_env`): its own
    folder, and never the enclosing Claude Code session's login. Before
    accounts it ran with this process's raw environment, so inside the Claude
    desktop app it could report on the host's login rather than Pegasus's.
    """
    with _REPORT_LOCK:
        report = _REPORTS.setdefault(account.key, _Report()) if account is not None else _REPORT
        if not force and report.ok and (time.monotonic() - report.at) < REPORT_CACHE_SECONDS:
            return report

    binary = shutil.which("claude")
    if not binary:
        with _REPORT_LOCK:
            report.ok = False
            report.reason = "The `claude` CLI is not on PATH."
            report.at = time.monotonic()
        return report

    env = None
    if account is not None:
        from . import accounts

        env, _ = accounts.account_env(account)
    result = proc.run([binary, "--print", "/usage"], timeout=REPORT_TIMEOUT_SECONDS, env=env)
    text = (result.stdout or "") + "\n" + (result.stderr or "")

    percent: dict[str, float] = {}
    resets: dict[str, str] = {}
    for key, pattern in (("five_hour", _SESSION_RE), ("seven_day", _WEEK_RE)):
        for line in text.splitlines():
            match = pattern.search(line)
            if not match:
                continue
            percent[key] = min(100.0, float(match.group(1)))
            tail = _RESETS_RE.search(line)
            if tail:
                resets[key] = tail.group(1).strip()
            break

    if not percent:
        # Report what actually went wrong rather than a flat "unavailable":
        # a timeout, a missing login and a reworded output need different fixes.
        if result.timed_out:
            reason: str | None = "The `claude` CLI did not answer in time."
        elif result.error:
            reason = f"Could not run the `claude` CLI: {result.error}"
        elif "login" in text.lower() or "authenticat" in text.lower():
            reason = "The `claude` CLI is not logged in."
        else:
            reason = "The `claude` CLI reported usage in a format this build does not recognise."
    else:
        reason = None

    with _REPORT_LOCK:
        report.at = time.monotonic()
        report.percent = percent
        report.resets_text = resets
        report.ok = bool(percent)
        report.reason = reason
    return report


def _plan_label(home: Path) -> str | None:
    """The subscription's name, for the panel heading.

    Only `subscriptionType` is read. The file beside it holds OAuth tokens;
    nothing here touches, stores or transmits them.
    """
    try:
        raw = json.loads((home / ".credentials.json").read_text(encoding="utf-8"))
        oauth = raw.get("claudeAiOauth") or {}
        plan = oauth.get("subscriptionType")
        return plan if isinstance(plan, str) else None
    except (OSError, ValueError, AttributeError):
        return None


# ── Measured consumption ───────────────────────────────────────────────────


def read_plan_usage(
    limits: dict[str, int | None] | None = None,
    now: datetime | None = None,
    home: Path | None = None,
    force: bool = False,
    account: Any = None,
) -> PlanUsage:
    """Account-level consumption for both rating windows.

    The percentage is whatever the CLI reports and nothing else. `limits` is an
    optional operator-set token ceiling used only to annotate the measured
    token counts; it never produces a percentage.

    `force` skips the report cache — what the refresh button asks for.
    """
    now = now or datetime.now(timezone.utc)
    root = (home or claude_home(account))
    projects = root / "projects"
    limits = limits or {}

    if not projects.is_dir():
        return PlanUsage(
            available=False,
            reason=f"No Claude Code sessions found at {projects}.",
            plan=None,
            authoritative=False,
            generated_at=now.isoformat(timespec="seconds"),
        )

    totals, measured_at = _totals(projects, now)
    key = getattr(account, "key", None)
    snapshot = _read_snapshot(key)
    report = read_cli_report(force=force, account=account) if account is not None else read_cli_report(force=force)

    windows: list[PlanWindow] = []
    for key, (label, span) in WINDOWS.items():
        seen = snapshot.get(key) or {}
        used = totals.get(key, {})
        limit = limits.get(key)
        windows.append(
            PlanWindow(
                key=key,
                label=label,
                used_tokens=used.get("billable", 0),
                limit_tokens=limit if isinstance(limit, int) and limit > 0 else None,
                # The CLI's figure or nothing. Never the token estimate: it is a
                # different measurement, not a rougher version of this one.
                percent_used=report.percent.get(key),
                resets_at=seen.get("resets_at"),
                resets_text=report.resets_text.get(key),
                status=seen.get("status"),
                messages=used.get("messages", 0),
                sessions=used.get("sessions", 0),
                since=(now - span).isoformat(timespec="seconds"),
            )
        )

    return PlanUsage(
        available=True,
        # Surfaced even when the windows carry measured detail, so "no
        # percentage" always comes with the reason there isn't one.
        reason=report.reason,
        plan=_plan_label(root),
        authoritative=report.ok,
        windows=windows,
        generated_at=now.isoformat(timespec="seconds"),
        measured_at=measured_at,
    )


def _totals(projects: Path, now: datetime) -> tuple[dict[str, dict[str, int]], str]:
    week_start = now - WINDOWS["seven_day"][1]
    candidates = _candidate_files(projects, week_start)
    newest = max((f.stat().st_mtime for f in candidates), default=0.0)

    with _CACHE_LOCK:
        if (
            _CACHE.totals
            and newest == _CACHE.newest_mtime
            and (time.monotonic() - _CACHE.at) < CACHE_SECONDS
        ):
            return _CACHE.totals, _CACHE.measured_at

    cutoffs = {key: now - span for key, (_, span) in WINDOWS.items()}
    acc = {key: {"billable": 0, "messages": 0} for key in WINDOWS}
    seen: dict[str, set[str]] = {key: set() for key in WINDOWS}

    for path in candidates:
        _scan(path, cutoffs, acc, seen)

    for key in WINDOWS:
        acc[key]["sessions"] = len(seen[key])

    measured_at = now.isoformat(timespec="seconds")
    with _CACHE_LOCK:
        _CACHE.at = time.monotonic()
        _CACHE.newest_mtime = newest
        _CACHE.totals = acc
        _CACHE.measured_at = measured_at
    return acc, measured_at


def _candidate_files(root: Path, week_start: datetime) -> list[Path]:
    """Transcripts that could hold a turn inside the widest window.

    One last written before the window opened cannot contain a turn inside it,
    so it is never opened. That is what keeps a 250MB tree to a sub-second scan.
    """
    cutoff = week_start.timestamp()
    out: list[Path] = []
    for path in root.rglob("*.jsonl"):
        try:
            if path.stat().st_mtime >= cutoff:
                out.append(path)
        except OSError:
            continue
    return out


def _scan(
    path: Path,
    cutoffs: dict[str, datetime],
    acc: dict[str, dict[str, int]],
    seen: dict[str, set[str]],
) -> None:
    """Fold one transcript into the windows it touches.

    Every failure is skipped rather than raised: a transcript being written
    concurrently, a partial line, or a shape a future CLI introduces must not
    take the dashboard down. Unreadable means "not counted", never an error page.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return

    for line in text.splitlines():
        if '"usage"' not in line:  # cheap reject before parsing
            continue
        try:
            record = json.loads(line)
        except (ValueError, TypeError):
            continue
        if record.get("type") != "assistant":
            continue
        stamp = record.get("timestamp")
        if not isinstance(stamp, str):
            continue
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)

        usage = (record.get("message") or {}).get("usage") or {}
        if not isinstance(usage, dict):
            continue

        # Cache *reads* are excluded: they are the discounted path and dwarf
        # everything else by two orders of magnitude, so including them would
        # make the figure describe caching rather than consumption.
        billable = (
            _int(usage.get("input_tokens"))
            + _int(usage.get("output_tokens"))
            + _int(usage.get("cache_creation_input_tokens"))
        )
        session = str(record.get("sessionId") or path.stem)

        for key, cutoff in cutoffs.items():
            if when <= cutoff:
                continue
            acc[key]["billable"] += billable
            acc[key]["messages"] += 1
            seen[key].add(session)


def _int(value: Any) -> int:
    return value if isinstance(value, int) else 0
