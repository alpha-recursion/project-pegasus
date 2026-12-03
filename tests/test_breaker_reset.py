"""Recovering from a tripped breaker.

The breaker halts scheduling after N consecutive failures, and the streak clears
when a run succeeds. Those two rules together were a deadlock: no run can start to
succeed while scheduling is halted, so a tripped breaker was permanent. The only
route out was raising the threshold, which switches the limit off rather than
acknowledging it - exactly the wrong repair, and the one an operator reaches for
at 2am.

A reset is the acknowledgement. It is explicit, dated, and narrow:

  * nothing is deleted and no run is relabelled - the failures stay in the
    history, because a breaker that rewrote the past would be worse than one that
    could not be cleared;
  * only the *streak* restarts, so a fresh failure after the reset trips the
    breaker again on its own merits;
  * the threshold is untouched, so the safety limit still means what it said.
"""

from __future__ import annotations

from pegasus.budget import (
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    breaker_reset_at,
    reset_breaker,
    scheduling_halted,
    status,
)
from pegasus.enums import ExitClass


def fail_runs(store, project, agent, count: int, exit_class=ExitClass.CRASH):
    for i in range(count):
        task = store.create_task(project.id, f"failing-{i}")
        run = store.start_run(task.id, agent.id)
        store.finish_run(run.id, exit_class, "boom")


def test_the_breaker_trips_and_then_cannot_clear_itself(store, project, agent):
    """The deadlock, stated before it is fixed.

    Nothing a halted project can do produces a success, so the streak the breaker
    watches can never fall on its own.
    """
    fail_runs(store, project, agent, DEFAULT_MAX_CONSECUTIVE_FAILURES)

    verdict = scheduling_halted(store, project.id)
    assert not verdict.ok
    assert store.consecutive_failures(project.id) == DEFAULT_MAX_CONSECUTIVE_FAILURES


def test_a_reset_clears_the_streak_and_lets_work_start_again(store, project, agent):
    fail_runs(store, project, agent, DEFAULT_MAX_CONSECUTIVE_FAILURES)
    assert not scheduling_halted(store, project.id).ok

    cleared = reset_breaker(store, project.id, by="an operator")

    assert cleared == DEFAULT_MAX_CONSECUTIVE_FAILURES
    assert scheduling_halted(store, project.id).ok
    assert status(store, project.id)["consecutive_failures"] == 0


def test_a_reset_keeps_the_failures_it_stops_counting(store, project, agent):
    """History is not rewritten. The runs are still there, still failures.

    A breaker that deleted or relabelled runs to clear itself would destroy the
    evidence of the fault it was reporting.
    """
    fail_runs(store, project, agent, DEFAULT_MAX_CONSECUTIVE_FAILURES)
    before = store.conn.execute(
        "SELECT COUNT(*) c FROM run WHERE exit_class = ?", (ExitClass.CRASH.value,)
    ).fetchone()["c"]

    reset_breaker(store, project.id)

    after = store.conn.execute(
        "SELECT COUNT(*) c FROM run WHERE exit_class = ?", (ExitClass.CRASH.value,)
    ).fetchone()["c"]
    assert after == before == DEFAULT_MAX_CONSECUTIVE_FAILURES


def test_the_breaker_can_trip_again_after_a_reset(store, project, agent):
    """The limit still means what it said - this is not a way to disable it."""
    fail_runs(store, project, agent, DEFAULT_MAX_CONSECUTIVE_FAILURES)
    reset_breaker(store, project.id)
    assert scheduling_halted(store, project.id).ok

    fail_runs(store, project, agent, DEFAULT_MAX_CONSECUTIVE_FAILURES)

    assert not scheduling_halted(store, project.id).ok, (
        "a reset must not raise or remove the threshold"
    )


def test_a_reset_does_not_touch_the_threshold(store, project, agent):
    before = store.get_setting("max_consecutive_failures", DEFAULT_MAX_CONSECUTIVE_FAILURES)
    fail_runs(store, project, agent, DEFAULT_MAX_CONSECUTIVE_FAILURES)
    reset_breaker(store, project.id)
    after = store.get_setting("max_consecutive_failures", DEFAULT_MAX_CONSECUTIVE_FAILURES)
    assert after == before


def test_the_reset_is_recorded_so_an_operator_can_see_it_happened(store, project, agent):
    assert breaker_reset_at(store, project.id) is None
    fail_runs(store, project, agent, DEFAULT_MAX_CONSECUTIVE_FAILURES)
    reset_breaker(store, project.id, by="an operator")
    assert breaker_reset_at(store, project.id) is not None
    assert status(store, project.id)["breaker_reset_at"] is not None


def test_a_reset_is_scoped_to_one_project(store, project, agent, tmp_path):
    """Another project's fault is not cleared by looking at this one."""
    other = store.create_project("other", tmp_path / "other", "main")
    fail_runs(store, project, agent, DEFAULT_MAX_CONSECUTIVE_FAILURES)
    fail_runs(store, other, agent, DEFAULT_MAX_CONSECUTIVE_FAILURES)

    reset_breaker(store, project.id)

    assert scheduling_halted(store, project.id).ok
    assert not scheduling_halted(store, other.id).ok


def test_a_paused_run_never_contributed_to_the_streak_in_the_first_place(
    store, project, agent
):
    """The guard from the pause work, restated here where the breaker lives."""
    fail_runs(store, project, agent, 10, exit_class=ExitClass.PAUSED)
    assert store.consecutive_failures(project.id) == 0
    assert scheduling_halted(store, project.id).ok
