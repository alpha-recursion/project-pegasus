"""Delegation: a conversation handing work to the autonomous engine (phase 7).

This is the join between the two halves of PEGASUS, and the tests here are mostly
about what it must *not* do. The engine underneath is unchanged and heavily
tested already; what is new is a second caller reaching it, and the risk is that
the second caller quietly relaxes a rule the first one enforces.
"""

from __future__ import annotations

import pytest

from pegasus.db.store import Store
from pegasus.enums import ScopeMode, TaskState
from pegasus.tools import ToolGateway


@pytest.fixture
def gateway(store: Store, project, pegasus_home):
    thread = store.create_thread(project.id)
    return ToolGateway.for_thread(store, project, thread)


@pytest.fixture
def spawned(monkeypatch):
    """Record spawn attempts instead of starting real subprocesses.

    The spawn path itself is `execution.spawn_run`, which has its own tests and
    its own refusals; what matters here is that chat reaches it with the right
    task, and does not reach it at all when it should not.
    """
    from pathlib import Path

    import pegasus.tools as tools_mod
    from pegasus.execution import Spawned

    calls: list = []

    def fake(store, project, task, **kwargs):
        calls.append(task)
        return Spawned(started=True, pid=4242, log_path=Path("run.log"))

    monkeypatch.setattr(tools_mod.execution, "spawn_run", fake)
    return calls


def test_delegation_creates_a_real_task_and_starts_it(gateway, store, project, agent, spawned):
    outcome = gateway.execute(
        "spawn_task",
        {
            "title": "Fix the reports page",
            "objective": "Reports renders without the N+1 query.",
            "write_scope": ["src/reports/**"],
        },
    )

    assert outcome.is_error is False
    task = store.get_task(project.id, "T-001")
    assert task.title == "Fix the reports page"
    assert task.objective.startswith("Reports renders")
    # READY, not DISCOVERED: only READY may start, and only promotion produces
    # it - work nobody accepted never starts on its own.
    assert task.state is TaskState.READY
    assert [t.ref for t in spawned] == ["T-001"]
    assert "T-001" in outcome.content
    assert "4242" in outcome.content


def test_the_spawned_task_carries_its_own_scope(gateway, store, project, agent, spawned):
    """Not the conversation's.

    A task that silently borrowed a chat's grants would widen a boundary
    somebody set for a different purpose - and the chat's grants are about the
    person's working tree, while the task's are about its own worktree.
    """
    store.grant_thread_scope(gateway.thread.id, "**", ScopeMode.WRITE, granted_by="test")

    gateway.execute(
        "spawn_task",
        {"title": "t", "objective": "o", "write_scope": ["src/reports/**"]},
    )

    task = store.get_task(project.id, "T-001")
    assert [(f.path_glob, f.mode) for f in store.list_scope(task.id)] == [
        ("src/reports/**", ScopeMode.WRITE)
    ]


def test_delegation_without_a_scope_is_refused(gateway, store, project, agent, spawned):
    """An unscoped task can write nothing and would fail at its first edit,
    having already provisioned a worktree. Refusing up front is cheaper and
    says why."""
    outcome = gateway.execute(
        "spawn_task", {"title": "t", "objective": "o", "write_scope": []}
    )

    assert outcome.is_error
    assert "write_scope is required" in outcome.content
    assert spawned == []
    assert store.list_tasks(project.id) == []


def test_delegation_without_an_agent_says_so_rather_than_creating_a_stranded_task(
    gateway, store, project, spawned
):
    """No agent registered means nothing can run it. Creating the task anyway
    leaves a READY task nobody will ever pick up."""
    outcome = gateway.execute(
        "spawn_task", {"title": "t", "objective": "o", "write_scope": ["src/**"]}
    )

    assert outcome.is_error
    assert "No agents are registered" in outcome.content
    assert store.list_tasks(project.id) == []


def test_a_refused_spawn_reports_the_reason(gateway, store, project, agent, monkeypatch):
    """`spawn_run` returns refusals rather than raising - a duplicate run, a
    cancelled task. The model needs to see which."""
    import pegasus.tools as tools_mod
    from pegasus.execution import Spawned

    monkeypatch.setattr(
        tools_mod.execution,
        "spawn_run",
        lambda *a, **k: Spawned(started=False, reason="a run is already in flight"),
    )

    outcome = gateway.execute(
        "spawn_task", {"title": "t", "objective": "o", "write_scope": ["src/**"]}
    )

    assert outcome.is_error
    assert "already in flight" in outcome.content
    # The task was still created, and the message says so rather than implying
    # nothing happened.
    assert "T-001" in outcome.content


def test_title_and_objective_are_both_required(gateway, store, project, agent, spawned):
    assert gateway.execute(
        "spawn_task", {"title": "", "objective": "o", "write_scope": ["src/**"]}
    ).is_error
    assert gateway.execute(
        "spawn_task", {"title": "t", "objective": "", "write_scope": ["src/**"]}
    ).is_error
    assert spawned == []


# ---------------------------------------------------------------------------
# Reporting back
# ---------------------------------------------------------------------------


def test_status_reports_what_the_task_is_doing(gateway, store, project):
    task = store.create_task(project.id, "some work", scope=[("src/**", ScopeMode.WRITE)])

    outcome = gateway.execute("task_status", {"ref": task.ref})

    assert outcome.is_error is False
    assert task.ref in outcome.content
    assert "DISCOVERED" in outcome.content


def test_status_includes_the_verdict_once_checks_have_run(
    gateway, store, project, agent
):
    """The point of delegating is that verification decides, not the agent. The
    status has to carry that."""
    from pegasus.enums import VerificationKind

    task = store.create_task(project.id, "work", scope=[("src/**", ScopeMode.WRITE)])
    run = store.start_run(task.id, agent.id)
    store.record_verification(
        task.id,
        kind=VerificationKind.TASK,
        run_id=run.id,
        passed=False,
        newly_failing=["tests/test_reports.py::test_totals"],
    )

    outcome = gateway.execute("task_status", {"ref": task.ref})

    assert "checks   failed" in outcome.content
    assert "test_totals" in outcome.content


def test_status_of_an_unknown_task_is_an_error_not_a_crash(gateway):
    outcome = gateway.execute("task_status", {"ref": "T-999"})
    assert outcome.is_error
    assert "T-999" in outcome.content


def test_delegation_is_offered_as_a_tool(gateway):
    names = {spec.name for spec in gateway.specs()}
    assert {"spawn_task", "task_status"} <= names
