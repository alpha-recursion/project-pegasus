"""The human package around a durable checkpoint (README section 19)."""

from __future__ import annotations

from pegasus.checkpoint import fold
from pegasus.enums import ExitClass, ScopeMode
from pegasus.events import RunRecorder
from pegasus.handoff import HandoffError, build, render
from pegasus.worktree import WorktreeManager


def checkpointed_task(store, project, agent, pegasus_home):
    task = store.create_task(
        project.id,
        "reports",
        objective="Repair report totals without changing the public API.",
        scope=[("src/**", ScopeMode.WRITE)],
    )
    workspace = WorktreeManager(store, project).acquire(task, install=False).workspace
    run = store.start_run(task.id, agent.id, workspace_id=workspace.id)
    recorder = RunRecorder(store, run.id)
    recorder.file_edited("src/reports/api.py")
    recorder.decision("kept the existing serializer", rationale="reports read its shape")
    recorder.blocker("fixture database has no reports")
    # These resemble information a careless formatter might accidentally carry.
    recorder.prompt_sent("CONVERSATION-MARKER: do not leak this transcript")
    store.finish_run(run.id, ExitClass.CRASH, "agent stopped")
    task = store.get_task_by_id(task.id)
    fold(store, task, store.get_run(run.id))
    return task


def test_handoff_has_the_fixed_human_sections(store, project, agent, pegasus_home):
    task = checkpointed_task(store, project, agent, pegasus_home)

    package = render(build(store, store.get_task_by_id(task.id)))

    for heading in (
        "Objective",
        "Current phase",
        "Completed work",
        "Unfinished work",
        "Important decisions",
        "Files changed",
        "Git commit and state",
        "Test status",
        "Blockers",
        "Relevant memory references",
    ):
        assert f"## {heading}" in package
    assert "Repair report totals" in package
    assert "kept the existing serializer" in package
    assert "src/reports/api.py" in package
    # A task that has taught the project nothing says so, rather than omitting
    # the section and leaving a reader to wonder whether it was checked.
    assert "has not contributed any durable project memory" in package


def test_handoff_excludes_conversation_prompts_repository_and_duplicate_history(
    store, project, agent, pegasus_home
):
    """The prohibited sources are not read, not merely hidden at render time."""
    task = checkpointed_task(store, project, agent, pegasus_home)

    package = render(build(store, store.get_task_by_id(task.id)))

    for excluded in (
        "CONVERSATION-MARKER",
        "do not leak this transcript",
        "target repo\\n",  # content of the full repository's README
        "PROMPT_SENT",      # event history is not duplicated into the package
    ):
        assert excluded not in package


def test_handoff_can_be_generated_after_an_agent_is_gone(store, project, agent, pegasus_home):
    task = checkpointed_task(store, project, agent, pegasus_home)

    package = build(store, store.get_task_by_id(task.id))

    assert package.checkpoint.run_id == store.latest_run(task.id).id
    assert "INTERRUPTED" in render(package)


def test_handoff_refuses_to_make_up_continuity_without_a_checkpoint(store, project):
    task = store.create_task(project.id, "untouched", scope=[("src/**", ScopeMode.WRITE)])

    try:
        build(store, task)
    except HandoffError as exc:
        assert "no checkpoint" in str(exc)
    else:
        raise AssertionError("a handoff without a checkpoint must fail")
