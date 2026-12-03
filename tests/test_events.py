"""The run event log.

The point of these tests is the pair of rows that are otherwise lost: what was
tried and rejected, and why an approach was taken. Files on disk and commits are
free; those two exist only if something writes them down while the agent works.
"""

from __future__ import annotations

import pytest

from pegasus.enums import EventKind, ExitClass, ScopeMode
from pegasus.events import RunRecorder, read_log
from pegasus.scope import ScopeEnforcer


@pytest.fixture
def run(store, project, agent):
    task = store.create_task(project.id, "reports", scope=[("src/**", ScopeMode.WRITE)])
    return store.start_run(task.id, agent.id, pid=1234)


@pytest.fixture
def recorder(store, run):
    return RunRecorder(store, run)


def kinds(store, run_id) -> list[str]:
    return [e.kind for e in store.list_events(run_id)]


# --- capture ---------------------------------------------------------------


def test_edits_are_captured_as_they_happen(store, run, recorder):
    recorder.file_read("src/api.py")
    recorder.file_edited("src/api.py", insertions=12, deletions=3)

    summary = read_log(store, run.id)
    assert summary.files_read == ["src/api.py"]
    assert summary.files_edited == ["src/api.py"]


def test_repeated_edits_to_one_file_collapse(store, run, recorder):
    for _ in range(3):
        recorder.file_edited("src/api.py")
    summary = read_log(store, run.id)
    assert summary.files_edited == ["src/api.py"]
    # Every edit is still in the log; only the summary de-duplicates.
    assert kinds(store, run.id).count(EventKind.FILE_EDITED.value) == 3


def test_decision_captures_what_was_rejected(store, run, recorder):
    """The row the design says is lost by default. An agent asked afterwards cannot
    reconstruct it, and the next agent re-litigates it."""
    recorder.decision(
        "kept the legacy created_at column",
        rationale="three reports still read it",
        rejected=["drop the column", "rename and backfill"],
    )
    summary = read_log(store, run.id)
    assert summary.decisions[0]["statement"] == "kept the legacy created_at column"
    assert summary.decisions[0]["rejected"] == ["drop the column", "rename and backfill"]


def test_decision_outlives_its_run(store, run, recorder):
    """The log belongs to one run, but the reasoning has to survive the agent."""
    recorder.decision("used optimistic locking", rationale="avoids a migration")
    store.finish_run(run.id, ExitClass.CRASH)

    rows = store.conn.execute(
        "SELECT statement, rationale FROM decision WHERE task_id = ?", (run.task_id,)
    ).fetchall()
    assert rows[0]["statement"] == "used optimistic locking"
    assert rows[0]["rationale"] == "avoids a migration"


def test_blockers_are_captured(store, run, recorder):
    recorder.blocker("integration test needs a live Stripe key", needs_human=True)
    summary = read_log(store, run.id)
    assert summary.blockers[0]["needs_human"] is True


def test_test_runs_record_which_tests_failed(store, run, recorder):
    recorder.test_run("pytest", passed=False, failing=["tests/test_reports.py::test_totals"])
    summary = read_log(store, run.id)
    assert summary.tests[0]["failing"] == ["tests/test_reports.py::test_totals"]


def test_command_output_is_bounded(store, run, recorder):
    """The log is read into a context packet later; an unbounded dump is the
    whole-repository problem in miniature."""
    event = recorder.command_run("noisy", exit_code=1, output_tail="x" * 10_000)
    assert len(event.payload["output_tail"]) == 2000


def test_usage_is_logged_and_accumulated(store, run, recorder):
    recorder.usage(input_tokens=1000, output_tokens=200, cost=0.02)
    recorder.usage(input_tokens=500, output_tokens=100, cost=0.01)

    updated = store.get_run(run.id)
    assert updated.total_tokens == 1800
    assert updated.cost == pytest.approx(0.03)
    assert kinds(store, run.id).count(EventKind.TOKEN_USAGE.value) == 2


def test_heartbeat_updates_liveness(store, run, recorder):
    before = store.get_run(run.id).heartbeat_at
    recorder.heartbeat()
    assert store.get_run(run.id).heartbeat_at >= before


def test_scope_denials_land_in_the_same_log(store, run, recorder):
    """One log per run, whatever produced the entry - the fold reads one stream."""
    task = store.get_task_by_id(run.task_id)
    ScopeEnforcer.for_task(store, task, run_id=run.id).enforce("docs/readme.md")

    summary = read_log(store, run.id)
    assert summary.denials[0]["path"] == "docs/readme.md"


# --- the log as the fold's raw material ------------------------------------


def test_log_is_ordered_and_replayable(store, run, recorder):
    recorder.file_edited("a.py")
    recorder.decision("chose A")
    recorder.commit("a" * 40, "first")

    events = store.list_events(run.id)
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    assert events[0].kind == EventKind.RUN_STARTED.value


def test_log_can_be_read_as_a_range(store, run, recorder):
    """A checkpoint folds events [from, to]; the next one continues from there."""
    recorder.file_edited("a.py")
    first = read_log(store, run.id)
    recorder.file_edited("b.py")

    second = read_log(store, run.id, from_seq=first.last_seq + 1)
    assert second.files_edited == ["b.py"]
    assert second.last_seq > first.last_seq


def test_empty_range_reports_the_previous_boundary(store, run, recorder):
    recorder.file_edited("a.py")
    summary = read_log(store, run.id)
    empty = read_log(store, run.id, from_seq=summary.last_seq + 1)
    assert empty.events == 0
    assert empty.last_seq == summary.last_seq


def test_a_killed_run_still_has_its_log(store, run, recorder):
    """The motivating case: the agent dies without warning, and the record survives
    because it was written as the work happened."""
    recorder.file_edited("src/api.py", insertions=40)
    recorder.decision("split the query", rationale="the join was the bottleneck")
    recorder.blocker("cannot reproduce the failing case locally")
    store.finish_run(run.id, ExitClass.CRASH, "killed")

    summary = read_log(store, run.id)
    assert summary.files_edited == ["src/api.py"]
    assert len(summary.decisions) == 1
    assert len(summary.blockers) == 1


def test_logs_do_not_bleed_between_runs(store, project, agent, other_agent):
    task = store.create_task(project.id, "shared")
    first = store.start_run(task.id, agent.id)
    RunRecorder(store, first).file_edited("a.py")
    store.finish_run(first.id, ExitClass.QUOTA_LIMIT)

    second = store.start_run(task.id, other_agent.id)
    RunRecorder(store, second).file_edited("b.py")

    assert read_log(store, first.id).files_edited == ["a.py"]
    assert read_log(store, second.id).files_edited == ["b.py"]
