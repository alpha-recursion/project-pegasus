"""Decomposition (README §8, §8.1).

Two claims are under test. The structural one: the planner is a task, with a
worktree, a budget, a run and a read-only view of the repository. And the
defensive one: every way a plan can be wrong is refused with a reason rather than
half-applied, because a bad decomposition wastes every agent downstream of it
(Risk 1).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pegasus import planner
from pegasus.adapters import Capabilities, ClaudeCodeAdapter
from pegasus.enums import EdgeKind, RiskTier, ScopeMode, TaskState
from pegasus.pipeline import TaskPipeline
from pegasus.planner import PlanError
from pegasus.scheduler import Scheduler

FAKE = str(Path(__file__).with_name("fake_agent.py"))


class FakePlanner(ClaudeCodeAdapter):
    key = "fake_agent"
    display_name = "Fake Agent"

    def __init__(self, script: str = "plan") -> None:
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


def write_plan(path: Path, tasks: list[dict]) -> Path:
    (path / planner.PLAN_FILENAME).write_text(json.dumps({"tasks": tasks}), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# The planner is a task (§8.1)
# ---------------------------------------------------------------------------


def test_the_planning_task_can_read_everything_and_write_only_its_plan(store, project):
    """The asymmetry is the safety property: a planner that could edit the code
    would be doing the work it is supposed to be decomposing."""
    task = planner.create_planning_task(store, project, "Audit the Reports page")
    scope = {(s.path_glob, s.mode) for s in store.list_scope(task.id)}

    assert (planner.PLAN_FILENAME, ScopeMode.WRITE) in scope
    assert (planner.PLANNER_READ_SCOPE, ScopeMode.READ) in scope
    assert not any(mode is ScopeMode.WRITE for glob, mode in scope if glob != planner.PLAN_FILENAME)


def test_a_planning_task_runs_through_the_ordinary_lifecycle(
    store, checked_project, agent, pegasus_home
):
    """Not privileged machinery: it gets a worktree, a run and an event log, so a
    planning run is inspectable and chargeable like any other."""
    task = planner.create_planning_task(store, checked_project, "Audit the Reports page")
    pipeline = TaskPipeline(store, checked_project, integrate=False)
    task = pipeline.prepare(task, install=False)

    outcome = pipeline.execute(
        task, FakePlanner("plan"), agent, prompt=planner.planning_prompt("Audit the Reports page")
    )
    assert outcome.ok
    assert store.list_runs(task.id)[0].attempt == 1

    workspace = store.workspace_for_task(task.id)
    parsed = planner.read_plan(workspace.path)
    assert parsed.titles == ["backend totals", "frontend totals", "integration check"]


def test_the_planning_prompt_states_what_a_good_plan_looks_like(store, project):
    prompt = planner.planning_prompt("Fix the Reports page", ["Do not change pagination"])
    assert planner.PLAN_FILENAME in prompt
    assert "Do not change pagination" in prompt
    # The properties the orchestrator has to enforce anyway are asked for directly.
    assert "write scope" in prompt.lower()
    assert "read-only" in prompt.lower()


# ---------------------------------------------------------------------------
# Reading a plan
# ---------------------------------------------------------------------------


def test_a_missing_plan_file_is_a_failed_planning_run(tmp_path):
    with pytest.raises(PlanError, match="wrote no"):
        planner.read_plan(tmp_path)


def test_a_malformed_plan_is_refused_rather_than_guessed_at(tmp_path):
    (tmp_path / planner.PLAN_FILENAME).write_text("{not json", encoding="utf-8")
    with pytest.raises(PlanError, match="not valid JSON"):
        planner.read_plan(tmp_path)


def test_a_proposal_with_no_write_scope_is_refused(tmp_path):
    """An unscoped task can write nothing, so accepting it would create work that
    is guaranteed to fail at its first edit."""
    write_plan(tmp_path, [{"title": "vague"}])
    with pytest.raises(PlanError, match="no write scope"):
        planner.read_plan(tmp_path)


def test_a_proposal_with_no_title_is_refused(tmp_path):
    write_plan(tmp_path, [{"scope": ["src/a.py"]}])
    with pytest.raises(PlanError, match="no title"):
        planner.read_plan(tmp_path)


def test_duplicate_titles_are_refused_because_dependencies_name_them(tmp_path):
    write_plan(tmp_path, [
        {"title": "same", "scope": ["src/a.py"]},
        {"title": "same", "scope": ["src/b.py"]},
    ])
    with pytest.raises(PlanError, match="share the title"):
        planner.read_plan(tmp_path)


def test_a_dependency_on_an_undefined_task_is_refused(tmp_path):
    write_plan(tmp_path, [
        {"title": "one", "scope": ["src/a.py"], "depends_on": ["nowhere"]},
    ])
    with pytest.raises(PlanError, match="does not define"):
        planner.read_plan(tmp_path)


def test_an_enormous_plan_is_refused(tmp_path):
    """A plan nobody can review is not a plan."""
    write_plan(tmp_path, [
        {"title": f"t{i}", "scope": [f"src/{i}.py"]}
        for i in range(planner.MAX_PROPOSALS + 1)
    ])
    with pytest.raises(PlanError, match="over the cap"):
        planner.read_plan(tmp_path)


def test_a_plan_carries_risk_and_read_scope_through(tmp_path):
    write_plan(tmp_path, [
        {"title": "migrate", "scope": ["db/migrations/**"], "read": ["src/**"], "risk": "HIGH"},
    ])
    proposal = planner.read_plan(tmp_path).proposals[0]
    assert proposal.risk is RiskTier.HIGH
    assert proposal.read == ["src/**"]


# ---------------------------------------------------------------------------
# Ingesting one
# ---------------------------------------------------------------------------


def test_proposals_enter_discovered_and_wait_for_promotion(store, project, agent, tmp_path):
    """Planning is a suggestion; scheduling it is a decision (§9.1)."""
    write_plan(tmp_path, [
        {"title": "backend", "scope": ["src/backend.py"]},
        {"title": "frontend", "scope": ["src/frontend.py"]},
    ])
    store.conn.execute("UPDATE provider SET max_concurrent = 2")
    ingested = planner.ingest(store, project, planner.read_plan(tmp_path))

    assert [t.state for t in ingested.tasks] == [TaskState.DISCOVERED] * 2
    assert Scheduler(store, project).frontier().refs == []

    promoted = planner.promote_all(store, ingested.tasks)
    assert [t.state for t in promoted] == [TaskState.READY] * 2
    assert set(Scheduler(store, project).frontier().refs) == {t.ref for t in promoted}


def test_ingest_records_dependencies_named_later_in_the_file(store, project, tmp_path):
    write_plan(tmp_path, [
        {"title": "third", "scope": ["src/c.py"], "depends_on": ["first"]},
        {"title": "first", "scope": ["src/a.py"]},
    ])
    ingested = planner.ingest(store, project, planner.read_plan(tmp_path))
    third, first = ingested.tasks

    edges = store.edges_from(third.id, EdgeKind.DEPENDS_ON)
    assert [e.to_task_id for e in edges] == [first.id]


def test_a_promoted_task_with_unmet_dependencies_is_blocked(store, project, tmp_path):
    write_plan(tmp_path, [
        {"title": "first", "scope": ["src/a.py"]},
        {"title": "second", "scope": ["src/b.py"], "depends_on": ["first"]},
    ])
    ingested = planner.ingest(store, project, planner.read_plan(tmp_path))
    promoted = planner.promote_all(store, ingested.tasks)
    assert [t.state for t in promoted] == [TaskState.READY, TaskState.BLOCKED]


def test_a_plan_describing_a_cycle_is_refused(store, project, tmp_path):
    write_plan(tmp_path, [
        {"title": "a", "scope": ["src/a.py"], "depends_on": ["b"]},
        {"title": "b", "scope": ["src/b.py"], "depends_on": ["a"]},
    ])
    with pytest.raises(PlanError, match="cycle"):
        planner.ingest(store, project, planner.read_plan(tmp_path))


def test_ingest_reports_overlapping_scopes_before_anything_is_promoted(
    store, project, tmp_path
):
    """The cheapest possible moment to find out the work was split along the wrong
    line."""
    write_plan(tmp_path, [
        {"title": "api", "scope": ["src/api/**"]},
        {"title": "handlers", "scope": ["src/api/handlers.py"]},
    ])
    ingested = planner.ingest(store, project, planner.read_plan(tmp_path))

    assert len(ingested.conflicts) == 1
    assert "src/api/**" in ingested.conflicts[0]
    assert ingested.notes and "graph resolve" in ingested.notes[0]


def test_ingest_links_proposals_back_to_the_task_that_discovered_them(
    store, project, tmp_path
):
    parent = store.create_task(project.id, "planner", scope=[("plan.json", ScopeMode.WRITE)])
    write_plan(tmp_path, [{"title": "found", "scope": ["src/a.py"]}])
    ingested = planner.ingest(store, project, planner.read_plan(tmp_path), parent=parent)

    edges = store.edges_from(ingested.tasks[0].id, EdgeKind.SPAWNED_BY)
    assert [e.to_task_id for e in edges] == [parent.id]
