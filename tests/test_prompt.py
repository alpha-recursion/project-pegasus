"""The resume packet: what a second agent is told about the first one's work.

This is where the project's governing claim is either true or not:

    The task must survive the agent. The project should remember; the agent
    should not have to carry the entire conversation.

So the assertions here are as much about what the prompt does *not* contain as
about what it does. A resuming agent gets durable state - paths, commits,
decisions, blockers, Git, the last verdict - and is told to confirm it against the
repository. It does not get a transcript, because no transcript was ever stored.
"""

from __future__ import annotations

import pytest

from pegasus.checkpoint import fold
from pegasus.enums import ScopeMode
from pegasus.events import RunRecorder
from pegasus.prompt import MAX_RESUME_ITEMS, build_task_prompt
from pegasus.worktree import WorktreeManager


@pytest.fixture
def task_run_workspace(store, project, agent, pegasus_home):
    task = store.create_task(
        project.id, "reports", scope=[("src/**", ScopeMode.WRITE)], objective="Fix the totals"
    )
    workspace = WorktreeManager(store, project).acquire(task, install=False).workspace
    run = store.start_run(task.id, agent.id, workspace_id=workspace.id)
    return store.get_task_by_id(task.id), run, workspace


def prompt_for(store, task, workspace, checkpoint=None) -> str:
    return build_task_prompt(store, task, workspace, checkpoint)


# --- a first run ------------------------------------------------------------


def test_a_first_run_is_told_the_objective_and_its_boundary(store, task_run_workspace):
    task, _, workspace = task_run_workspace
    prompt = prompt_for(store, task, workspace)

    assert "Fix the totals" in prompt
    assert "You may edit only these paths" in prompt
    assert "src/**" in prompt
    # No previous work, so no resume section is invented.
    assert "# Previous work on this task" not in prompt


def test_a_first_run_is_told_why_the_boundary_exists(store, task_run_workspace):
    """A denial should read as a boundary rather than as a malfunction."""
    task, _, workspace = task_run_workspace
    assert "another" in prompt_for(store, task, workspace).lower()


def test_a_failure_no_checkpoint_describes_still_reaches_the_next_agent(
    store, task_run_workspace
):
    """A task can reach its first agent already carrying work and a failed
    verification - changes adopted from a conversation - with no run ever folded
    into a checkpoint. The agent is there to fix what failed, so it is told."""
    from pegasus.enums import VerificationKind

    task, _, workspace = task_run_workspace
    store.record_verification(
        task.id,
        VerificationKind.TASK,
        passed=False,
        newly_failing=["tests/test_reports.py::test_totals"],
        detail={"checks": []},
    )

    prompt = prompt_for(store, task, workspace)

    assert "# Where this task stands" in prompt
    assert "tests/test_reports.py::test_totals" in prompt
    assert "claim to confirm" in prompt


def test_an_unconfigured_project_is_not_reported_to_the_agent_as_a_failure(
    store, task_run_workspace
):
    """"No checks are configured" is recorded as passed=False, and it says
    nothing is wrong with the code. Handing it to an agent as a failure would
    send it hunting for a bug that does not exist."""
    from pegasus.enums import NO_CHECKS_REASON, VerificationKind

    task, _, workspace = task_run_workspace
    store.record_verification(
        task.id,
        VerificationKind.TASK,
        passed=False,
        detail={"checks": [], "reason": NO_CHECKS_REASON, "no_checks": True},
    )

    assert "# Where this task stands" not in prompt_for(store, task, workspace)


# --- resuming ---------------------------------------------------------------


def test_the_resume_section_carries_what_was_done_and_what_is_open(
    store, task_run_workspace
):
    task, run, workspace = task_run_workspace
    recorder = RunRecorder(store, run.id)
    recorder.file_edited("src/reports/api.py")
    recorder.decision("kept the existing serializer", rationale="avoids a second shape")
    recorder.blocker("the fixture database has no reports")
    checkpoint = fold(store, task, run)

    prompt = prompt_for(store, task, workspace, checkpoint)

    assert "src/reports/api.py" in prompt
    assert "kept the existing serializer" in prompt
    assert "the fixture database has no reports" in prompt


def test_the_resume_section_is_a_hint_not_an_instruction(store, task_run_workspace):
    """A resuming agent verifies before it trusts (section 19.2): the narrative
    orients it, the branch and the tests are the evidence."""
    task, run, workspace = task_run_workspace
    RunRecorder(store, run.id).file_edited("src/a.py")
    checkpoint = fold(store, task, run)

    prompt = prompt_for(store, task, workspace, checkpoint)

    assert "hint, not as fact" in prompt
    assert "confirm before building on it" in prompt


def test_no_conversation_crosses_between_runs(store, task_run_workspace):
    """The claim the whole design rests on. The first run's instruction is recorded
    in its log for audit, and there is no path from there into the next prompt."""
    task, run, workspace = task_run_workspace
    recorder = RunRecorder(store, run.id)
    recorder.prompt_sent("SECRET-CONVERSATION-MARKER: everything the last agent was told")
    recorder.file_edited("src/a.py")
    checkpoint = fold(store, task, run)

    prompt = prompt_for(store, task, workspace, checkpoint)

    assert "SECRET-CONVERSATION-MARKER" not in prompt


def test_the_resume_section_is_bounded(store, task_run_workspace):
    """The checkpoint is a record and can afford to be complete; the prompt is a
    budget, and the agent spends it reading. Four hundred paths bury the objective
    they were supposed to support."""
    task, run, workspace = task_run_workspace
    recorder = RunRecorder(store, run.id)
    for index in range(MAX_RESUME_ITEMS + 10):
        recorder.file_edited(f"src/module_{index}.py")
    checkpoint = fold(store, task, run)

    prompt = prompt_for(store, task, workspace, checkpoint)

    assert "src/module_0.py" in prompt
    assert f"src/module_{MAX_RESUME_ITEMS + 9}.py" not in prompt
    # Truncation is announced: an agent that knows a list is cut goes and looks.
    assert "more - read the branch" in prompt


def test_git_state_is_rendered_as_facts_not_as_a_stored_blob(store, task_run_workspace):
    """The blob is a record for the orchestrator. Pasting it into a prompt spends
    context on keys the agent cannot use."""
    task, run, workspace = task_run_workspace
    from pathlib import Path

    target = Path(workspace.path) / "src"
    target.mkdir(parents=True, exist_ok=True)
    (target / "api.py").write_text("x = 1\n", encoding="utf-8")
    checkpoint = fold(store, task, run)

    prompt = prompt_for(store, task, workspace, checkpoint)

    assert "Git left at:" in prompt
    assert "uncommitted changes" in prompt
    assert "'untracked':" not in prompt  # no raw dict


def test_the_last_verdict_is_stated_as_something_to_re_check(
    store, task_run_workspace
):
    task, run, workspace = task_run_workspace
    from pegasus.enums import VerificationKind

    store.record_verification(
        task.id,
        VerificationKind.TASK,
        passed=False,
        newly_failing=["tests/test_reports.py::test_totals"],
    )
    checkpoint = fold(store, task, run)

    prompt = prompt_for(store, task, workspace, checkpoint)

    assert "Verification last failed" in prompt
    assert "tests/test_reports.py::test_totals" in prompt


def test_finishing_instructions_keep_integration_with_the_orchestrator(
    store, task_run_workspace
):
    """Merging and history rewriting are the orchestrator's, not the agent's."""
    task, _, workspace = task_run_workspace
    prompt = prompt_for(store, task, workspace)
    for forbidden in ("merge", "rebase", "push", "Git history"):
        assert forbidden in prompt


def test_the_agent_is_never_told_to_commit(store, task_run_workspace):
    """The pipeline commits; the agent does not have to.

    An agent that commits for itself walks past the gate deciding what the task
    changed, and the `.git` scope floor denies it anyway - so a prompt asking for
    a commit produces a guaranteed SCOPE_DENIED on every single run.
    """
    task, _, workspace = task_run_workspace
    prompt = prompt_for(store, task, workspace)
    assert "Commit your work" not in prompt
    assert "Do not commit" in prompt
