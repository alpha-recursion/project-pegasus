"""Plan consumption: the CLI's percentage, or none at all.

The rule these tests exist to hold: `percent_used` is whatever
`claude --print /usage` reported, and otherwise `None`. It is never derived
from the token totals. Those totals are real but they measure a *different*
thing — Claude weights the plan by model tier, so 3.1M tokens in the session
window and 18.6M in the week correspond to 83% and 20%, ratios no single
token ceiling can produce. `None` and `0` are also opposite claims here, and a
panel that renders them alike lies on the day it matters.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from pegasus import claudeusage


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """Clear both caches and never shell out to the real `claude` binary.

    A test that ran the CLI would be slow, non-deterministic, and would report
    whatever this machine's plan happens to be — so the default is "the CLI said
    nothing", and a test that cares says otherwise via `cli_says`.
    """
    claudeusage._CACHE.__init__()  # type: ignore[misc]
    claudeusage._REPORT.__init__()  # type: ignore[misc]
    monkeypatch.setattr(
        claudeusage,
        "read_cli_report",
        lambda force=False: claudeusage._Report(ok=False, reason="stubbed in tests"),
    )
    yield
    claudeusage._CACHE.__init__()  # type: ignore[misc]
    claudeusage._REPORT.__init__()  # type: ignore[misc]


@pytest.fixture
def cli_says(monkeypatch):
    """Pin what `claude --print /usage` returned, without running it."""
    def install(percent=None, resets=None, ok=True, reason=None):
        report = claudeusage._Report(
            at=0.0, percent=percent or {}, resets_text=resets or {},
            ok=ok, reason=reason,
        )
        monkeypatch.setattr(claudeusage, "read_cli_report", lambda force=False: report)
    return install


def write_session(home, session_id, entries):
    """Write a transcript in the shape the real CLI produces."""
    project = home / "projects" / "some-repo"
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{session_id}.jsonl"
    lines = []
    for when, usage in entries:
        lines.append(json.dumps({
            "type": "assistant",
            "timestamp": when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "sessionId": session_id,
            "message": {"model": "claude-sonnet-5", "usage": usage},
        }))
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


USAGE = {
    "input_tokens": 100,
    "output_tokens": 400,
    "cache_read_input_tokens": 900_000,
    "cache_creation_input_tokens": 500,
}


def test_no_cli_answer_means_no_percentage(tmp_path, cli_says):
    """Not zero, and never inferred from the token totals."""
    now = datetime.now(timezone.utc)
    write_session(tmp_path, "s1", [(now - timedelta(minutes=5), USAGE)])
    cli_says(ok=False, reason="The `claude` CLI is not on PATH.")

    usage = claudeusage.read_plan_usage(now=now, home=tmp_path)

    assert usage.available is True
    assert usage.authoritative is False
    assert usage.reason == "The `claude` CLI is not on PATH."
    for window in usage.windows:
        assert window.percent_used is None, f"{window.key} invented a percentage"
    # The measured half is still real and still reported.
    assert usage.windows[0].used_tokens == 1000


def test_the_percentage_is_the_cli_figure_verbatim(tmp_path, cli_says):
    """Even a token ceiling must not override or fabricate it."""
    now = datetime.now(timezone.utc)
    write_session(tmp_path, "s1", [(now - timedelta(minutes=5), USAGE)])
    cli_says(
        percent={"five_hour": 83.0, "seven_day": 20.0},
        resets={"seven_day": "Sep 22, 9:29am (Asia/Kolkata)"},
    )

    usage = claudeusage.read_plan_usage(limits={"five_hour": 4}, now=now, home=tmp_path)
    by_key = {w.key: w for w in usage.windows}

    assert usage.authoritative is True
    # 1000 tokens against a ceiling of 4 would be 25000%; the CLI said 83.
    assert by_key["five_hour"].percent_used == 83.0
    assert by_key["seven_day"].percent_used == 20.0
    assert by_key["seven_day"].resets_text == "Sep 22, 9:29am (Asia/Kolkata)"


#: Verbatim from CLI 2.1.236. The parser is pinned to this, not to a guess.
REAL_CLI_OUTPUT = """You are currently using your subscription to power your Claude Code usage

Current session: 83% used · resets Sep 16, 10:10pm (Asia/Kolkata)
Current week (all models): 20% used · resets Sep 22, 9:29am (Asia/Kolkata)

What's contributing to your limits usage?
Last 24h · 895 requests · 11 sessions
"""


def test_the_cli_output_is_parsed_from_its_real_shape():
    session = claudeusage._SESSION_RE.search(REAL_CLI_OUTPUT)
    week = claudeusage._WEEK_RE.search(REAL_CLI_OUTPUT)

    assert session and float(session.group(1)) == 83.0
    assert week and float(week.group(1)) == 20.0

    # The reset wording is carried through verbatim rather than reformatted.
    for line in REAL_CLI_OUTPUT.splitlines():
        if claudeusage._WEEK_RE.search(line):
            tail = claudeusage._RESETS_RE.search(line)
            assert tail and tail.group(1).strip() == "Sep 22, 9:29am (Asia/Kolkata)"
            break
    else:
        raise AssertionError("the weekly line was not found")


def test_unrecognised_cli_output_yields_no_percentage():
    """A reworded release must produce a gap, not a wrong number (Risk 10)."""
    assert claudeusage._SESSION_RE.search("Usage: lots") is None
    assert claudeusage._WEEK_RE.search("you have used some of your plan") is None


def test_cache_reads_are_excluded_from_consumption(tmp_path):
    """900K of cache reads against 1000 billable: including them would make the
    figure describe caching rather than what the plan is rated on."""
    now = datetime.now(timezone.utc)
    write_session(tmp_path, "s1", [(now - timedelta(minutes=1), USAGE)])

    usage = claudeusage.read_plan_usage(now=now, home=tmp_path)

    assert usage.windows[0].used_tokens == 1000  # 100 + 400 + 500, not 901_000


def test_turns_outside_the_window_are_not_counted(tmp_path):
    now = datetime.now(timezone.utc)
    write_session(tmp_path, "old", [(now - timedelta(days=9), USAGE)])
    write_session(tmp_path, "midweek", [(now - timedelta(hours=6), USAGE)])
    write_session(tmp_path, "recent", [(now - timedelta(minutes=30), USAGE)])

    usage = claudeusage.read_plan_usage(now=now, home=tmp_path)
    by_key = {w.key: w for w in usage.windows}

    # 9 days ago is outside both. 6 hours ago is inside the week but past the
    # 5-hour window. 30 minutes ago is inside both.
    assert by_key["five_hour"].used_tokens == 1000
    assert by_key["five_hour"].sessions == 1
    assert by_key["seven_day"].used_tokens == 2000
    assert by_key["seven_day"].sessions == 2


def test_no_claude_install_is_reported_not_faked(tmp_path):
    """"Not connected" is a different claim from "nothing used"."""
    usage = claudeusage.read_plan_usage(home=tmp_path / "absent")

    assert usage.available is False
    assert usage.reason
    assert usage.windows == []


def test_the_reset_time_comes_from_the_cli_not_from_a_guess(tmp_path, monkeypatch, pegasus_home):
    """`resets_at` is only ever what the CLI reported. Unknown stays unknown."""
    now = datetime.now(timezone.utc)
    write_session(tmp_path, "s1", [(now - timedelta(minutes=5), USAGE)])

    before = claudeusage.read_plan_usage(now=now, home=tmp_path)
    assert all(w.resets_at is None for w in before.windows)

    # The exact payload the real binary emits (CLI 2.1.236).
    claudeusage.record_rate_limit({
        "status": "allowed",
        "resetsAt": 1789576800,
        "rateLimitType": "five_hour",
        "isUsingOverage": False,
    })
    claudeusage._CACHE.__init__()  # type: ignore[misc]

    after = claudeusage.read_plan_usage(now=now, home=tmp_path)
    by_key = {w.key: w for w in after.windows}

    assert by_key["five_hour"].resets_at == "2026-09-16T16:40:00+00:00"
    assert by_key["five_hour"].status == "allowed"
    # The CLI said nothing about the weekly window, so neither do we.
    assert by_key["seven_day"].resets_at is None


def test_recording_a_malformed_rate_limit_never_raises(pegasus_home):
    """A dashboard nicety must not be able to fail a conversation turn."""
    for junk in ({}, {"rateLimitType": None}, {"rateLimitType": "five_hour", "resetsAt": "soon"}):
        claudeusage.record_rate_limit(junk)


def test_a_partial_event_does_not_erase_a_known_reset_time(tmp_path, pegasus_home):
    """Merge, never replace.

    A status-only update once clobbered the reset time with null, so the panel
    reported "Reset time unknown" about a window the CLI had already described.
    """
    now = datetime.now(timezone.utc)
    write_session(tmp_path, "s1", [(now - timedelta(minutes=5), USAGE)])

    claudeusage.record_rate_limit({
        "status": "allowed", "resetsAt": 1789576800, "rateLimitType": "five_hour",
    })
    # A later event with no usable `resetsAt` — exactly what wiped it before.
    claudeusage.record_rate_limit({"rateLimitType": "five_hour", "status": "warning"})
    claudeusage._CACHE.__init__()  # type: ignore[misc]

    window = next(
        w for w in claudeusage.read_plan_usage(now=now, home=tmp_path).windows
        if w.key == "five_hour"
    )
    assert window.resets_at == "2026-09-16T16:40:00+00:00", "a partial event erased it"
    assert window.status == "warning", "the field that *was* present should update"


def test_a_corrupt_snapshot_degrades_to_unknown(tmp_path, pegasus_home):
    now = datetime.now(timezone.utc)
    write_session(tmp_path, "s1", [(now - timedelta(minutes=5), USAGE)])
    pegasus_home.mkdir(parents=True, exist_ok=True)
    (pegasus_home / claudeusage.SNAPSHOT_NAME).write_text("{ not json", encoding="utf-8")

    usage = claudeusage.read_plan_usage(now=now, home=tmp_path)

    assert usage.available is True
    assert all(w.resets_at is None for w in usage.windows)


def test_an_unreadable_transcript_is_skipped_not_fatal(tmp_path):
    now = datetime.now(timezone.utc)
    write_session(tmp_path, "good", [(now - timedelta(minutes=5), USAGE)])
    bad = tmp_path / "projects" / "some-repo" / "broken.jsonl"
    bad.write_text("not json at all\n{\"type\":\"assistant\"}\n", encoding="utf-8")

    usage = claudeusage.read_plan_usage(now=now, home=tmp_path)

    assert usage.available is True
    assert usage.windows[0].used_tokens == 1000
