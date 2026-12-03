"""One task, create to complete - and one task that does not make it.

This is what build step 9 is for. Every piece here was built in steps 1-8; what is
under test is that they connect, that the task's own lifecycle is driven rather
than forced, and that the two rules the design will not bend on hold:

  * a task is COMPLETED because the project's checks say so, never because an
    agent exited zero (README section 11.4);
  * an agent stopping does not end the task - it is captured, checkpointed and
    left resumable in the state that says *why* it stopped (section 19).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from pegasus.adapters import AgentRunner, Capabilities, ClaudeCodeAdapter
from pegasus.enums import ExitClass, RESUMABLE_TASK_STATES, RiskTier, ScopeMode, TaskState
from pegasus.pipeline import AUTO_APPROVER, PipelineError, TaskPipeline
from pegasus.scope import Intent, ScopeEnforcer
from pegasus.verify import VerificationRunner

FAKE = str(Path(__file__).with_name("fake_agent.py"))

# `checked_repo` and `checked_project` come from conftest.py - one steerable check
# built once per session and copied per test.


class FakeAgentAdapter(ClaudeCodeAdapter):
    """Claude Code's real parsing and classification, pointed at the fake binary."""

    key = "fake_agent"
    display_name = "Fake Agent"

    def __init__(self, script: str = "real_edit") -> None:
        super().__init__(
            Capabilities(
                executable=sys.executable,
                version="0.0.1-fake",
                flags={"print": "--print", "output_format": "--output-format"},
                non_interactive=True,
                stream_json=True,
                permission_hook=True,
                reports_usage=True,
            )
        )
        self.script = script

    def build_command(self, ctx):
        return [sys.executable, FAKE, "--script", self.script, ctx.prompt]


@pytest.fixture
def pipeline(store, checked_project, pegasus_home):
    return TaskPipeline(store, checked_project)


@pytest.fixture
def baselined(store, checked_project, pipeline):
    """A baseline captured before any agent ran - the honest starting point."""
    return VerificationRunner(store, checked_project).capture_baseline()


def make_task(store, project, title="reports", scope=(("src/**", ScopeMode.WRITE),), **kwargs):
    return store.create_task(project.id, title, scope=list(scope), **kwargs)


# --- prepare ---------------------------------------------------------------


def test_prepare_promotes_a_task_and_gives_it_a_worktree(store, checked_project, pipeline):
    """RUNNING reached from DISCOVERED is a state no scheduler can interpret, so
    the promotion is explicit rather than implied by starting a run."""
    task = make_task(store, checked_project)
    assert task.state is TaskState.DISCOVERED

    prepared = pipeline.prepare(task, install=False)

    assert prepared.state is TaskState.READY
    assert store.workspace_for_task(task.id) is not None
    assert prepared.branch and prepared.base_commit


def test_prepare_refuses_a_task_with_no_scope(store, checked_project, pipeline):
    task = make_task(store, checked_project, scope=())
    with pytest.raises(PipelineError, match="no file scope"):
        pipeline.prepare(task, install=False)


def test_a_tripped_global_breaker_stops_before_worktree_provisioning(
    store, checked_project, pipeline, agent
):
    """A global systemic fault halts scheduling before it spends setup work."""
    store.set_setting("max_consecutive_failures", 1)
    failed = make_task(store, checked_project, "broken")
    run = store.start_run(failed.id, agent.id)
    store.finish_run(run.id, ExitClass.AUTH_ERROR)
    waiting = make_task(store, checked_project, "waiting")

    with pytest.raises(PipelineError, match="scheduling halted"):
        pipeline.prepare(waiting, install=False)
    assert store.workspace_for_task(waiting.id) is None


def test_prepare_blocks_a_task_whose_dependency_is_unfinished(
    store, checked_project, pipeline
):
    """Safe parallelism, not maximum parallelism: an unmet dependency is a reason
    to wait, and the task says so rather than racing."""
    from pegasus.enums import EdgeKind

    first = make_task(store, checked_project, "first")
    second = make_task(store, checked_project, "second")
    store.add_edge(second.id, first.id, EdgeKind.DEPENDS_ON)

    with pytest.raises(PipelineError, match="depends on unfinished work"):
        pipeline.prepare(second, install=False)
    assert store.get_task_by_id(second.id).state is TaskState.BLOCKED


def test_provisioning_can_be_withheld(store, checked_project, pipeline):
    """Creating a branch, a checkout and running installs is a side effect worth
    asking for; the CLI's `run` does not do it behind the user's back."""
    task = make_task(store, checked_project)
    pipeline.prepare(task, provision=False)
    assert store.workspace_for_task(task.id) is None


def test_the_runner_records_that_an_agent_holds_the_task(
    store, checked_project, pipeline, agent
):
    """ASSIGNED and RUNNING belong to the task, not only to the run - otherwise a
    task looks idle while an agent is editing its files."""
    task = pipeline.prepare(make_task(store, checked_project), install=False)
    runner = AgentRunner(store, checked_project, FakeAgentAdapter(), agent)

    runner._advance(task, TaskState.ASSIGNED)

    assert store.get_task_by_id(task.id).state is TaskState.ASSIGNED


def test_the_runner_never_forces_a_transition_the_lifecycle_rejects(
    store, checked_project, agent
):
    """An illegal transition means the task did not arrive by a path the lifecycle
    knows about; writing the state anyway is what stops it being a state machine."""
    task = make_task(store, checked_project)
    runner = AgentRunner(store, checked_project, FakeAgentAdapter(), agent)

    runner._advance(task, TaskState.ASSIGNED)

    assert store.get_task_by_id(task.id).state is TaskState.DISCOVERED


# --- the whole lifecycle ---------------------------------------------------


def test_a_task_goes_from_created_to_completed(
    store, checked_project, pipeline, agent, baselined
):
    """The step 9 case: create, assign, isolate, run, capture, verify, checkpoint,
    review, complete."""
    task = make_task(store, checked_project)

    result = pipeline.advance(task, FakeAgentAdapter("real_edit"), agent, install=False)

    assert result.completed
    assert result.task.state is TaskState.COMPLETED
    assert result.outcome.ok
    assert result.capture.commit is not None
    assert result.verification.passed
    assert result.checkpoint is not None
    assert result.review.approved_by == AUTO_APPROVER


def test_the_agents_work_becomes_a_commit_on_the_tasks_branch(
    store, checked_project, pipeline, agent, baselined
):
    """A checkpoint that points at uncommitted files is resumable by nobody: the
    work exists in one directory on one machine. The branch is the handoff."""
    task = make_task(store, checked_project)
    result = pipeline.advance(task, FakeAgentAdapter("real_edit"), agent, install=False)

    workspace = store.workspace_for_task(task.id)
    subject = subprocess.run(
        ["git", "-C", workspace.path, "log", "-1", "--format=%s"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    assert result.capture.committed == ["src/reports/api.py"]
    assert task.ref in subject


def test_the_commit_is_attributed_to_the_agent_not_the_developer(
    store, checked_project, pipeline, agent, baselined
):
    """A commit that claims a human wrote it is a lie the history keeps."""
    task = make_task(store, checked_project)
    pipeline.advance(task, FakeAgentAdapter("real_edit"), agent, install=False)

    author = subprocess.run(
        ["git", "-C", store.workspace_for_task(task.id).path, "log", "-1", "--format=%an"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    assert author == agent.name


def test_the_checkpoint_carries_the_verification_result(
    store, checked_project, pipeline, agent, baselined
):
    task = make_task(store, checked_project)
    result = pipeline.advance(task, FakeAgentAdapter("real_edit"), agent, install=False)

    assert result.checkpoint.test_state["verification"]["passed"] is True
    assert result.checkpoint.test_state["verification"]["compared_to_baseline"] is True


# --- the agent's claim is not the verdict ----------------------------------


def test_a_clean_exit_does_not_complete_a_task_that_broke_a_check(
    store, checked_project, pipeline, agent, baselined
):
    """The rule the whole gate exists for: the agent said it was done and the
    checks say otherwise, so the checks win."""
    task = make_task(store, checked_project)

    result = pipeline.advance(task, FakeAgentAdapter("real_edit_breaking"), agent, install=False)

    assert result.outcome.ok  # the agent itself succeeded
    assert not result.completed
    assert result.task.state is TaskState.TEST_FAILURE
    assert result.verification.newly_failing == ["tests/test_reports.py::test_totals"]


def test_a_broken_task_is_not_failed_it_is_fixable(
    store, checked_project, pipeline, agent, baselined
):
    """TEST_FAILURE is not FAILED: the work exists, on a branch, and can be
    corrected by the next run."""
    task = make_task(store, checked_project)
    result = pipeline.advance(task, FakeAgentAdapter("real_edit_breaking"), agent, install=False)

    assert result.task.state in RESUMABLE_TASK_STATES
    assert result.capture.commit is not None


def test_a_project_with_no_checks_cannot_complete_a_task(
    store, git_repo, agent, pegasus_home
):
    """Otherwise every task on an unconfigured project auto-completes, which is
    the "the agent said so" failure wearing a gate's clothes."""
    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    pipeline = TaskPipeline(store, project)
    task = make_task(store, project)

    result = pipeline.advance(task, FakeAgentAdapter("real_edit"), agent, install=False)

    assert not result.completed
    # Not TEST_FAILURE: nothing ran, so nothing failed. The gate still holds.
    assert result.task.state is TaskState.NO_CHECKS
    assert "no verification commands" in result.verification.reason
    assert result.verification.record.detail.get("no_checks") is True


READ_ONLY = (("**", ScopeMode.READ),)


def test_a_read_only_task_with_no_checks_completes(store, git_repo, agent, pegasus_home):
    """An analysis task declared with no write scope, that changed nothing, has
    nothing a check could disprove - so "unverified" has nothing to be about."""
    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    pipeline = TaskPipeline(store, project)
    task = make_task(store, project, scope=READ_ONLY)

    result = pipeline.advance(task, FakeAgentAdapter("report"), agent, install=False)

    assert result.completed
    assert result.task.state is TaskState.COMPLETED
    assert result.verification.passed
    assert result.verification.record.detail.get("read_only") is True


def test_a_read_only_task_whose_branch_carries_work_is_not_exempt(
    store, git_repo, agent, pegasus_home
):
    """The exemption is for a task that changed nothing. A commit on its branch is
    work the integration gate would merge, and no check has looked at it."""
    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    pipeline = TaskPipeline(store, project)
    task = pipeline.prepare(make_task(store, project, scope=READ_ONLY), install=False)
    workspace = Path(store.workspace_for_task(task.id).path)
    (workspace / "stray.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "stray.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(workspace), "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-qm", "stray"],
        check=True,
    )
    store.set_task_state(task.id, TaskState.VERIFYING, force=True)

    outcome = pipeline.verify(store.get_task_by_id(task.id))

    assert not outcome.passed
    assert store.get_task_by_id(task.id).state is TaskState.NO_CHECKS


def test_a_read_only_task_with_passing_checks_completes_normally(
    store, checked_project, pipeline, agent, baselined
):
    """Configured checks are run for a read-only task exactly as for any other."""
    task = make_task(store, checked_project, scope=READ_ONLY)

    result = pipeline.advance(task, FakeAgentAdapter("report"), agent, install=False)

    assert result.task.state is TaskState.COMPLETED
    assert result.verification.run.checks  # the checks really ran
    assert "read_only" not in result.verification.record.detail


def test_failing_configured_checks_are_still_test_failure(
    store, checked_project, pipeline, agent, baselined
):
    """The exemption must not soften a real failure into "no checks"."""
    task = make_task(store, checked_project)

    result = pipeline.advance(task, FakeAgentAdapter("real_edit_breaking"), agent, install=False)

    assert result.task.state is TaskState.TEST_FAILURE
    assert result.verification.newly_failing
    assert "no_checks" not in result.verification.record.detail


def test_configuring_checks_then_re_verifying_moves_a_no_checks_task_on(
    store, git_repo, agent, pegasus_home
):
    """NO_CHECKS is a configuration gap, so its way out is `verify`, not a rerun."""
    from pegasus.enums import CheckKind, CommandSource

    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    pipeline = TaskPipeline(store, project)
    task = make_task(store, project)
    pipeline.advance(task, FakeAgentAdapter("real_edit"), agent, install=False)
    assert store.get_task_by_id(task.id).state is TaskState.NO_CHECKS

    store.set_verification_command(
        project.id, CheckKind.TEST, f'"{sys.executable}" -c "pass"',
        source=CommandSource.CONFIGURED,
    )
    outcome = pipeline.verify(store.get_task_by_id(task.id))

    assert outcome.passed
    assert store.get_task_by_id(task.id).state is TaskState.REVIEWING


# --- an agent stopping is not the task stopping ----------------------------


@pytest.mark.parametrize(
    "script,state",
    [
        ("quota", TaskState.QUOTA_EXHAUSTED),
        ("crash", TaskState.INTERRUPTED),
        ("max_turns", TaskState.BUDGET_EXCEEDED),
    ],
)
def test_an_interrupted_run_leaves_a_resumable_task(
    store, checked_project, pipeline, agent, baselined, script, state
):
    """Each ending routes differently and each stays resumable. Quota hands off to
    another provider; collapsing them into FAILED would lose that."""
    task = make_task(store, checked_project)

    result = pipeline.advance(task, FakeAgentAdapter(script), agent, install=False)

    assert result.stage == "interrupted"
    assert result.task.state is state
    assert result.resumable
    assert result.checkpoint is not None


def test_an_interrupted_run_keeps_its_worktree_and_branch(
    store, checked_project, pipeline, agent, baselined
):
    """Git owns the code. Throwing away a stopped task's workspace would be the
    orchestrator destroying work it does not own."""
    task = make_task(store, checked_project)
    pipeline.advance(task, FakeAgentAdapter("quota"), agent, install=False)

    workspace = store.workspace_for_task(task.id)
    assert workspace is not None and Path(workspace.path).exists()
    branches = subprocess.run(
        ["git", "-C", str(checked_project.repo_path), "branch", "--list"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert store.get_task_by_id(task.id).branch in branches


def test_an_interrupted_agents_partial_work_is_still_captured(
    store, checked_project, pipeline, agent, baselined
):
    """Half-finished work is exactly what the next agent needs; leaving it
    uncommitted would strand it on one machine."""
    task = make_task(store, checked_project)
    workspace_before = None

    # The `quota` script writes nothing, so stage the partial work the way an
    # interrupted agent would have left it.
    prepared = pipeline.prepare(task, install=False)
    target = Path(store.workspace_for_task(task.id).path) / "src" / "half.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# half done\n", encoding="utf-8")

    result = pipeline.advance(prepared, FakeAgentAdapter("quota"), agent, install=False)

    assert result.capture.commit is not None
    assert "src/half.py" in result.capture.committed


def test_a_second_run_continues_from_the_checkpoint(
    store, checked_project, pipeline, agent, baselined
):
    """Handoff needs no machinery: run N+1 is the same call on the same task."""
    task = make_task(store, checked_project)
    pipeline.advance(task, FakeAgentAdapter("quota"), agent, install=False)

    interrupted = store.get_task_by_id(task.id)
    assert store.latest_checkpoint(task.id) is not None

    resumed = pipeline.prepare(interrupted, install=False)
    result = pipeline.advance(resumed, FakeAgentAdapter("real_edit"), agent, install=False)

    assert result.completed
    assert len(store.list_runs(task.id)) == 2
    assert store.list_runs(task.id)[-1].attempt == 2


# --- the review gate -------------------------------------------------------


def test_a_low_risk_verified_change_needs_nobody(
    store, checked_project, pipeline, agent, baselined
):
    """Making a human approve every trivial change is how a review gate stops
    being read, and then the risky one passes with the rest."""
    task = make_task(store, checked_project)
    result = pipeline.advance(task, FakeAgentAdapter("real_edit"), agent, install=False)

    assert result.review.required_human is False
    assert result.review.approved_by == AUTO_APPROVER
    assert result.completed


def test_a_higher_risk_change_waits_for_a_human(
    store, checked_project, pipeline, agent, baselined
):
    task = make_task(store, checked_project)
    store.conn.execute(
        "UPDATE task SET risk_tier = ? WHERE id = ?", (RiskTier.HIGH.value, task.id)
    )

    result = pipeline.advance(
        store.get_task_by_id(task.id), FakeAgentAdapter("real_edit"), agent, install=False
    )

    assert not result.completed
    assert result.awaiting_human
    assert result.task.state is TaskState.REVIEWING
    assert result.review.required_human is True


def test_a_human_approval_completes_a_reviewed_task(
    store, checked_project, pipeline, agent, baselined
):
    task = make_task(store, checked_project)
    store.conn.execute(
        "UPDATE task SET risk_tier = ? WHERE id = ?", (RiskTier.HIGH.value, task.id)
    )
    pipeline.advance(
        store.get_task_by_id(task.id), FakeAgentAdapter("real_edit"), agent, install=False
    )

    review = pipeline.approve(store.get_task_by_id(task.id), approved_by="sam")

    assert review.approved and review.approved_by == "sam"
    assert store.get_task_by_id(task.id).state is TaskState.COMPLETED


def test_approval_is_refused_for_a_task_that_was_never_reviewed(
    store, checked_project, pipeline, agent, baselined
):
    """Approval cannot be used to skip the checks: a task that failed verification
    never reached the gate, so there is nothing to approve."""
    task = make_task(store, checked_project)
    result = pipeline.advance(task, FakeAgentAdapter("real_edit_breaking"), agent, install=False)

    assert result.task.state is TaskState.TEST_FAILURE
    with pytest.raises(PipelineError, match="no review to approve"):
        pipeline.approve(result.task, approved_by="sam")


def test_approval_is_refused_once_a_reviewed_task_has_moved_on(
    store, checked_project, pipeline, agent, baselined
):
    """The second half of the same rule: a review row is not a standing permit."""
    task = make_task(store, checked_project)
    store.conn.execute(
        "UPDATE task SET risk_tier = ? WHERE id = ?", (RiskTier.HIGH.value, task.id)
    )
    pipeline.advance(
        store.get_task_by_id(task.id), FakeAgentAdapter("real_edit"), agent, install=False
    )
    store.set_task_state(task.id, TaskState.READY)

    with pytest.raises(PipelineError, match="not REVIEWING"):
        pipeline.approve(store.get_task_by_id(task.id), approved_by="sam")


def test_an_out_of_scope_change_is_left_uncommitted_and_escalated(
    store, checked_project, pipeline, agent, baselined
):
    """An out-of-scope write means the decomposition was wrong (section 10.1). No
    amount of green tests makes that safe to merge unexamined."""
    task = make_task(store, checked_project)

    result = pipeline.advance(task, FakeAgentAdapter("out_of_scope"), agent, install=False)

    assert result.capture.out_of_scope == ["docs/notes.md"]
    assert "src/reports/api.py" in result.capture.committed
    assert not result.completed
    assert result.task.state is TaskState.NEEDS_HUMAN
    assert result.review.required_human is True


def test_an_earlier_runs_denial_does_not_escalate_a_later_clean_run(
    store, checked_project, pipeline, agent, baselined
):
    """A denial belongs to the run that earned it, not to the task forever.

    The event log is immutable, so run N's denial is still readable during run
    N+1. Counting it task-wide made one denial escalate every later run: the task
    went NEEDS_HUMAN -> READY -> rerun -> NEEDS_HUMAN with no clean exit, and
    since NEEDS_HUMAN cannot reach REVIEWING, COMPLETED became unreachable.
    """
    task = make_task(store, checked_project)

    # An earlier attempt reached out of scope and was denied, through the real
    # enforcer rather than a hand-written row.
    earlier = store.start_run(task.id, agent.id)
    ScopeEnforcer.for_task(store, task, run_id=earlier.id).enforce(
        "docs/notes.md", Intent.WRITE
    )
    store.finish_run(earlier.id, ExitClass.CRASH)
    assert len(store.scope_denials(checked_project.id, task_id=task.id)) == 1

    # The operator looks, accepts it, and sends the task round again. This run
    # writes only inside scope and earns nothing new.
    clean = pipeline.advance(task, FakeAgentAdapter(), agent, install=False)

    assert store.scope_denials(checked_project.id, task_id=task.id), (
        "the earlier denial must remain in the log - it is history, not noise"
    )
    assert clean.review is not None and clean.review.required_human is False
    assert clean.task.state is not TaskState.NEEDS_HUMAN


def test_review_notes_count_only_the_current_runs_denials(
    store, checked_project, pipeline, agent
):
    """The notes on a *new* review must not add up the task's whole history.

    Regression for the same class of bug as the test above, but on the text a
    person actually reads rather than just the state: a task whose run N-1 was
    denied once and whose run N is *also* denied once - by a different path -
    must report "1", not "2", or a review opened after a rerun still blames the
    retry for a mistake that belongs to the attempt before it. Calls `review()`
    directly (rather than driving a full fake agent through a live hook denial)
    to isolate exactly the line this regresses: the `run_id` passed to
    `store.scope_denials`.
    """
    task = make_task(store, checked_project)

    earlier = store.start_run(task.id, agent.id)
    ScopeEnforcer.for_task(store, task, run_id=earlier.id).enforce(
        "docs/notes.md", Intent.WRITE
    )
    store.finish_run(earlier.id, ExitClass.CRASH)

    current = store.start_run(task.id, agent.id)
    ScopeEnforcer.for_task(store, task, run_id=current.id).enforce(
        "docs/other.md", Intent.WRITE
    )

    assert len(store.scope_denials(checked_project.id, task_id=task.id)) == 2, (
        "both denials are real history and neither is deleted"
    )

    review = pipeline.review(task, run=current)

    assert "1 scope denial(s) during the run" in review.notes, review.notes


def test_provisioning_artifacts_are_not_mistaken_for_the_agents_work(
    store, checked_project, pipeline, agent, baselined
):
    """They are untracked by definition; committing them would put a virtualenv on
    the task's branch."""
    store.conn.execute(
        "UPDATE project SET provision_profile = ? WHERE id = ?",
        ('{"artifact_dirs": ["node_modules"]}', checked_project.id),
    )
    pipeline = TaskPipeline(store, store.get_project_by_id(checked_project.id))
    task = pipeline.prepare(make_task(store, checked_project), install=False)
    artifacts = pipeline.worktrees.artifact_dirs()
    assert artifacts == ["node_modules"]
    stray = Path(store.workspace_for_task(task.id).path) / artifacts[0] / "junk.txt"
    stray.parent.mkdir(parents=True, exist_ok=True)
    stray.write_text("x\n", encoding="utf-8")

    capture = pipeline.capture_changes(task)

    assert capture.out_of_scope == []
    assert capture.commit is None


def test_an_agent_killed_mid_run_still_leaves_a_checkpoint(
    store, checked_project, pipeline, agent, baselined
):
    """The step 10 case, end to end: the agent is stopped by force and is gone by
    the time anything is written down. Everything the checkpoint reads - the event
    log and the repository - is already durable, so nothing depends on asking it."""
    task = make_task(store, checked_project)
    store.conn.execute(
        "UPDATE task SET max_wall_seconds = 1 WHERE id = ?", (task.id,)
    )

    result = pipeline.advance(
        store.get_task_by_id(task.id), FakeAgentAdapter("hang"), agent, install=False
    )

    assert result.stage == "interrupted"
    assert result.task.state is TaskState.BUDGET_EXCEEDED
    assert result.resumable
    assert result.checkpoint is not None
    # The Git half survived the kill too: it was read from the repository, not
    # from the process.
    assert result.checkpoint.git_state["branch"] == store.get_task_by_id(task.id).branch


def test_a_resumed_run_is_told_what_the_checkpoint_says_and_nothing_more(
    store, checked_project, pipeline, agent, baselined
):
    """No conversation crosses the boundary between runs - there is nowhere for one
    to have been stored."""
    from pegasus.prompt import build_task_prompt

    task = make_task(store, checked_project)
    pipeline.advance(task, FakeAgentAdapter("quota"), agent, install=False)

    resumed = store.get_task_by_id(task.id)
    prompt = build_task_prompt(
        store,
        resumed,
        store.workspace_for_task(task.id),
        store.latest_checkpoint(task.id),
    )

    assert "# Previous work on this task" in prompt
    assert "You are working on task" in prompt
    # The first run's own instruction does not reappear in the second run's.
    assert "hint, not as fact" in prompt


# --- the review gate and refused commands -----------------------------------


def _reviewed_after_denial(store, pipeline, agent, task, deny):
    """Run the review gate on a task whose run recorded one denial."""
    task = pipeline.prepare(task, install=False)
    run = store.start_run(task.id, agent.id)
    deny(ScopeEnforcer.for_task(store, task, run_id=run.id))
    store.set_task_state(task.id, TaskState.REVIEWING, force=True)
    review = pipeline.review(store.get_task_by_id(task.id), run=run)
    return review, store.get_task_by_id(task.id), run


def test_a_read_only_task_is_not_escalated_for_a_refused_command(
    store, git_repo, agent, pegasus_home
):
    """T-002's shape: an analysis task whose agent tried `awk '...'`. A read-only
    task can write nothing, so the refusal carries no signal about its scope."""
    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    pipeline = TaskPipeline(store, project)
    task = make_task(store, project, scope=READ_ONLY)

    review, task, run = _reviewed_after_denial(
        store, pipeline, agent, task,
        lambda e: e.enforce_command("grep -rc x . | awk -F: '{s+=$2} END {print s}'"),
    )

    assert review.approved and not review.required_human
    assert task.state is TaskState.REVIEWING
    assert "not escalated: read-only task" in review.notes
    # The denial itself is still on record; only the escalation is waived.
    assert len(store.scope_denials(project.id, task_id=task.id, run_id=run.id)) == 1

    pipeline.integrate(task, run)
    assert store.get_task_by_id(task.id).state is TaskState.COMPLETED


def test_a_read_only_task_is_still_escalated_for_a_denied_path(
    store, git_repo, agent, pegasus_home
):
    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    pipeline = TaskPipeline(store, project)
    task = make_task(store, project, scope=READ_ONLY)

    review, task, _ = _reviewed_after_denial(
        store, pipeline, agent, task, lambda e: e.enforce("src/written.py")
    )

    assert review.required_human
    assert task.state is TaskState.NEEDS_HUMAN


def test_a_code_task_is_still_escalated_for_a_refused_command(
    store, git_repo, agent, pegasus_home
):
    """The waiver is for read-only tasks only; the rule is unchanged elsewhere."""
    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    pipeline = TaskPipeline(store, project)
    task = make_task(store, project)

    review, task, _ = _reviewed_after_denial(
        store, pipeline, agent, task, lambda e: e.enforce_command('python -c "print(1)"')
    )

    assert review.required_human
    assert task.state is TaskState.NEEDS_HUMAN
