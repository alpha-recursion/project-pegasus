"""Demo 1: continuity with a hand-written three-task graph (README §28.1).

This is intentionally an integration-style test rather than a new scheduler. It
uses real Git worktrees and the production lifecycle, with offline fake CLIs only
at the vendor boundary. The graph is hand-written because planning belongs to
step 19; its purpose is to prove that one stopped agent does not lose its task
while an independent task completes and a dependent task waits correctly.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pegasus.adapters import AntigravityAdapter, Capabilities, ClaudeCodeAdapter
from pegasus.enums import EdgeKind, ScopeMode, TaskState
from pegasus import gitutil
from pegasus.handoff import build as build_handoff, render as render_handoff
from pegasus.pipeline import PipelineError, TaskPipeline
from pegasus.verify import VerificationRunner

CLAUDE_FAKE = str(Path(__file__).with_name("fake_agent.py"))
ANTIGRAVITY_FAKE = str(Path(__file__).with_name("fake_antigravity.py"))


class DemoClaude(ClaudeCodeAdapter):
    """Production Claude parser/classifier pointed at the deterministic fake."""

    def __init__(self, script: str) -> None:
        super().__init__(
            Capabilities(
                executable=sys.executable,
                flags={"print": "--print"},
                non_interactive=True,
                stream_json=True,
                permission_hook=True,
                reports_usage=True,
            )
        )
        self.script = script

    def build_command(self, ctx):
        return [sys.executable, CLAUDE_FAKE, "--script", self.script, ctx.prompt]


class DemoAntigravity(AntigravityAdapter):
    """Production Antigravity parser/classifier pointed at its unlike fake."""

    def __init__(self, script: str) -> None:
        super().__init__(
            Capabilities(
                executable=sys.executable,
                flags={"print": "--print"},
                non_interactive=True,
                stream_json=True,
                # Real Antigravity has no per-task callback. The explicit unsafe
                # override below is part of the demonstrated operator decision.
                permission_hook=False,
                reports_usage=True,
            )
        )
        self.script = script

    def build_command(self, ctx):
        return [sys.executable, ANTIGRAVITY_FAKE, "--script", self.script, "--print", ctx.prompt]


def make_task(store, project, title: str, path: str):
    return store.create_task(project.id, title, scope=[(path, ScopeMode.WRITE)])


def test_demo_1_an_interrupted_task_survives_and_unblocks_its_dependent(
    store, checked_project, agent, other_agent, pegasus_home
):
    """The first architectural gate: continuity plus safe independent work."""
    verifier = VerificationRunner(store, checked_project)
    assert verifier.capture_baseline() is not None

    backend = make_task(store, checked_project, "backend change", "src/backend.py")
    frontend = make_task(store, checked_project, "frontend change", "src/frontend.py")
    integration = make_task(store, checked_project, "integration test", "src/integration.py")
    store.add_edge(integration.id, backend.id, EdgeKind.DEPENDS_ON, "Demo 1 backend")
    store.add_edge(integration.id, frontend.id, EdgeKind.DEPENDS_ON, "Demo 1 frontend")

    claude_pipeline = TaskPipeline(store, checked_project)
    # Provision both independent branches before either agent runs: they are safe
    # to schedule together because their declared write scopes do not overlap.
    backend = claude_pipeline.prepare(backend, install=False)
    frontend = claude_pipeline.prepare(frontend, install=False)
    assert store.workspace_for_task(backend.id).path != store.workspace_for_task(frontend.id).path

    with pytest.raises(PipelineError, match="depends on unfinished work"):
        claude_pipeline.prepare(integration, install=False)
    assert store.get_task_by_id(integration.id).state is TaskState.BLOCKED

    # Agent A leaves a partial backend edit, then loses quota. The lifecycle
    # commits what exists and folds its live event log into a checkpoint.
    stopped = claude_pipeline.advance(backend, DemoClaude("partial_backend"), agent, install=False)
    assert stopped.resumable
    assert stopped.capture.commit is not None
    assert stopped.checkpoint is not None
    assert "src/backend.py" in stopped.checkpoint.files_changed

    package = render_handoff(build_handoff(store, store.get_task_by_id(backend.id)))
    assert "backend change" in package
    assert "src/backend.py" in package
    assert "CONVERSATION" not in package

    # T02 completes independently on the other vendor-shaped stream. Its lack of
    # scope callback requires the same explicit override a real launch requires.
    unscoped_adapter_pipeline = TaskPipeline(
        store, checked_project, require_scope_enforcement=False
    )
    frontend_done = unscoped_adapter_pipeline.advance(
        frontend, DemoAntigravity("frontend"), other_agent, install=False
    )
    assert frontend_done.completed

    # Agent B takes over T01. This is run N+1 on the same Task, not a new task;
    # the replacement writes the same scoped file and the original branch remains
    # the source of its partial committed work.
    backend_done = unscoped_adapter_pipeline.advance(
        store.get_task_by_id(backend.id),
        DemoAntigravity("backend_finish"),
        other_agent,
        install=False,
    )
    runs = store.list_runs(backend.id)
    assert backend_done.completed
    assert [run.attempt for run in runs] == [1, 2]
    assert runs[0].agent_id != runs[1].agent_id

    # Once both predecessors are complete, T03 leaves BLOCKED, runs in its own
    # worktree and verifies against the baseline like every other task.
    integration_done = claude_pipeline.advance(
        store.get_task_by_id(integration.id), DemoClaude("integration"), agent, install=False
    )
    assert integration_done.completed

    expected_paths = {
        backend.id: "src/backend.py",
        frontend.id: "src/frontend.py",
        integration.id: "src/integration.py",
    }
    for task in (backend, frontend, integration):
        final = store.get_task_by_id(task.id)
        assert final.state is TaskState.COMPLETED
        verification = store.latest_verification(task.id)
        assert verification is not None and verification.passed is True
        assert store.scope_denials(checked_project.id, task.id) == []
        workspace = store.workspace_for_task(task.id)
        state = gitutil.capture_state(workspace.path, final.base_commit)
        changed = {entry["path"] for entry in state["diff"]["files"]}
        assert changed == {expected_paths[task.id]}
