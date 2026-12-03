"""The second gate: merge, then verify again (README §11.4, §11.5).

The claim under test is the one §11.4 makes: passing in an isolated worktree proves
a change worked against a base that may no longer exist. So these tests build the
case the first gate cannot see - two changes that are each green alone and broken
together - and check that the second gate catches it, says *which* kind of failure
it was, and leaves the repository in a state the next task can still be judged in.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from pegasus import gitutil
from pegasus.adapters import Capabilities, ClaudeCodeAdapter
from pegasus.enums import RiskTier, ScopeMode, TaskState, VerificationKind
from pegasus.integrate import (
    DEFAULT_INTEGRATION_BRANCH,
    IntegrationError,
    IntegrationGate,
    assess_risk,
)
from pegasus.pipeline import TaskPipeline
from pegasus.verify import VerificationRunner

FAKE = str(Path(__file__).with_name("fake_agent.py"))


class FakeAgent(ClaudeCodeAdapter):
    key = "fake_agent"
    display_name = "Fake Agent"

    def __init__(self, script: str = "real_edit") -> None:
        super().__init__(
            Capabilities(
                executable=sys.executable,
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
def baselined(store, checked_project):
    VerificationRunner(store, checked_project).capture_baseline()
    return checked_project


def make_task(store, project, title="reports", scope="src/reports/**", risk=RiskTier.LOW):
    return store.create_task(
        project.id, title, risk_tier=risk, scope=[(scope, ScopeMode.WRITE)]
    )


def committed_task(store, project, pegasus_home, agent, script="real_edit", **kw):
    """A task with real committed work on its own branch, verified in isolation."""
    pipeline = TaskPipeline(store, project, integrate=False)
    task = make_task(store, project, **kw)
    result = pipeline.advance(task, FakeAgent(script), agent, install=False)
    return store.get_task_by_id(task.id), result


# ---------------------------------------------------------------------------
# Risk assessment: the routing rule (§11.5)
# ---------------------------------------------------------------------------


def test_a_small_ordinary_change_stays_low_risk(store, project):
    task = make_task(store, project)
    assessment = assess_risk(task, ["src/reports/api.py"], churn=12)
    assert assessment.tier is RiskTier.LOW
    assert not assessment.requires_human


@pytest.mark.parametrize(
    "path",
    [
        "db/migrations/0007_add_column.py",
        "src/auth_service.py",
        ".github/workflows/ci.yml",
        "package.json",
        "terraform/main.tf",
        "Dockerfile",
    ],
)
def test_a_sensitive_path_forces_a_human_gate(store, project, path):
    """One line in an auth rule or a migration is exactly the change that must not
    merge unattended, whatever its size."""
    task = make_task(store, project)
    assessment = assess_risk(task, [path], churn=3)
    assert assessment.tier is RiskTier.HIGH
    assert assessment.requires_human and assessment.escalated
    assert any(path in reason for reason in assessment.reasons)


def test_a_very_large_diff_is_its_own_risk(store, project):
    """A diff nobody reads is not reviewed."""
    task = make_task(store, project)
    assessment = assess_risk(task, [f"src/f{i}.py" for i in range(40)], churn=50)
    assert assessment.tier is RiskTier.MEDIUM
    assert assessment.requires_human


@pytest.mark.parametrize(
    "paths,churn",
    [
        (["src/reports/api.py"], 12),
        (["db/migrations/0007_add_column.py"], 3),
        ([f"src/f{i}.py" for i in range(40)], 50),
        (["README.md"], 900),
    ],
)
def test_a_change_with_no_task_yet_is_assessed_by_the_same_rule(store, project, paths, churn):
    """The chat shows a tier before any task exists; it must be the tier the
    gate reaches once one does, or the preview is a promise the gate breaks."""
    from pegasus.integrate import assess_paths

    task = make_task(store, project)
    assert assess_paths(RiskTier.LOW, paths, churn).as_dict() == assess_risk(task, paths, churn).as_dict()


def test_assessment_never_lowers_a_declared_tier(store, project):
    """A person who marked a task HIGH knew something the diff does not show."""
    task = make_task(store, project, risk=RiskTier.HIGH)
    assessment = assess_risk(task, ["README.md"], churn=1)
    assert assessment.tier is RiskTier.HIGH
    assert not assessment.escalated


def test_an_escalated_task_waits_for_a_human_instead_of_completing(
    store, baselined, agent, pegasus_home
):
    pipeline = TaskPipeline(store, baselined)
    task = store.create_task(
        baselined.id, "reports", scope=[("src/**", ScopeMode.WRITE)]
    )
    # `real_edit` writes src/reports/api.py; declare the task HIGH so the routing
    # rule, not the path list, is what is under test here.
    store.conn.execute("UPDATE task SET risk_tier = 'HIGH' WHERE id = ?", (task.id,))
    result = pipeline.advance(
        store.get_task_by_id(task.id), FakeAgent("real_edit"), agent, install=False
    )

    assert result.task.state is TaskState.REVIEWING
    assert not result.review.approved
    assert result.integration is None
    assert store.latest_verification(task.id, VerificationKind.INTEGRATION) is None


# ---------------------------------------------------------------------------
# The gate itself
# ---------------------------------------------------------------------------


def test_a_green_task_is_merged_and_completed(store, baselined, agent, pegasus_home):
    pipeline = TaskPipeline(store, baselined)
    task = make_task(store, baselined)
    result = pipeline.advance(task, FakeAgent("real_edit"), agent, install=False)

    assert result.completed
    assert result.integration is not None and result.integration.passed
    assert result.integration.verification.record.kind is VerificationKind.INTEGRATION
    # The merge is real: the integration branch now contains the task's file.
    assert (IntegrationGate(store, baselined).workspace_path() / "src" / "reports" / "api.py").exists()


def test_the_gate_records_its_own_verification_kind(store, baselined, agent, pegasus_home):
    """Two gates, two records. Collapsing them would make the second unrunnable on
    its own."""
    pipeline = TaskPipeline(store, baselined)
    task = make_task(store, baselined)
    pipeline.advance(task, FakeAgent("real_edit"), agent, install=False)

    kinds = [v.kind for v in store.list_verifications(task.id)]
    assert VerificationKind.TASK in kinds
    assert VerificationKind.INTEGRATION in kinds
    assert store.get_task_by_id(task.id).state is TaskState.COMPLETED


def halves(store, project, agent):
    """Two tasks that are each green alone and red together.

    This is the shape the first gate structurally cannot see: T-002 branches from
    the original base, so its own worktree never contains T-001's half.
    """
    pipeline = TaskPipeline(store, project)
    first = make_task(store, project, title="half a", scope="src/half_a.py")
    first_result = pipeline.advance(first, FakeAgent("half_a"), agent, install=False)
    second = make_task(store, project, title="half b", scope="src/half_b.py")
    second_result = pipeline.advance(second, FakeAgent("half_b"), agent, install=False)
    return (first, first_result), (second, second_result)


def test_a_change_green_alone_and_broken_merged_fails_the_second_gate(
    store, baselined, agent, pegasus_home
):
    """§11.4 in one test: isolation proves a change worked against a base that may
    no longer exist."""
    (first, first_result), (second, second_result) = halves(store, baselined, agent)

    assert first_result.completed
    # T-002's own checks passed - the change is not wrong.
    assert second_result.verification.passed
    assert store.latest_verification(second.id, VerificationKind.TASK).passed is True
    # It is the merged suite that goes red, and it says so under its own kind.
    integration = store.latest_verification(second.id, VerificationKind.INTEGRATION)
    assert integration is not None and integration.passed is False
    assert store.get_task_by_id(second.id).state is TaskState.INTEGRATION_FAILURE


def test_an_integration_failure_is_not_a_test_failure(store, baselined, agent, pegasus_home):
    """Distinct outcomes: one says the change is wrong, the other says it does not
    survive contact with the others."""
    _, (second, _) = halves(store, baselined, agent)
    state = store.get_task_by_id(second.id).state
    assert state is TaskState.INTEGRATION_FAILURE
    assert state is not TaskState.TEST_FAILURE


def test_a_failed_integration_is_rolled_back(store, baselined, agent, pegasus_home):
    """Leaving a broken merge on the integration branch would fail every later
    task's gate for a reason that has nothing to do with it."""
    (first, _), (second, second_result) = halves(store, baselined, agent)
    workspace = IntegrationGate(store, baselined).workspace_path()

    assert second_result.integration is not None and second_result.integration.rolled_back
    # T-001's half survived; T-002's was taken back.
    assert (workspace / "src" / "half_a.py").exists()
    assert not (workspace / "src" / "half_b.py").exists()
    # And T-002's own branch still holds the work: re-runnable, not lost.
    task = store.get_task_by_id(second.id)
    assert gitutil.branch_exists(Path(baselined.repo_path), task.branch)
    assert not gitutil.status(workspace).is_dirty


def test_a_later_task_is_not_judged_against_an_earlier_ones_breakage(
    store, baselined, agent, pegasus_home
):
    """The reason the rollback matters: the next task's gate must still be clean."""
    halves(store, baselined, agent)
    third = make_task(store, baselined, title="unrelated", scope="src/reports/**")
    result = TaskPipeline(store, baselined).advance(
        third, FakeAgent("real_edit"), agent, install=False
    )
    assert result.completed


def test_a_merge_conflict_is_CONFLICT_not_a_failed_suite(
    store, checked_repo, checked_project, agent, pegasus_home
):
    """git could not produce a merged tree at all. That is fixed by rebasing, not
    by re-running, so it is a different state."""
    VerificationRunner(store, checked_project).capture_baseline()
    pipeline = TaskPipeline(store, checked_project)
    gate = IntegrationGate(store, checked_project)

    first = make_task(store, checked_project, title="one", scope="src/reports/**")
    assert pipeline.advance(first, FakeAgent("real_edit"), agent, install=False).completed

    # A second task writing a *different* body to the same file, from the same base.
    second = make_task(store, checked_project, title="two", scope="src/reports/**")
    lonely = TaskPipeline(store, checked_project, integrate=False)
    lonely.prepare(second, install=False)
    workspace = Path(store.workspace_for_task(second.id).path)
    target = workspace / "src" / "reports" / "api.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def total(rows):\n    return len(rows)  # different\n", encoding="utf-8")
    gitutil.stage(workspace, ["src/reports/api.py"])
    gitutil.commit(workspace, "T-002: conflicting body", author="fake")
    for state in (TaskState.ASSIGNED, TaskState.RUNNING, TaskState.VERIFYING, TaskState.REVIEWING):
        store.set_task_state(second.id, state)

    outcome = gate.integrate(store.get_task_by_id(second.id), install=False)

    assert not outcome.merged
    assert outcome.conflicts == ["src/reports/api.py"]
    assert store.get_task_by_id(second.id).state is TaskState.CONFLICT
    # No half-merged index left behind for the next task to trip over.
    assert not gitutil.status(gate.workspace_path()).conflicted


def test_the_integration_workspace_is_not_handed_to_a_task(
    store, baselined, agent, pegasus_home
):
    """Opposite lifetimes. A task-owned workspace is reset to a base commit; the
    integration checkout's accumulated merges are the thing being tested."""
    gate = IntegrationGate(store, baselined)
    integration = gate.ensure_workspace(install=False)

    task = make_task(store, baselined)
    TaskPipeline(store, baselined).prepare(task, install=False)
    assert Path(store.workspace_for_task(task.id).path) != integration


def test_integrating_a_task_with_no_branch_is_refused(store, baselined):
    task = make_task(store, baselined)
    with pytest.raises(IntegrationError, match="no branch"):
        IntegrationGate(store, baselined).integrate(task)


def test_the_gate_can_be_opted_out_of_explicitly(store, baselined, agent, pegasus_home):
    """`integrate=False` is a named claim - "verified in isolation" - not a default."""
    pipeline = TaskPipeline(store, baselined, integrate=False)
    task = make_task(store, baselined)
    result = pipeline.advance(task, FakeAgent("real_edit"), agent, install=False)

    assert result.task.state is TaskState.COMPLETED
    assert result.integration is None
    assert store.latest_verification(task.id, VerificationKind.INTEGRATION) is None


def test_integration_state_lists_what_has_been_merged(store, baselined, agent, pegasus_home):
    pipeline = TaskPipeline(store, baselined)
    task = make_task(store, baselined)
    pipeline.advance(task, FakeAgent("real_edit"), agent, install=False)

    state = IntegrationGate(store, baselined).state()
    assert state["branch"] == DEFAULT_INTEGRATION_BRANCH
    assert state["exists"]
    assert store.get_task_by_id(task.id).ref in state["integrated"]
