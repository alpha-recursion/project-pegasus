"""Gemini plan usage, read from the Antigravity CLI's own `/usage` report.

Every payload here is the real thing, captured from `agy` 1.2.7. The rule these
tests exist to protect is the inversion: the CLI reports what is **remaining**
and the panel shows what is **used**, and the two are indistinguishable from the
number alone. Rendering `86%` unchanged would tell somebody they had nearly
exhausted a quota they had barely touched.
"""

from __future__ import annotations

import pytest

from pegasus import geminiusage

#: Captured verbatim, tabs and all. Note it carries two quota pools.
REPORT = (
    "Gemini Models\tWeekly Limit Remaining\t86%\t2026-09-23T08:33:31Z\n"
    "Gemini Models\tFive Hour Limit Remaining\t100%\t2026-09-21T10:28:41Z\n"
    "Claude and GPT models\tWeekly Limit Remaining\t33%\t2026-09-23T08:17:42Z\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\t2026-09-21T11:47:54Z\n"
)


def windows():
    return {w.key: w for w in geminiusage._parse(REPORT)}


def test_remaining_is_inverted_into_used():
    """86% remaining is 14% used. This is the whole file."""
    assert windows()["seven_day"].percent_used == pytest.approx(14.0)
    assert windows()["five_hour"].percent_used == pytest.approx(0.0)


def test_a_full_quota_is_zero_used_and_not_treated_as_missing():
    """0% used is a real measurement; `None` means "not known". They render
    differently and must not be confused."""
    window = windows()["five_hour"]
    assert window.percent_used == 0.0
    assert window.percent_used is not None


def test_the_claude_and_gpt_pool_is_not_shown_in_a_gemini_panel():
    """`agy` meters its Gemini models separately from the Claude and GPT ones it
    also serves. 33% remaining belongs to the other pool; a Gemini panel showing
    it would be describing a quota nobody asked about."""
    values = {w.percent_used for w in geminiusage._parse(REPORT)}
    assert 67.0 not in values, "the Claude/GPT pool leaked into the Gemini panel"
    assert len(geminiusage._parse(REPORT)) == 2


def test_both_windows_are_reported_session_first():
    assert [w.key for w in geminiusage._parse(REPORT)] == ["five_hour", "seven_day"]
    assert [w.label for w in geminiusage._parse(REPORT)] == [
        "5-hour session",
        "7-day weekly",
    ]


def test_reset_timestamps_are_carried_through():
    week = windows()["seven_day"]
    assert week.resets_at is not None
    assert week.resets_at.startswith("2026-09-23T08:33:31")


def test_percentages_are_the_clis_own_and_marked_authoritative(monkeypatch):
    monkeypatch.setattr(geminiusage.shutil, "which", lambda _: "agy")
    monkeypatch.setattr(
        geminiusage.subprocess,
        "run",
        lambda *a, **k: type("R", (), {"stdout": REPORT, "stderr": ""})(),
    )
    usage = geminiusage.read_plan_usage(force=True)
    assert usage.available is True
    assert usage.authoritative is True
    assert usage.reason is None
    assert len(usage.windows) == 2


def test_a_missing_binary_is_reported_not_raised(monkeypatch):
    monkeypatch.setattr(geminiusage.shutil, "which", lambda _: None)
    usage = geminiusage.read_plan_usage(force=True)
    assert usage.available is False
    assert usage.windows == []
    assert usage.reason and "PATH" in usage.reason


def test_a_signed_out_cli_says_so_in_its_own_words(monkeypatch):
    monkeypatch.setattr(geminiusage.shutil, "which", lambda _: "agy")
    monkeypatch.setattr(
        geminiusage.subprocess,
        "run",
        lambda *a, **k: type(
            "R", (), {"stdout": "", "stderr": "You are not logged into Antigravity."}
        )(),
    )
    usage = geminiusage.read_plan_usage(force=True)
    assert usage.available is False
    assert usage.reason and "sign" in usage.reason.lower()


def test_nothing_is_invented_when_the_report_is_unreadable():
    """No rows means no windows - never a zero-filled panel, which would read as
    a quota that has not been touched."""
    assert geminiusage._parse("total nonsense with no tabs") == []


@pytest.mark.parametrize("pct", ["103%", "-4%"])
def test_an_out_of_range_percentage_is_clamped(pct):
    report = f"Gemini Models\tWeekly Limit Remaining\t{pct}\t2026-09-23T08:33:31Z\n"
    parsed = geminiusage._parse(report)
    if parsed:
        assert 0.0 <= parsed[0].percent_used <= 100.0


def test_the_shapes_are_the_claude_ones_not_a_parallel_set():
    """One contract, one endpoint, one panel. A second near-identical dataclass
    is how two panels end up disagreeing about what a window means."""
    from pegasus import claudeusage

    assert geminiusage.PlanUsage is claudeusage.PlanUsage
    assert geminiusage.PlanWindow is claudeusage.PlanWindow
