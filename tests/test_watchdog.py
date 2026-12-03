"""Pause escalation, and the duplicate-run guard.

Pause is cooperative by design: `request_stop` writes a durable flag and the
run's own supervision loop acts on it at its next beat. That is what makes it
correct whether the worker is a subprocess, a thread, or a process somebody
started from their own terminal - nothing is killed from a request handler.

The failure that design does not cover is the loop never beating again. The
supervisor was killed, the machine slept, the process wedged; the request is then
held forever and the task sits in RUNNING while the person who asked for the
pause believes it stopped. A pause that silently never completes is worse than no
pause at all, because the record agrees with the mistaken belief.

`reconcile.watchdog` is the escalation, and these tests pin down both what it
does and - just as important - what it refuses to do to a run that is merely
busy.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from pegasus import execution, reconcile
from pegasus.checkpoint import STALE_HEARTBEAT_SECONDS
from pegasus.enums import ExitClass, RunState, StopIntent, TaskState


@pytest.fixture
def project_task(store, tmp_path):
    project = store.create_project("p", tmp_path, "main")
    task = store.create_task(project.id, "T", objective="o")
    store.add_scope(task.id, "src/**")
    provider = store.upsert_provider("anthropic")
    agent = store.register_agent("claude", "claude_code", provider.id)
    return project, task, agent


def _running_run(store, task, agent, beats_ago_seconds: float):
    """A run in RUNNING whose last heartbeat was `beats_ago_seconds` ago."""
    run = store.start_run(task.id, agent.id)
    store.mark_run_running(run.id, pid=0)
    beat = datetime.now().astimezone() - timedelta(seconds=beats_ago_seconds)
    store.conn.execute(
        "UPDATE run SET heartbeat_at = ? WHERE id = ?",
        (beat.isoformat(timespec="seconds"), run.id),
    )
    # Walked rather than forced: a task that arrived in RUNNING by a path the
    # lifecycle does not know about would make the watchdog's own transitions
    # untrustworthy, which is the thing under test.
    for state in (
        TaskState.PLANNED,
        TaskState.READY,
        TaskState.ASSIGNED,
        TaskState.RUNNING,
    ):
        store.set_task_state(task.id, state)
    return store.get_run(run.id)


# ---------------------------------------------------------------------------
# What the watchdog refuses to touch
# ---------------------------------------------------------------------------


def test_a_beating_run_with_a_pending_pause_is_left_alone(store, project_task):
    """The rule that keeps pause from losing work.

    A run that is still beating is *working on* the stop: finishing the tool call
    in flight, stopping the agent's tree with the agent grace period, committing
    what is in scope and folding a checkpoint. Cutting that short is precisely
    how a pause would destroy the thing it exists to preserve.
    """
    project, task, agent = project_task
    run = _running_run(store, task, agent, beats_ago_seconds=1)
    store.request_stop(task.id, StopIntent.PAUSE, "a person")

    escalated = reconcile.watchdog(store, project)

    assert escalated == []
    assert store.get_run(run.id).state is RunState.RUNNING
    assert store.get_task_by_id(task.id).state is TaskState.RUNNING
    # The request is still standing, for the run to act on.
    assert store.stop_request(task.id) is StopIntent.PAUSE


def test_a_stale_run_with_no_stop_request_is_not_the_watchdogs_business(store, project_task):
    """A crash is a fault and routes to INTERRUPTED; `reconcile` owns that.

    If the watchdog also closed these it would be a second place lifecycle
    decisions get made, and a crash would start reporting as a deliberate pause.
    """
    project, task, agent = project_task
    run = _running_run(store, task, agent, STALE_HEARTBEAT_SECONDS + 30)

    assert reconcile.watchdog(store, project) == []
    assert store.get_run(run.id).state is RunState.RUNNING


# ---------------------------------------------------------------------------
# What it does
# ---------------------------------------------------------------------------


def test_a_pause_whose_runner_stopped_beating_is_completed(store, project_task):
    """The escalation itself: the task must not stay RUNNING forever."""
    project, task, agent = project_task
    run = _running_run(store, task, agent, STALE_HEARTBEAT_SECONDS + 30)
    store.request_stop(task.id, StopIntent.PAUSE, "a person")

    escalated = reconcile.watchdog(store, project, kill=False)

    assert [e.task_ref for e in escalated] == [task.ref]
    closed = store.get_run(run.id)
    assert closed.state is RunState.FINISHED
    # Routed through STOP_INTENT_EXIT like every other ending, so a
    # watchdog-completed pause is indistinguishable downstream from one the
    # runner completed itself. That is the point: the person asked for a pause.
    assert closed.exit_class is ExitClass.PAUSED
    assert store.get_task_by_id(task.id).state is TaskState.PAUSED
    # The request was carried out, so it must not stop the next run instantly.
    assert store.stop_request(task.id) is None


def test_an_escalated_pause_still_leaves_a_checkpoint(store, project_task):
    """Recovery semantics are preserved, not traded away for the escalation.

    Everything the fold reads is already durable, which is exactly why it works
    on a run whose agent is gone - so an escalated pause is as resumable as a
    cooperative one.
    """
    project, task, agent = project_task
    _running_run(store, task, agent, STALE_HEARTBEAT_SECONDS + 30)
    store.request_stop(task.id, StopIntent.PAUSE, "a person")

    reconcile.watchdog(store, project, kill=False)

    assert store.latest_checkpoint(task.id) is not None


def test_a_stale_cancel_is_completed_as_a_cancel_not_a_pause(store, project_task):
    """One code path, two intents, and the intent is not lost on the way."""
    project, task, agent = project_task
    run = _running_run(store, task, agent, STALE_HEARTBEAT_SECONDS + 30)
    store.request_stop(task.id, StopIntent.CANCEL, "a person")

    reconcile.watchdog(store, project, kill=False)

    assert store.get_run(run.id).exit_class is ExitClass.CANCELLED
    assert store.get_task_by_id(task.id).state is TaskState.CANCELLED


def test_the_watchdog_is_safe_to_run_repeatedly(store, project_task):
    """It runs at every API startup, so a second pass must find nothing to do."""
    project, task, agent = project_task
    _running_run(store, task, agent, STALE_HEARTBEAT_SECONDS + 30)
    store.request_stop(task.id, StopIntent.PAUSE, "a person")

    assert len(reconcile.watchdog(store, project, kill=False)) == 1
    assert reconcile.watchdog(store, project, kill=False) == []


# ---------------------------------------------------------------------------
# The duplicate-run guard
# ---------------------------------------------------------------------------


def test_a_task_with_a_live_run_refuses_a_second_one(store, project_task):
    """Double-clicking Run must not put two agents on one worktree.

    Checked against the database rather than any in-process bookkeeping, because
    the competing request is usually in a *different* process - two dashboards, a
    CLI, and a scheduler tick all read these same rows.
    """
    project, task, agent = project_task
    _running_run(store, task, agent, beats_ago_seconds=1)

    spawned = execution.spawn_run(store, project, task, agent="claude")

    assert not spawned.started
    assert "already has run" in spawned.reason
    assert spawned.existing is not None


@pytest.mark.parametrize(
    "state",
    [TaskState.PAUSED, TaskState.CANCELLED, TaskState.COMPLETED],
)
def test_a_deliberately_stopped_task_is_never_started_by_a_stray_request(
    store, project_task, state
):
    """A paused task a stray request could restart is not paused.

    The scheduler already refuses these because only READY is schedulable; this
    is the same guarantee on the direct path, which the dashboard's Run button
    uses and which no scheduler tick is involved in.
    """
    project, task, agent = project_task
    store.set_task_state(task.id, state, force=True)

    spawned = execution.spawn_run(store, project, task, agent="claude")

    assert not spawned.started
    assert task.ref in spawned.reason


def test_active_run_ignores_other_tasks_runs(store, project_task, tmp_path):
    """The guard is per task, not per project: parallelism is the whole point."""
    project, task, agent = project_task
    other = store.create_task(project.id, "Other", objective="o")
    store.add_scope(other.id, "docs/**")
    _running_run(store, other, agent, beats_ago_seconds=1)

    assert execution.active_run(store, task) is None
    assert execution.active_run(store, other) is not None
