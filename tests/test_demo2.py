"""Demo 2: decomposition and scheduling (README §28.2).

Demo 1 proved the foundation - that work survives the agent. This proves the layer
that stands on it: a planner discovers the tasks, the graph records what may not
run beside what, the scheduler computes a safe frontier, two different vendors take
independent tasks in their own worktrees, and the dependent task unlocks only when
both are genuinely complete.

Run in that order, not this one first. If Demo 1 fails, nothing here helps.

Offline throughout: the planner and both agents are the production adapters pointed
at deterministic fakes, so what is under test is the orchestration rather than a
model's judgement.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pegasus import gitutil, planner
from pegasus.adapters import AntigravityAdapter, Capabilities, ClaudeCodeAdapter
from pegasus.api import overview
from pegasus.enums import EdgeKind, ScopeMode, TaskState, VerificationKind
from pegasus.pipeline import TaskPipeline
from pegasus.scheduler import Scheduler
from pegasus.verify import VerificationRunner

CLAUDE_FAKE = str(Path(__file__).with_name("fake_agent.py"))
ANTIGRAVITY_FAKE = str(Path(__file__).with_name("fake_antigravity.py"))


class DemoClaude(ClaudeCodeAdapter):
    def __init__(self, script: str) -> None:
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
        return [sys.executable, CLAUDE_FAKE, "--script", self.script, ctx.prompt]


class DemoAntigravity(AntigravityAdapter):
    def __init__(self, script: str) -> None:
        super().__init__(
            Capabilities(
                executable=sys.executable,
                non_interactive=True,
                stream_json=True,
                # Real Antigravity has no per-task permission callback; the
                # override below is the same deliberate operator decision a real
                # launch would require.
                permission_hook=False,
                reports_usage=True,
            )
        )
        self.script = script

    def build_command(self, ctx):
        return [sys.executable, ANTIGRAVITY_FAKE, "--script", self.script, "--print", ctx.prompt]


def adapter_for(agent_name: str, script: str):
    """The production adapter for whichever vendor the scheduler chose."""
    return DemoClaude(script) if agent_name == "claude" else DemoAntigravity(script)


def test_demo_2_a_plan_becomes_a_scheduled_graph_that_completes(
    store, checked_project, agent, other_agent, pegasus_home
):
    """Planner -> graph -> frontier -> parallel work -> dependent unlocks -> done."""
    assert VerificationRunner(store, checked_project).capture_baseline() is not None
    store.conn.execute("UPDATE provider SET max_concurrent = 2")

    # --- the planner runs as a task, with a worktree and a run of its own ---
    planning = planner.create_planning_task(
        store, checked_project, "Fix the Reports page totals"
    )
    lonely = TaskPipeline(store, checked_project, integrate=False)
    planning = lonely.prepare(planning, install=False)
    outcome = lonely.execute(
        planning, DemoClaude("plan"), agent,
        prompt=planner.planning_prompt("Fix the Reports page totals"),
    )
    assert outcome.ok
    assert store.list_runs(planning.id)[0].attempt == 1

    workspace = store.workspace_for_task(planning.id)
    ingested = planner.ingest(
        store, checked_project, planner.read_plan(workspace.path), parent=planning
    )

    # --- what it proposed is a graph, not a list ---------------------------
    assert len(ingested.tasks) == 3
    backend, frontend, integration = ingested.tasks
    assert ingested.conflicts == []  # the plan split the work along clean lines
    assert [t.state for t in ingested.tasks] == [TaskState.DISCOVERED] * 3
    # Each proposal is traceable to the planning task that discovered it.
    assert store.edges_from(backend.id, EdgeKind.SPAWNED_BY)[0].to_task_id == planning.id

    # A proposal is a suggestion; scheduling it is a separate decision.
    assert Scheduler(store, checked_project).frontier().refs == []
    planner.promote_all(store, ingested.tasks)
    assert store.get_task_by_id(integration.id).state is TaskState.BLOCKED

    # --- the scheduler computes the safe frontier --------------------------
    scheduler = Scheduler(store, checked_project)
    plan = scheduler.frontier()
    assert set(plan.refs) == {backend.ref, frontend.ref}
    assert integration.ref in [t.ref for t, _why in plan.skipped]
    waiting = next(why for t, why in plan.skipped if t.ref == integration.ref)
    assert backend.ref in waiting and frontend.ref in waiting
    # Two accounts, so both independent tasks get one each.
    assert {slot.agent.name for slot in plan.slots} == {"claude", "antigravity"}

    # --- the frontier runs: two vendors, two worktrees ---------------------
    # Each slot is driven by the vendor the *scheduler* assigned, not by one the
    # test picked. Both fakes speak both scripts, so the demo tests the
    # orchestration rather than an assumption about who got which task.
    pipeline = TaskPipeline(store, checked_project, require_scope_enforcement=False)
    agents = {"claude": agent, "antigravity": other_agent}
    scripts = {backend.id: "partial_backend", frontend.id: "frontend"}
    assigned: dict[int, str] = {}
    for slot in plan.slots:
        assigned[slot.task.id] = slot.agent.name
        pipeline.advance(
            store.get_task_by_id(slot.task.id),
            adapter_for(slot.agent.name, scripts[slot.task.id]),
            agents[slot.agent.name],
            install=False,
        )

    assert (
        store.workspace_for_task(backend.id).path
        != store.workspace_for_task(frontend.id).path
    )
    # Whichever vendor took the backend task ran out of quota mid-way, exactly as
    # in Demo 1. The dependent task must not unlock on a task that merely *ran*.
    assert store.get_task_by_id(backend.id).state is not TaskState.COMPLETED
    assert store.get_task_by_id(frontend.id).state is TaskState.COMPLETED
    assert Scheduler(store, checked_project).frontier().refs == []

    # --- the interrupted task is finished by the other vendor --------------
    taking_over = other_agent if assigned[backend.id] == "claude" else agent
    finished = pipeline.advance(
        store.get_task_by_id(backend.id),
        adapter_for(taking_over.name, "backend_finish"),
        taking_over,
        install=False,
    )
    assert finished.completed
    runs = store.list_runs(backend.id)
    assert [r.attempt for r in runs] == [1, 2]
    assert runs[0].agent_id != runs[1].agent_id

    # --- only now does the dependent task become schedulable ---------------
    from pegasus.reconcile import reconcile

    reconcile(store, checked_project)
    assert store.get_task_by_id(integration.id).state is TaskState.READY
    final_plan = Scheduler(store, checked_project).frontier()
    assert final_plan.refs == [integration.ref]

    last = final_plan.slots[0]
    assert pipeline.advance(
        store.get_task_by_id(integration.id),
        adapter_for(last.agent.name, "integration"),
        agents[last.agent.name],
        install=False,
    ).completed

    # --- every task is verified twice and scoped to what it declared -------
    expected = {
        backend.id: "src/backend.py",
        frontend.id: "src/frontend.py",
        integration.id: "src/integration.py",
    }
    for task in (backend, frontend, integration):
        final = store.get_task_by_id(task.id)
        assert final.state is TaskState.COMPLETED
        for kind in (VerificationKind.TASK, VerificationKind.INTEGRATION):
            record = store.latest_verification(task.id, kind)
            assert record is not None and record.passed is True, (final.ref, kind)
        assert store.scope_denials(checked_project.id, task.id) == []
        state = gitutil.capture_state(
            store.workspace_for_task(task.id).path, final.base_commit
        )
        assert {f["path"] for f in state["diff"]["files"]} == {expected[task.id]}

    # --- and the dashboard shows the result --------------------------------
    view = overview(store, checked_project)
    assert view["tasks"]["completed"] == 3
    assert set(view["integration"]["integrated"]) == {
        store.get_task_by_id(t.id).ref for t in (backend, frontend, integration)
    }
    assert view["budget"]["scheduling_halted"] is False
