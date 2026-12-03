"""The shared run loop.

Driven against a fake agent (tests/fake_agent.py) so the loop is testable offline
and deterministically. What is being tested is what the loop guarantees regardless
of which agent is behind it: capture happens, budgets are enforced, scope is
required, and every ending routes to the right task state.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pegasus.adapters import AgentRunner, Capabilities, CapabilityMissing, ClaudeCodeAdapter
from pegasus.adapters.base import AdapterError
from pegasus.enums import ExitClass, ScopeMode, TaskState, WorkspaceState
from pegasus.events import read_log
from pegasus.worktree import WorktreeManager

FAKE = str(Path(__file__).with_name("fake_agent.py"))


class FakeAgentAdapter(ClaudeCodeAdapter):
    """Claude Code's parsing and classification, pointed at the fake binary.

    Reusing the real adapter's stream and exit logic is the point: the loop is
    exercised through the same code path a real run takes.
    """

    key = "fake_agent"
    display_name = "Fake Agent"

    def __init__(self, script: str = "success", **caps: object) -> None:
        capabilities = Capabilities(
            executable=sys.executable,
            version="0.0.1-fake",
            flags={
                "print": "--print",
                "output_format": "--output-format",
                "verbose": "--verbose",
                "settings": "--settings",
            },
            non_interactive=True,
            stream_json=True,
            permission_hook=True,
            **caps,  # type: ignore[arg-type]
        )
        super().__init__(capabilities)
        self.script = script

    def build_command(self, ctx):
        return [sys.executable, FAKE, "--script", self.script, ctx.prompt]


@pytest.fixture
def ready_task(store, project, pegasus_home):
    """A task with scope and a provisioned worktree - the preconditions a run has."""
    task = store.create_task(
        project.id, "reports", scope=[("src/**", ScopeMode.WRITE)], max_tokens=100_000
    )
    WorktreeManager(store, project).acquire(task, install=False)
    return store.get_task_by_id(task.id)


@pytest.fixture
def runner_for(store, project, agent):
    def build(script: str = "success", **kwargs):
        return AgentRunner(store, project, FakeAgentAdapter(script), agent, **kwargs)

    return build


# --- preflight: refuse what cannot be safe ---------------------------------


def test_a_task_without_scope_is_refused(store, project, agent, pegasus_home):
    """Every write would be denied, so launching would burn a run to no purpose."""
    task = store.create_task(project.id, "unscoped")
    WorktreeManager(store, project).acquire(task, install=False)
    runner = AgentRunner(store, project, FakeAgentAdapter(), agent)

    with pytest.raises(AdapterError, match="no file scope"):
        runner.preflight(store.get_task_by_id(task.id))


def test_a_tripped_global_breaker_refuses_a_direct_agent_launch(
    store, project, agent, ready_task, runner_for
):
    """The runner is a launch boundary, not merely a convenience wrapper."""
    store.set_setting("max_consecutive_failures", 1)
    failed = store.create_task(project.id, "broken")
    run = store.start_run(failed.id, agent.id)
    store.finish_run(run.id, ExitClass.AUTH_ERROR)

    with pytest.raises(AdapterError, match="scheduling halted"):
        runner_for().preflight(ready_task)
    assert store.list_runs(ready_task.id) == []


def test_a_task_without_a_workspace_is_refused(store, project, agent):
    task = store.create_task(project.id, "homeless", scope=[("src/**", ScopeMode.WRITE)])
    runner = AgentRunner(store, project, FakeAgentAdapter(), agent)
    with pytest.raises(AdapterError, match="no workspace"):
        runner.preflight(task)


def test_an_agent_that_cannot_enforce_scope_is_refused(store, project, agent, ready_task):
    """Running an agent that cannot be scope-limited would make every safe-parallel
    guarantee false, so it is a refusal rather than a warning."""
    adapter = FakeAgentAdapter()
    adapter.capabilities.permission_hook = False
    runner = AgentRunner(store, project, adapter, agent)

    with pytest.raises(CapabilityMissing, match="scope"):
        runner.preflight(ready_task)


def test_the_refusal_can_be_overridden_deliberately(store, project, agent, ready_task):
    adapter = FakeAgentAdapter()
    adapter.capabilities.permission_hook = False
    runner = AgentRunner(store, project, adapter, agent, require_scope_enforcement=False)
    assert runner.preflight(ready_task) is not None


def test_an_agent_with_no_headless_mode_is_refused(store, project, agent, ready_task):
    adapter = FakeAgentAdapter()
    adapter.capabilities.non_interactive = False
    runner = AgentRunner(store, project, adapter, agent)
    with pytest.raises(CapabilityMissing, match="non-interactive"):
        runner.preflight(ready_task)


# --- a successful run ------------------------------------------------------


def test_a_successful_run_records_what_the_agent_did(store, ready_task, runner_for):
    outcome = runner_for("success").run(ready_task, "fix the totals")

    assert outcome.exit_class is ExitClass.SUCCESS
    summary = read_log(store, outcome.run.id)
    assert "src/reports/api.py" in summary.files_edited
    # The prompt is part of the record, so a rerun can be compared against it.
    assert summary.events > 0


def test_a_successful_run_moves_the_task_to_verifying(store, ready_task, runner_for):
    """Success means the agent finished, not that the work is correct - tests
    decide that, at the next gate."""
    runner_for("success").run(ready_task, "go")
    assert store.get_task_by_id(ready_task.id).state is TaskState.VERIFYING


def test_the_agents_final_answer_is_kept_as_the_runs_output(store, ready_task, runner_for):
    """For a report or review task the answer *is* the deliverable. It used to be
    parsed and then dropped, so the only copy lived in the vendor's transcript."""
    outcome = runner_for("report").run(ready_task, "list the bugs")

    output = store.latest_output(ready_task.id)
    assert output is not None
    assert output["attempt"] == outcome.run.attempt
    assert "| 1 | `a.py` | 93% |" in output["markdown"]
    markers = [e for e in store.list_events(outcome.run.id) if e.kind == "RESULT"]
    assert len(markers) == 1
    # The log carries a marker, not the text: it is pushed to every live view.
    assert "markdown" not in markers[0].payload


def test_a_run_with_no_final_answer_records_no_output(store, ready_task, runner_for):
    runner_for("success").run(ready_task, "go")
    assert store.latest_output(ready_task.id) is None


def test_the_final_answer_never_reaches_a_checkpoint(store, ready_task, runner_for):
    """A deliverable is not resumable state; the fold must not carry it forward."""
    outcome = runner_for("report").run(ready_task, "list the bugs")
    summary = read_log(store, outcome.run.id)
    assert not any("a.py" in str(d) for d in summary.decisions + summary.blockers)


def test_a_long_output_is_truncated_and_says_so(store, ready_task, agent):
    run = store.start_run(ready_task.id, agent.id)
    long = "x" * (store.OUTPUT_LIMIT + 10)

    assert store.record_run_output(run.id, long) is True
    kept = store.latest_output(ready_task.id)["markdown"]
    assert kept.startswith("x" * 100)
    assert "Output truncated" in kept


def test_usage_reported_by_the_agent_is_accumulated(store, ready_task, runner_for):
    outcome = runner_for("success").run(ready_task, "go")
    run = store.get_run(outcome.run.id)
    assert run.total_tokens == 160  # from the fake's result line
    assert run.cost == pytest.approx(0.0031)


def test_the_run_row_exists_before_the_process_does(store, ready_task, runner_for):
    """A crash between the two must leave a reconcilable record, not an orphan."""
    outcome = runner_for("success").run(ready_task, "go")
    run = store.get_run(outcome.run.id)
    assert run.pid is not None and run.started_at


def test_the_workspace_is_handed_back_but_still_the_tasks(store, ready_task, runner_for):
    """Between runs a task keeps its worktree - that is where its work is."""
    runner_for("success").run(ready_task, "go")
    workspace = store.workspace_for_task(ready_task.id)
    assert workspace is not None and workspace.state is WorkspaceState.READY


def test_malformed_output_does_not_break_the_run(store, ready_task, runner_for):
    outcome = runner_for("noise").run(ready_task, "go")
    assert outcome.exit_class is ExitClass.SUCCESS


def test_tool_errors_are_captured_as_blockers(store, ready_task, runner_for):
    """A denied edit is exactly what a resuming agent needs to know about."""
    outcome = runner_for("tool_error").run(ready_task, "go")
    summary = read_log(store, outcome.run.id)
    assert any("denied" in b["description"] for b in summary.blockers)


# --- endings route differently ---------------------------------------------


@pytest.mark.parametrize(
    "script,exit_class,task_state",
    [
        ("success", ExitClass.SUCCESS, TaskState.VERIFYING),
        ("quota", ExitClass.QUOTA_LIMIT, TaskState.QUOTA_EXHAUSTED),
        ("auth", ExitClass.AUTH_ERROR, TaskState.AUTH_ERROR),
        ("crash", ExitClass.CRASH, TaskState.INTERRUPTED),
        ("max_turns", ExitClass.TIMEOUT, TaskState.BUDGET_EXCEEDED),
        ("result_error", ExitClass.CRASH, TaskState.INTERRUPTED),
    ],
)
def test_every_ending_routes_the_task(store, ready_task, runner_for, script, exit_class, task_state):
    outcome = runner_for(script).run(ready_task, "go")
    assert outcome.exit_class is exit_class
    assert store.get_task_by_id(ready_task.id).state is task_state


def test_a_failed_run_still_leaves_its_log(store, ready_task, runner_for):
    """The motivating case: whatever happened, the next agent can read what was
    done before the ending."""
    outcome = runner_for("result_error").run(ready_task, "go")
    assert "src/reports/api.py" in read_log(store, outcome.run.id).files_edited


def test_a_missing_executable_is_a_crash_not_an_exception(store, ready_task, project, agent):
    adapter = FakeAgentAdapter()
    adapter.build_command = lambda ctx: ["definitely-not-a-real-binary-xyz"]
    outcome = AgentRunner(store, project, adapter, agent).run(ready_task, "go")

    assert outcome.exit_class is ExitClass.CRASH
    assert store.get_task_by_id(ready_task.id).state is TaskState.INTERRUPTED


# --- budgets are enforced by the loop --------------------------------------


def test_a_token_budget_stops_a_run_mid_flight(store, project, agent, pegasus_home):
    """The read-edit-fail loop this exists to stop: the agent keeps spending, so
    the loop stops it rather than waiting for it to finish."""
    task = store.create_task(
        project.id, "expensive", scope=[("src/**", ScopeMode.WRITE)], max_tokens=1500
    )
    WorktreeManager(store, project).acquire(task, install=False)
    runner = AgentRunner(store, project, FakeAgentAdapter("expensive"), agent)

    outcome = runner.run(store.get_task_by_id(task.id), "go")

    assert outcome.exit_class is ExitClass.TIMEOUT
    assert outcome.budget_verdict is not None and not outcome.budget_verdict.ok
    # Resumable, not failed: the work is not wrong, it ran out of room.
    assert store.get_task_by_id(task.id).state is TaskState.BUDGET_EXCEEDED
    # Stopped on the third report, not after the agent finished spending.
    assert store.get_run(outcome.run.id).total_tokens == 1800


def test_a_hung_agent_is_stopped_by_the_wall_clock(store, project, agent, pegasus_home):
    """A hung agent emits nothing, which is exactly when a cap has to fire on a
    timer rather than on an event."""
    task = store.create_task(
        project.id, "hang", scope=[("src/**", ScopeMode.WRITE)], max_wall_seconds=2
    )
    WorktreeManager(store, project).acquire(task, install=False)
    runner = AgentRunner(store, project, FakeAgentAdapter("hang"), agent)

    outcome = runner.run(store.get_task_by_id(task.id), "go")

    assert outcome.exit_class is ExitClass.TIMEOUT
    assert store.get_task_by_id(task.id).state is TaskState.BUDGET_EXCEEDED


def test_a_stopped_run_leaves_the_workspace_usable(store, project, agent, pegasus_home):
    task = store.create_task(
        project.id, "hang", scope=[("src/**", ScopeMode.WRITE)], max_wall_seconds=2
    )
    WorktreeManager(store, project).acquire(task, install=False)
    AgentRunner(store, project, FakeAgentAdapter("hang"), agent).run(
        store.get_task_by_id(task.id), "go"
    )

    workspace = store.workspace_for_task(task.id)
    assert workspace is not None and workspace.state is WorkspaceState.READY
    assert Path(workspace.path).exists()


# --- one task, many runs ---------------------------------------------------


def test_a_second_agent_can_take_over_the_same_task(store, project, agent, other_agent, ready_task):
    """Handoff falls out of the data model: attempt N+1 with a different agent."""
    first = AgentRunner(store, project, FakeAgentAdapter("quota"), agent).run(ready_task, "go")
    assert first.exit_class is ExitClass.QUOTA_LIMIT

    store.set_task_state(ready_task.id, TaskState.READY)
    second = AgentRunner(store, project, FakeAgentAdapter("success"), other_agent).run(
        store.get_task_by_id(ready_task.id), "continue"
    )

    assert second.run.attempt == 2
    assert second.run.agent_id == other_agent.id
    assert second.exit_class is ExitClass.SUCCESS
    # Both attempts kept their own logs.
    assert read_log(store, first.run.id).events > 0
    assert read_log(store, second.run.id).events > 0


# --- credentials: the agent's own, never the project's ---------------------


def test_the_agents_credential_survives_the_secret_strip(
    store, project, agent, ready_task, monkeypatch
):
    """Worktrees strip everything secret-looking, which is right for the project's
    credentials and fatal for the agent's - it could not authenticate at all."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-agent-key")
    monkeypatch.setenv("DATABASE_PASSWORD", "project-secret")

    captured = {}

    class Recording(FakeAgentAdapter):
        credential_env = ("ANTHROPIC_API_KEY",)

        def environment(self, ctx, base_env):
            captured.update(base_env)
            return base_env

    AgentRunner(store, project, Recording("success"), agent).run(ready_task, "go")

    assert captured.get("ANTHROPIC_API_KEY") == "sk-agent-key"
    assert "DATABASE_PASSWORD" not in captured


def test_a_nested_run_does_not_inherit_the_parent_session(store, project, agent, ready_task, monkeypatch):
    """Inherited session variables would point the child at another session's
    socket and identity."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    monkeypatch.setenv("CLAUDECODE", "1")

    captured = {}

    class Recording(FakeAgentAdapter):
        def environment(self, ctx, base_env):
            env = super().environment(ctx, base_env)
            captured.update(env)
            return env

    AgentRunner(store, project, Recording("success"), agent).run(ready_task, "go")

    assert "CLAUDE_CODE_SESSION_ID" not in captured
    assert "CLAUDECODE" not in captured
