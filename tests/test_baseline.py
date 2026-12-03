"""The baseline seam.

Automatic capture lands with the verification runner at build step 12. These tests
pin the contract that runner will fill: where a baseline is stored, and how a later
result is judged against it.
"""

from __future__ import annotations

import pytest

from pegasus.db.store import NotFound


def test_no_baseline_recorded_initially(store, project):
    assert store.latest_baseline(project.id) is None
    assert not store.has_baseline(project.id, "abc123")
    with pytest.raises(NotFound):
        store.baseline_for_commit(project.id, "abc123")


def test_record_and_read_back(store, project):
    baseline = store.record_baseline(
        project.id,
        "a" * 40,
        failing=["tests/test_legacy.py::test_old", "tests/test_flaky.py::test_sometimes"],
        totals={"passed": 120, "failed": 2},
        duration_seconds=94.5,
    )
    assert baseline.commit_sha == "a" * 40
    assert len(baseline.failing) == 2
    assert baseline.totals["passed"] == 120
    assert store.has_baseline(project.id, "a" * 40)
    assert store.latest_baseline(project.id).id == baseline.id


def test_recapturing_the_same_commit_replaces_the_measurement(store, project):
    store.record_baseline(project.id, "b" * 40, failing=["one"], duration_seconds=10)
    updated = store.record_baseline(project.id, "b" * 40, failing=["one", "two"], duration_seconds=12)
    assert updated.failing == ["one", "two"]
    assert updated.duration_seconds == 12
    # Still one row: a baseline is a fact about a commit.
    rows = store.conn.execute(
        "SELECT COUNT(*) FROM baseline WHERE project_id = ?", (project.id,)
    ).fetchone()
    assert rows[0] == 1


def test_baselines_are_per_commit(store, project):
    store.record_baseline(project.id, "c" * 40, failing=["x"])
    store.record_baseline(project.id, "d" * 40, failing=["x", "y"])
    assert store.baseline_for_commit(project.id, "c" * 40).failing == ["x"]
    assert store.baseline_for_commit(project.id, "d" * 40).failing == ["x", "y"]


def test_a_red_repo_does_not_blame_the_task(store, project):
    """The rule the whole gate rests on: judge newly failing, never absolute green."""
    baseline = store.record_baseline(
        project.id, "e" * 40, failing=["test_legacy", "test_broken"]
    )
    verdict = baseline.classify(["test_legacy", "test_broken"])
    assert verdict["newly_failing"] == []
    assert verdict["still_failing"] == ["test_broken", "test_legacy"]


def test_a_real_regression_is_isolated(store, project):
    baseline = store.record_baseline(project.id, "f" * 40, failing=["test_legacy"])
    verdict = baseline.classify(["test_legacy", "test_reports"])
    assert verdict["newly_failing"] == ["test_reports"]
    assert verdict["still_failing"] == ["test_legacy"]


def test_incidental_fixes_are_surfaced_not_discarded(store, project):
    baseline = store.record_baseline(project.id, "0" * 40, failing=["test_a", "test_b"])
    verdict = baseline.classify(["test_a"])
    assert verdict["newly_passing"] == ["test_b"]
    assert verdict["newly_failing"] == []


def test_green_baseline_behaves_like_absolute_green(store, project):
    baseline = store.record_baseline(project.id, "1" * 40, failing=[])
    assert baseline.classify(["test_new"])["newly_failing"] == ["test_new"]
    assert baseline.classify([])["newly_failing"] == []
