"""The checkpoint fold.

The property under test is the one the design rests on: a checkpoint is computed
from things that are already durable - the event log and the repository - so it
can be written for a run whose agent is already gone. Nothing here asks an agent
anything (README section 19.1).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from pegasus.checkpoint import (
    MAX_ITEMS,
    CheckpointError,
    agent_is_gone,
    capture,
    fold,
)
from pegasus.enums import EventKind, ExitClass, RunState, ScopeMode, TaskState
from pegasus.events import RunRecorder
from pegasus.worktree import WorktreeManager


@pytest.fixture
def task_with_run(store, project, agent, pegasus_home):
    """A task with a worktree and one run that recorded some work."""
    task = store.create_task(project.id, "reports", scope=[("src/**", ScopeMode.WRITE)])
    workspace = WorktreeManager(store, project).acquire(task, install=False).workspace
    run = store.start_run(task.id, agent.id, workspace_id=workspace.id)
    return store.get_task_by_id(task.id), run, workspace


def test_a_checkpoint_records_what_the_log_saw(store, task_with_run):
    task, run, _ = task_with_run
    recorder = RunRecorder(store, run.id)
    recorder.file_edited("src/reports/api.py")
    recorder.decision("used the existing serializer", rationale="avoids a second shape")
    recorder.blocker("the fixture database has no reports")

    written = fold(store, task, run)

    assert "src/reports/api.py" in written.files_changed
    assert any("used the existing serializer" in item for item in written.done)
    assert "the fixture database has no reports" in written.undone
    assert "the fixture database has no reports" in written.blockers


def test_a_checkpoint_can_be_written_for_a_run_that_died(store, task_with_run):
    """The motivating case. Nothing is asked of the agent, so nothing depends on it
    still being able to answer."""
    task, run, _ = task_with_run
    RunRecorder(store, run.id).file_edited("src/reports/api.py")
    store.finish_run(run.id, ExitClass.CRASH, "segfault")

    written = fold(store, task, store.get_run(run.id), phase="CRASH")

    assert written.phase == "CRASH"
    assert "src/reports/api.py" in written.files_changed


def test_git_state_is_captured_from_the_repository_not_the_agent(store, task_with_run):
    task, run, workspace = task_with_run
    target = Path(workspace.path) / "src"
    target.mkdir(parents=True, exist_ok=True)
    (target / "api.py").write_text("x = 1\n", encoding="utf-8")

    written = fold(store, task, run)

    assert written.git_state["branch"] == task.branch
    assert "src/api.py" in written.git_state["untracked"]


def test_files_changed_are_paths_not_records(store, task_with_run):
    """`git_state["diff"]["files"]` carries a dict per file; a checkpoint stores
    the paths, which is what a resuming agent actually reads."""
    task, run, _ = task_with_run
    RunRecorder(store, run.id).file_edited("src/a.py")
    written = fold(store, task, run)
    assert all(isinstance(entry, str) for entry in written.files_changed)


def test_a_second_fold_of_the_same_run_covers_only_what_is_new(store, task_with_run):
    """Windows do not overlap: re-folding events already summarised would double
    every edit in a resuming agent's context."""
    task, run, _ = task_with_run
    recorder = RunRecorder(store, run.id)
    recorder.file_edited("src/first.py")
    first = fold(store, task, run)

    recorder.file_edited("src/second.py")
    second = fold(store, task, run)

    assert second.from_seq == first.to_seq + 1
    assert "src/second.py" in second.files_changed
    # The log half of the second window saw only the new edit. Git reports the
    # whole worktree either way, which is why this asserts on the window.
    assert second.from_seq > first.from_seq


def test_a_new_run_starts_its_own_window(store, task_with_run, agent):
    """Event sequence numbers are per run, so continuing run N's offset into run
    N+1 would fold an empty range."""
    task, first_run, workspace = task_with_run
    RunRecorder(store, first_run.id).file_edited("src/first.py")
    fold(store, task, first_run)

    second_run = store.start_run(task.id, agent.id, workspace_id=workspace.id)
    RunRecorder(store, second_run.id).file_edited("src/second.py")
    written = fold(store, task, second_run)

    assert written.from_seq == 1
    assert written.run_id == second_run.id


def test_a_missing_workspace_degrades_rather_than_raising(store, task_with_run):
    """A checkpoint that loses its Git half is worth far more than no checkpoint."""
    task, run, workspace = task_with_run
    RunRecorder(store, run.id).file_edited("src/a.py")

    written = fold(store, task, run, workspace_path=Path(workspace.path) / "gone")

    assert written.git_state == {}
    assert "src/a.py" in written.files_changed


def test_the_summary_counts_rather_than_narrates(store, task_with_run):
    task, run, _ = task_with_run
    recorder = RunRecorder(store, run.id)
    recorder.file_edited("src/a.py")
    recorder.blocker("stuck")

    written = fold(store, task, run)

    assert "1 file(s) edited" in written.summary
    assert "1 blocker(s)" in written.summary


def test_a_denied_write_is_carried_as_something_still_open(store, task_with_run):
    """A resuming agent must not spend its orientation budget rediscovering that a
    path was refused."""
    task, run, _ = task_with_run
    store.append_event(
        run.id,
        EventKind.SCOPE_DENIED,
        {"path": "src/other/api.py", "intent": "WRITE", "reason": "outside scope"},
    )

    written = fold(store, task, run)

    assert any("src/other/api.py" in item for item in written.undone)


# --- capture: the agent is already gone ------------------------------------


def stale(store, run, seconds: int = 3600) -> None:
    """Move a run's heartbeat into the past, the way a killed process would."""
    past = (datetime.now().astimezone() - timedelta(seconds=seconds)).isoformat()
    store.conn.execute("UPDATE run SET heartbeat_at = ? WHERE id = ?", (past, run.id))


def test_a_run_whose_agent_stopped_beating_is_recognised(store, task_with_run):
    """The runner beats every second while it lives, so a minute of silence means
    whatever was beating has stopped. The heartbeat is used rather than the pid:
    pids are reused, and probing one is not portable."""
    _, run, _ = task_with_run
    assert not agent_is_gone(store.get_run(run.id))

    stale(store, run)

    assert agent_is_gone(store.get_run(run.id))


def test_a_closed_run_is_never_gone(store, task_with_run):
    """It ended, and its ending was recorded. "Gone" is a question about a run the
    database still believes is live."""
    _, run, _ = task_with_run
    store.finish_run(run.id, ExitClass.SUCCESS, "done")
    stale(store, run)
    assert not agent_is_gone(store.get_run(run.id))


def test_a_run_that_never_beat_at_all_counts_as_gone(store, task_with_run):
    _, run, _ = task_with_run
    store.conn.execute("UPDATE run SET heartbeat_at = NULL WHERE id = ?", (run.id,))
    assert agent_is_gone(store.get_run(run.id))


def test_capture_closes_an_abandoned_run_and_leaves_the_task_resumable(
    store, task_with_run
):
    """The motivating case for step 10: the process died and nothing told the
    database. Folding without closing would attach a checkpoint to a run that still
    claims to be running, and the task could never be picked up again."""
    task, run, _ = task_with_run
    RunRecorder(store, run.id).file_edited("src/reports/api.py")
    stale(store, run)

    result = capture(store, task)

    assert result.closed_abandoned_run
    assert store.get_run(run.id).state is RunState.FINISHED
    assert store.get_run(run.id).exit_class is ExitClass.CRASH
    assert store.get_task_by_id(task.id).state is TaskState.INTERRUPTED
    assert "src/reports/api.py" in result.checkpoint.files_changed


def test_capture_leaves_a_live_run_alone(store, task_with_run):
    """A checkpoint is a window over the log and windows do not overlap; the
    runner will fold the rest when it finishes."""
    task, run, _ = task_with_run
    RunRecorder(store, run.id).file_edited("src/a.py")

    result = capture(store, task)

    assert not result.closed_abandoned_run
    assert store.get_run(run.id).state is not RunState.FINISHED
    assert result.checkpoint.id is not None


def test_capture_refuses_a_task_that_never_ran(store, project, pegasus_home):
    task = store.create_task(project.id, "never ran", scope=[("src/**", ScopeMode.WRITE)])
    with pytest.raises(CheckpointError, match="no runs"):
        capture(store, task)


# --- a checkpoint is not a copy of the conversation ------------------------


def test_the_prompt_never_reaches_the_checkpoint(store, task_with_run):
    """The design's central claim: a resuming agent is given durable state, not a
    transcript. `read_log` has no case for PROMPT_SENT, so there is no path by
    which one could arrive."""
    task, run, _ = task_with_run
    recorder = RunRecorder(store, run.id)
    recorder.prompt_sent("SECRET-CONVERSATION-MARKER: a long instruction to the agent")
    recorder.file_edited("src/a.py")

    written = fold(store, task, run)

    assert "SECRET-CONVERSATION-MARKER" not in json.dumps(written.model_dump())


def test_checkpoint_lists_are_capped_and_say_what_was_dropped(store, task_with_run):
    """A run that touched four hundred files must not produce a checkpoint that
    cannot fit in the next agent's context - that is the whole-repository problem
    one layer down. Truncation is reported rather than silent."""
    task, run, _ = task_with_run
    recorder = RunRecorder(store, run.id)
    for index in range(MAX_ITEMS + 20):
        recorder.blocker(f"blocker {index}")

    written = fold(store, task, run)

    assert len(written.blockers) == MAX_ITEMS + 1
    assert written.blockers[-1] == "... and 20 more blockers"
    assert len(written.undone) == MAX_ITEMS + 1
    assert written.undone[-1].endswith("more open")


def test_a_file_is_listed_once_however_the_two_sources_spelled_it(store, checked_repo):
    """The duplicate `files_changed` bug, stated as a rule.

    A checkpoint's file list is built from two sources that describe the same
    file differently: git reports repo-relative POSIX paths, and a tool event
    reports whatever the agent said - usually an absolute native path. Comparing
    those raw strings puts the relative and the absolute spelling of one file in
    the list as two entries, and the next agent is told there are two files when
    there is one.
    """
    from pegasus.scope import normalize

    root = "C:/work/T-001"
    spellings = [
        "src/pegasus_smoke.py",
        r"C:\work\T-001\src\pegasus_smoke.py",
        "C:/work/T-001/src/pegasus_smoke.py",
        "./src/pegasus_smoke.py",
    ]
    assert len({normalize(p, root) for p in spellings}) == 1

    # A path genuinely outside the worktree must not be normalized into looking
    # like an in-scope relative one - it stays absolute so it stays distinct.
    assert normalize("C:/elsewhere/other.py", root) == "C:/elsewhere/other.py"
