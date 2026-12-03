"""Budgets and circuit breakers.

Tracking is not the requirement - enforcement is. Without a cap, one agent stuck in
a read-edit-fail loop consumes a day's capacity on a single task.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from pegasus.budget import (
    Cap,
    BudgetGuard,
    resolve,
    retries_exhausted,
    scheduling_halted,
    status,
)
from pegasus.enums import EventKind, ExitClass, RunState, TaskState


def backdate_run(store, run_id: int, seconds: int) -> None:
    """Pretend a run started `seconds` ago, so wall-clock caps are testable."""
    started = (datetime.now().astimezone() - timedelta(seconds=seconds)).isoformat(
        timespec="seconds"
    )
    store.conn.execute("UPDATE run SET started_at = ? WHERE id = ?", (started, run_id))


# --- resolution ------------------------------------------------------------


def test_task_budget_wins_over_the_project_default(store, project):
    store.set_setting("default_max_tokens", 100_000)
    task = store.create_task(project.id, "scoped", max_tokens=5_000)
    assert resolve(store, task).max_tokens == 5_000


def test_project_default_fills_the_gap(store, project):
    store.set_setting("default_max_tokens", 100_000)
    task = store.create_task(project.id, "unscoped")
    assert resolve(store, task).max_tokens == 100_000


def test_zero_is_a_real_limit_not_an_absence(store, project):
    """None means inherit; 0 means not allowed to spend anything. Collapsing them
    would make a deliberate freeze look like an unlimited budget."""
    task = store.create_task(project.id, "frozen", max_tokens=0)
    assert resolve(store, task).max_tokens == 0


def test_wall_clock_has_a_finite_default(store, project):
    """An unlimited default is how a quota gets drained overnight."""
    task = store.create_task(project.id, "default")
    assert resolve(store, task).max_wall_seconds == 3600


# --- per-run caps ----------------------------------------------------------


def test_a_run_within_budget_passes(store, project, agent):
    task = store.create_task(project.id, "fine", max_tokens=1000)
    run = store.start_run(task.id, agent.id)
    guard = BudgetGuard(store, run)
    assert guard.record_and_check(input_tokens=10, output_tokens=5).ok


def test_token_cap_is_enforced(store, project, agent):
    task = store.create_task(project.id, "chatty", max_tokens=1000)
    run = store.start_run(task.id, agent.id)
    guard = BudgetGuard(store, run)

    verdict = guard.record_and_check(input_tokens=900, output_tokens=200)
    assert not verdict.ok
    assert verdict.cap is Cap.TOKENS
    assert verdict.used == 1100 and verdict.limit == 1000


def test_cost_cap_is_enforced(store, project, agent):
    task = store.create_task(project.id, "pricey", max_cost=0.50)
    run = store.start_run(task.id, agent.id)
    guard = BudgetGuard(store, run)
    assert not guard.record_and_check(cost=0.75).ok


def test_wall_clock_cap_is_enforced(store, project, agent):
    task = store.create_task(project.id, "slow", max_wall_seconds=60)
    run = store.start_run(task.id, agent.id)
    backdate_run(store, run.id, 120)

    verdict = BudgetGuard(store, store.get_run(run.id)).check()
    assert not verdict.ok and verdict.cap is Cap.WALL_CLOCK


def test_unlimited_budget_never_trips(store, project, agent):
    store.set_setting("default_max_wall_seconds", None)
    task = store.create_task(project.id, "open", max_tokens=None)
    run = store.start_run(task.id, agent.id)
    backdate_run(store, run.id, 100_000)

    guard = BudgetGuard(store, store.get_run(run.id))
    assert guard.record_and_check(input_tokens=10_000_000).ok


def test_approaching_a_cap_is_warned_once(store, project, agent):
    """The log should show the approach, not only the wall."""
    task = store.create_task(project.id, "warned", max_tokens=1000)
    run = store.start_run(task.id, agent.id)
    guard = BudgetGuard(store, run)

    guard.record_and_check(input_tokens=850)
    guard.record_and_check(input_tokens=50)

    warnings = [
        e for e in store.list_events(run.id) if e.kind == EventKind.BUDGET_WARNING.value
    ]
    assert len(warnings) == 1
    assert warnings[0].payload["cap"] == Cap.TOKENS.value


# --- what a breach does ----------------------------------------------------


def test_tripping_marks_the_task_resumable_not_failed(store, project, agent):
    """Hitting a budget is not a failure of the work - it ran out of room, and the
    next run continues from the checkpoint."""
    task = store.create_task(project.id, "capped", max_tokens=100)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    store.set_task_state(task.id, TaskState.RUNNING)
    run = store.start_run(task.id, agent.id)
    guard = BudgetGuard(store, run)

    verdict = guard.record_and_check(input_tokens=500)
    assert not verdict.ok
    guard.trip(verdict)

    assert store.get_task_by_id(task.id).state is TaskState.BUDGET_EXCEEDED
    assert store.get_run(run.id).exit_class is ExitClass.TIMEOUT
    assert store.get_run(run.id).state is RunState.FINISHED


def test_tripping_records_why_in_the_log(store, project, agent):
    task = store.create_task(project.id, "capped", max_tokens=100)
    run = store.start_run(task.id, agent.id)
    guard = BudgetGuard(store, run)
    guard.trip(guard.record_and_check(input_tokens=500))

    breach = next(
        e for e in store.list_events(run.id) if e.kind == EventKind.BUDGET_EXCEEDED.value
    )
    assert breach.payload["cap"] == Cap.TOKENS.value
    assert breach.payload["limit"] == 100


def test_trip_refuses_a_passing_verdict(store, project, agent):
    task = store.create_task(project.id, "fine", max_tokens=10_000)
    run = store.start_run(task.id, agent.id)
    guard = BudgetGuard(store, run)
    with pytest.raises(ValueError):
        guard.trip(guard.check())


def test_a_tripped_task_can_be_resumed_by_another_agent(store, project, agent, other_agent):
    task = store.create_task(project.id, "resumable", max_tokens=100)
    run = store.start_run(task.id, agent.id)
    guard = BudgetGuard(store, run)
    guard.trip(guard.record_and_check(input_tokens=500))

    store.set_task_state(task.id, TaskState.READY)
    second = store.start_run(task.id, other_agent.id)
    assert second.attempt == 2


# --- per-provider daily caps -----------------------------------------------


def test_provider_daily_token_budget_is_enforced(store, project):
    """Parallelism spends the same quota continuity is meant to protect, so the
    account is a budgeted resource in its own right."""
    provider = store.upsert_provider("anthropic", daily_token_budget=1000)
    agent = store.register_agent("claude", "claude_code", provider.id)
    task = store.create_task(project.id, "heavy")

    first = store.start_run(task.id, agent.id)
    store.record_usage(first.id, input_tokens=900)
    store.finish_run(first.id, ExitClass.SUCCESS)

    second = store.start_run(task.id, agent.id)
    guard = BudgetGuard(store, second)
    verdict = guard.record_and_check(input_tokens=200)
    assert not verdict.ok
    assert verdict.cap is Cap.PROVIDER_DAILY_TOKENS


def test_a_second_account_on_one_provider_has_its_own_budget(store, project):
    """Caps are per account, not per vendor - that is what makes spreading work
    across accounts meaningful."""
    first_account = store.upsert_provider("anthropic", "work", daily_token_budget=1000)
    second_account = store.upsert_provider("anthropic", "personal", daily_token_budget=1000)
    a = store.register_agent("claude-work", "claude_code", first_account.id)
    b = store.register_agent("claude-personal", "claude_code", second_account.id)
    task = store.create_task(project.id, "spread")

    drained = store.start_run(task.id, a.id)
    store.record_usage(drained.id, input_tokens=2000)
    store.finish_run(drained.id, ExitClass.QUOTA_LIMIT)

    assert not BudgetGuard(store, store.start_run(task.id, a.id)).check().ok
    assert BudgetGuard(store, store.start_run(task.id, b.id)).check().ok


def test_run_scoped_cap_is_reported_before_the_account_cap(store, project):
    """The message should name the nearest cause."""
    provider = store.upsert_provider("anthropic", daily_token_budget=10)
    agent = store.register_agent("claude", "claude_code", provider.id)
    task = store.create_task(project.id, "both", max_tokens=5)
    run = store.start_run(task.id, agent.id)

    verdict = BudgetGuard(store, run).record_and_check(input_tokens=100)
    assert verdict.cap is Cap.TOKENS


def test_yesterdays_spend_does_not_count_against_today(store, project):
    provider = store.upsert_provider("anthropic", daily_token_budget=1000)
    agent = store.register_agent("claude", "claude_code", provider.id)
    task = store.create_task(project.id, "fresh")

    old = store.start_run(task.id, agent.id)
    store.record_usage(old.id, input_tokens=5000)
    yesterday = (datetime.now().astimezone() - timedelta(days=1)).isoformat(timespec="seconds")
    store.conn.execute("UPDATE run SET started_at = ? WHERE id = ?", (yesterday, old.id))

    assert store.provider_usage_today(provider.id)["tokens"] == 0
    assert BudgetGuard(store, store.start_run(task.id, agent.id)).check().ok


# --- circuit breakers ------------------------------------------------------


def test_retry_cap_is_per_task(store, project, agent):
    task = store.create_task(project.id, "looping", max_retries=2)
    for _ in range(2):
        run = store.start_run(task.id, agent.id)
        store.finish_run(run.id, ExitClass.CRASH)
    assert retries_exhausted(store, store.get_task_by_id(task.id)).ok

    run = store.start_run(task.id, agent.id)
    store.finish_run(run.id, ExitClass.CRASH)
    verdict = retries_exhausted(store, store.get_task_by_id(task.id))
    assert not verdict.ok and verdict.cap is Cap.RETRIES


def test_consecutive_failures_halt_scheduling(store, project, agent):
    """A per-task cap cannot see a systemic fault - a broken credential fails every
    task once and looks like bad luck."""
    store.set_setting("max_consecutive_failures", 3)
    for i in range(3):
        task = store.create_task(project.id, f"t{i}")
        run = store.start_run(task.id, agent.id)
        store.finish_run(run.id, ExitClass.AUTH_ERROR)

    verdict = scheduling_halted(store, project.id)
    assert not verdict.ok and verdict.cap is Cap.CONSECUTIVE_FAILURES


def test_one_success_clears_the_streak(store, project, agent):
    store.set_setting("max_consecutive_failures", 2)
    task = store.create_task(project.id, "mixed")
    for exit_class in (ExitClass.CRASH, ExitClass.CRASH):
        run = store.start_run(task.id, agent.id)
        store.finish_run(run.id, exit_class)
    assert not scheduling_halted(store, project.id).ok

    run = store.start_run(task.id, agent.id)
    store.finish_run(run.id, ExitClass.SUCCESS)
    assert scheduling_halted(store, project.id).ok
    assert store.consecutive_failures(project.id) == 0


def test_unfinished_runs_do_not_count_as_failures(store, project, agent):
    task = store.create_task(project.id, "running")
    store.start_run(task.id, agent.id)
    assert store.consecutive_failures(project.id) == 0


# --- reporting -------------------------------------------------------------


def test_status_explains_why_nothing_is_running(store, project, agent):
    store.set_setting("max_consecutive_failures", 1)
    task = store.create_task(project.id, "broken")
    run = store.start_run(task.id, agent.id)
    store.record_usage(run.id, input_tokens=100, cost=0.01)
    store.finish_run(run.id, ExitClass.AUTH_ERROR)

    report = status(store, project.id)
    assert report["scheduling_halted"] is True
    assert "consecutive" in report["halt_reason"]
    assert report["providers"][0]["tokens_today"] == 100


def test_status_flags_an_exhausted_account(store, project):
    provider = store.upsert_provider("anthropic", daily_token_budget=50)
    agent = store.register_agent("claude", "claude_code", provider.id)
    task = store.create_task(project.id, "drain")
    run = store.start_run(task.id, agent.id)
    store.record_usage(run.id, input_tokens=100)

    report = status(store, project.id)
    assert report["providers"][0]["exhausted"] is True
    # Exhausting one provider degrades throughput; it must not halt the graph.
    assert report["scheduling_halted"] is False


def test_usage_recorded_through_the_guard_still_reaches_the_log(store, project, agent):
    """One capture path: a log whose completeness depends on which helper the
    adapter happened to call would be worse than no log."""
    task = store.create_task(project.id, "logged", max_tokens=10_000)
    run = store.start_run(task.id, agent.id)
    BudgetGuard(store, run).record_and_check(input_tokens=120, output_tokens=30, cost=0.002)

    usage = [e for e in store.list_events(run.id) if e.kind == EventKind.TOKEN_USAGE.value]
    assert len(usage) == 1
    assert usage[0].payload["input_tokens"] == 120
    assert store.get_run(run.id).total_tokens == 150


def test_cancelled_runs_do_not_trip_the_global_breaker(store, project, agent):
    """Cancelling work is a human decision, not a systemic fault."""
    store.set_setting("max_consecutive_failures", 2)
    task = store.create_task(project.id, "cancelled")
    for _ in range(3):
        run = store.start_run(task.id, agent.id)
        store.finish_run(run.id, ExitClass.CANCELLED)

    assert store.consecutive_failures(project.id) == 0
    assert scheduling_halted(store, project.id).ok


def test_quota_exhaustion_does_not_trip_the_global_breaker(store, project, agent):
    """One account running dry degrades throughput; it must not halt the graph.

    The breaker is for a systemic fault - the one thing no agent can fix. A quota
    rejection is the opposite: the work is not wrong and another account can pick
    it up (section 10.2). Counting it also made the halt outlive the quota
    condition, because the streak only clears on a success the breaker prevents.
    """
    store.set_setting("max_consecutive_failures", 2)
    task = store.create_task(project.id, "drained")
    for _ in range(3):
        run = store.start_run(task.id, agent.id)
        store.finish_run(run.id, ExitClass.QUOTA_LIMIT)

    assert store.consecutive_failures(project.id) == 0
    assert scheduling_halted(store, project.id).ok


def test_a_real_fault_behind_a_quota_run_is_still_counted(store, project, agent):
    """Skipping a quota run is not the same as succeeding.

    This is the recorded incident: three crashes followed by two quota
    rejections, against a threshold of five. The quota runs must not contribute,
    and must not hide the crashes behind them either - so the streak is the three
    real faults, and the breaker stays live because three is under the threshold.
    """
    store.set_setting("max_consecutive_failures", 5)
    task = store.create_task(project.id, "mixed", max_retries=99)
    for exit_class in (
        ExitClass.CRASH,
        ExitClass.CRASH,
        ExitClass.CRASH,
        ExitClass.QUOTA_LIMIT,
        ExitClass.QUOTA_LIMIT,
    ):
        run = store.start_run(task.id, agent.id)
        store.finish_run(run.id, exit_class)

    assert store.consecutive_failures(project.id) == 3
    assert scheduling_halted(store, project.id).ok


def test_quota_does_not_clear_a_streak_that_has_already_tripped(store, project, agent):
    """A quota rejection is no evidence the fault went away.

    Only a success clears the streak. If quota instead *broke* the scan, a single
    drained account would silently un-halt a genuinely broken project.
    """
    store.set_setting("max_consecutive_failures", 2)
    task = store.create_task(project.id, "still-broken", max_retries=99)
    for _ in range(2):
        run = store.start_run(task.id, agent.id)
        store.finish_run(run.id, ExitClass.AUTH_ERROR)
    assert not scheduling_halted(store, project.id).ok

    run = store.start_run(task.id, agent.id)
    store.finish_run(run.id, ExitClass.QUOTA_LIMIT)

    assert store.consecutive_failures(project.id) == 2
    assert not scheduling_halted(store, project.id).ok
