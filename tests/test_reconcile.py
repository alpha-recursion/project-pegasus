"""Startup reconciliation (README §18.2).

The scenario every test here stands in for is the same one: the orchestrator died
while agents were working, and the database is now describing a world that no
longer exists. What matters is which disagreements get repaired, which get
escalated, and - the one that would do real damage - which get left alone.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from pegasus import gitutil
from pegasus.enums import EdgeKind, ExitClass, RunState, ScopeMode, TaskState, WorkspaceState
from pegasus.reconcile import Reconciler, reconcile
from pegasus.worktree import WorktreeManager


def stale(store, run_id: int, seconds: int = 600) -> None:
    """Backdate a run's heartbeat so it reads as abandoned."""
    when = (datetime.now().astimezone() - timedelta(seconds=seconds)).isoformat(timespec="seconds")
    store.conn.execute("UPDATE run SET heartbeat_at = ? WHERE id = ?", (when, run_id))


def running_task(store, project, agent, title: str = "backend", scope: str = "src/**"):
    """A task the database believes an agent is holding right now."""
    task = store.create_task(project.id, title, scope=[(scope, ScopeMode.WRITE)])
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id)
    store.mark_run_running(run.id, pid=999999)
    store.set_task_state(task.id, TaskState.RUNNING)
    return store.get_task_by_id(task.id), store.get_run(run.id)


# ---------------------------------------------------------------------------
# Abandoned runs
# ---------------------------------------------------------------------------


def test_an_abandoned_run_is_closed_and_checkpointed(store, project, agent):
    task, run = running_task(store, project, agent)
    stale(store, run.id)

    report = reconcile(store, project)

    closed = store.get_run(run.id)
    assert closed.state is RunState.FINISHED
    assert closed.exit_class is ExitClass.CRASH
    # Resumable, not FAILED: nothing about the work was wrong.
    assert store.get_task_by_id(task.id).state is TaskState.INTERRUPTED
    assert store.latest_checkpoint(task.id) is not None
    assert any("closed as CRASH" in r.action for r in report.of_kind("run"))


def test_a_beating_run_is_left_completely_alone(store, project, agent):
    """An orchestrator restarting is not evidence that its agents died."""
    task, run = running_task(store, project, agent)

    report = reconcile(store, project)

    assert store.get_run(run.id).state is RunState.RUNNING
    assert store.get_task_by_id(task.id).state is TaskState.RUNNING
    assert [r.id for r in report.live] == [run.id]
    assert report.of_kind("run") == []


def test_a_run_that_never_beat_at_all_is_abandoned(store, project, agent):
    """A crash between `start_run` and the first heartbeat still leaves a row."""
    task, run = running_task(store, project, agent)
    store.conn.execute("UPDATE run SET heartbeat_at = NULL WHERE id = ?", (run.id,))

    reconcile(store, project)
    assert store.get_run(run.id).state is RunState.FINISHED
    assert store.get_task_by_id(task.id).state is TaskState.INTERRUPTED


# ---------------------------------------------------------------------------
# Stranded tasks
# ---------------------------------------------------------------------------


def test_a_task_claiming_to_run_with_no_run_at_all_returns_to_ready(store, project, agent):
    task = store.create_task(project.id, "orphan", scope=[("src/**", ScopeMode.WRITE)])
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)

    report = reconcile(store, project)

    assert store.get_task_by_id(task.id).state is TaskState.READY
    assert any("never started" in r.detail for r in report.of_kind("task"))


def test_reconciliation_is_idempotent(store, project, agent):
    task, run = running_task(store, project, agent)
    stale(store, run.id)

    reconcile(store, project)
    state_after_first = store.get_task_by_id(task.id).state
    second = reconcile(store, project)

    assert store.get_task_by_id(task.id).state is state_after_first
    assert second.of_kind("run") == []


# ---------------------------------------------------------------------------
# Git: the source of truth for code
# ---------------------------------------------------------------------------


def test_a_task_whose_branch_vanished_is_escalated_not_restarted(store, git_repo, project, agent):
    """Resuming onto a branch that no longer holds the work would restart from
    nothing while reporting that it continued."""
    task = store.create_task(project.id, "gone", scope=[("src/**", ScopeMode.WRITE)])
    store.update_task_git(task.id, branch="pegasus/t-001-gone", base_commit="deadbeef")
    for state in (TaskState.PLANNED, TaskState.READY):
        store.set_task_state(task.id, state)

    report = reconcile(store, project)

    assert store.get_task_by_id(task.id).state is TaskState.NEEDS_HUMAN
    assert any(r.kind == "branch" for r in report.repairs)
    assert any("pegasus/t-001-gone" in r.detail for r in report.repairs)


def test_a_task_whose_branch_still_exists_is_untouched(store, git_repo, project, agent):
    task = store.create_task(project.id, "fine", scope=[("src/**", ScopeMode.WRITE)])
    gitutil.create_branch(git_repo, "pegasus/t-001-fine")
    store.update_task_git(task.id, branch="pegasus/t-001-fine")
    store.set_task_state(task.id, TaskState.PLANNED)

    reconcile(store, project)
    assert store.get_task_by_id(task.id).state is TaskState.PLANNED


def test_reconciliation_never_deletes_a_branch_or_a_worktree(store, git_repo, project, agent, pegasus_home):
    """Git owns the code. A repair that destroys work it does not own is worse
    than the desync it was fixing."""
    task = store.create_task(project.id, "backend", scope=[("src/**", ScopeMode.WRITE)])
    manager = WorktreeManager(store, project)
    result = manager.acquire(task, install=False)
    path = Path(result.workspace.path)
    branch = store.get_task_by_id(task.id).branch

    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id, workspace_id=result.workspace.id)
    store.mark_run_running(run.id, pid=999999)
    store.set_task_state(task.id, TaskState.RUNNING)
    stale(store, run.id)

    reconcile(store, project)

    assert path.exists()
    assert gitutil.branch_exists(git_repo, branch)


def test_a_workspace_whose_directory_is_gone_is_written_off(store, git_repo, project, pegasus_home):
    task = store.create_task(project.id, "backend", scope=[("src/**", ScopeMode.WRITE)])
    manager = WorktreeManager(store, project)
    workspace = manager.acquire(task, install=False).workspace
    gitutil.remove_worktree(git_repo, workspace.path, force=True)

    report = reconcile(store, project)

    assert store.get_workspace(workspace.id).state is WorkspaceState.RECLAIMED
    assert report.of_kind("workspace")


# ---------------------------------------------------------------------------
# Graph consistency
# ---------------------------------------------------------------------------


def test_a_blocked_task_whose_dependencies_completed_is_unblocked(store, project):
    """Stale in the same way a run that claims to be alive is stale. This starts
    nothing - it only stops the graph asserting something untrue."""
    dep = store.create_task(project.id, "dep", scope=[("src/dep.py", ScopeMode.WRITE)])
    task = store.create_task(project.id, "dependent", scope=[("src/x.py", ScopeMode.WRITE)])
    store.add_edge(task.id, dep.id, EdgeKind.DEPENDS_ON)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.BLOCKED)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING,
                  TaskState.VERIFYING, TaskState.REVIEWING, TaskState.COMPLETED):
        store.set_task_state(dep.id, state)

    reconcile(store, project)
    assert store.get_task_by_id(task.id).state is TaskState.READY


def test_a_blocked_task_with_unfinished_dependencies_stays_blocked(store, project):
    dep = store.create_task(project.id, "dep", scope=[("src/dep.py", ScopeMode.WRITE)])
    task = store.create_task(project.id, "dependent", scope=[("src/x.py", ScopeMode.WRITE)])
    store.add_edge(task.id, dep.id, EdgeKind.DEPENDS_ON)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.BLOCKED)

    reconcile(store, project)
    assert store.get_task_by_id(task.id).state is TaskState.BLOCKED


def test_terminal_tasks_are_not_reconciled(store, project):
    task = store.create_task(project.id, "done", scope=[("src/**", ScopeMode.WRITE)])
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.CANCELLED)

    report = Reconciler(store, project).run()
    assert report.tasks_checked == 0
    assert store.get_task_by_id(task.id).state is TaskState.CANCELLED
