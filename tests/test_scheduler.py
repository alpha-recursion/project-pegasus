"""Safe parallelism (README §10, §9.2).

The scheduler's whole job is the *intersection* of five limits, so the tests are
one per limit plus the cases where two of them interact. What each asserts is that
a task which must not start does not, and - just as important - that the plan says
why, because "nothing started" with no explanation is what makes an orchestrator
impossible to trust.
"""

from __future__ import annotations

import pytest

from pegasus.enums import EdgeKind, ScopeMode, TaskState
from pegasus.graph import TaskGraph
from pegasus.scheduler import DEFAULT_MAX_PARALLEL, Scheduler


def ready(store, project, title: str, scope: str):
    task = store.create_task(project.id, title, scope=[(scope, ScopeMode.WRITE)])
    store.set_task_state(task.id, TaskState.PLANNED)
    return store.set_task_state(task.id, TaskState.READY)


def why(plan, ref: str) -> str:
    return next(reason for task, reason in plan.skipped if task.ref == ref)


# ---------------------------------------------------------------------------
# The happy case
# ---------------------------------------------------------------------------


def test_independent_ready_tasks_are_all_in_the_frontier(store, project, agent):
    store.conn.execute("UPDATE provider SET max_concurrent = 4")
    a = ready(store, project, "backend", "src/backend.py")
    b = ready(store, project, "frontend", "src/frontend.py")

    plan = Scheduler(store, project).frontier()
    assert set(plan.refs) == {a.ref, b.ref}
    assert all(slot.agent.id == agent.id for slot in plan.slots)


def test_the_frontier_is_deterministic(store, project, agent):
    store.conn.execute("UPDATE provider SET max_concurrent = 4")
    ready(store, project, "b", "src/b.py")
    ready(store, project, "a", "src/a.py")
    scheduler = Scheduler(store, project)
    assert scheduler.frontier().refs == scheduler.frontier().refs


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------


def test_a_task_waiting_on_unfinished_work_is_not_scheduled(store, project, agent):
    store.conn.execute("UPDATE provider SET max_concurrent = 4")
    first = ready(store, project, "first", "src/a.py")
    second = ready(store, project, "second", "src/b.py")
    store.add_edge(second.id, first.id, EdgeKind.DEPENDS_ON)

    plan = Scheduler(store, project).frontier()
    assert plan.refs == [first.ref]
    assert first.ref in why(plan, second.ref)


def test_a_cycle_halts_scheduling_rather_than_picking_arbitrarily(store, project, agent):
    a = ready(store, project, "a", "src/a.py")
    b = ready(store, project, "b", "src/b.py")
    store.add_edge(a.id, b.id, EdgeKind.DEPENDS_ON)
    store.add_edge(b.id, a.id, EdgeKind.DEPENDS_ON)

    plan = Scheduler(store, project).frontier()
    assert plan.halted
    assert "cycle" in plan.halt_reason


# ---------------------------------------------------------------------------
# File conflicts
# ---------------------------------------------------------------------------


def test_two_conflicting_tasks_do_not_run_at_the_same_time(store, project, agent):
    store.conn.execute("UPDATE provider SET max_concurrent = 4")
    first = ready(store, project, "api", "src/api/**")
    second = ready(store, project, "handlers", "src/api/handlers.py")
    TaskGraph(store, project).refresh_conflicts()

    plan = Scheduler(store, project).frontier()
    assert len(plan.slots) == 1
    deferred = second.ref if plan.refs == [first.ref] else first.ref
    assert "file conflict" in why(plan, deferred)
    # Deferred, not reordered: orienting a conflict is a human judgement.
    assert store.edges_from(first.id, EdgeKind.DEPENDS_ON) == []
    assert store.edges_from(second.id, EdgeKind.DEPENDS_ON) == []


def test_a_resolved_conflict_stops_blocking_the_frontier(store, project, agent):
    store.conn.execute("UPDATE provider SET max_concurrent = 4")
    first = ready(store, project, "api", "src/api/**")
    second = ready(store, project, "handlers", "src/api/handlers.py")
    graph = TaskGraph(store, project)
    graph.refresh_conflicts()
    graph.resolve_conflict(first, second)

    plan = Scheduler(store, project).frontier()
    assert plan.refs == [first.ref]
    # Now it is an ordering, so the reason changes from a collision to a wait.
    assert "waits for" in why(plan, second.ref)


def test_a_task_conflicting_with_running_work_waits(store, project, agent):
    store.conn.execute("UPDATE provider SET max_concurrent = 4")
    running = ready(store, project, "api", "src/api/**")
    for state in (TaskState.ASSIGNED, TaskState.RUNNING):
        store.set_task_state(running.id, state)
    waiting = ready(store, project, "handlers", "src/api/handlers.py")
    TaskGraph(store, project).refresh_conflicts()

    plan = Scheduler(store, project).frontier()
    assert plan.refs == []
    assert running.ref in why(plan, waiting.ref)


# ---------------------------------------------------------------------------
# Provider capacity (§10.2)
# ---------------------------------------------------------------------------


def test_capacity_is_counted_per_account(store, project, agent):
    """Four agents on one account hit the same wall four times faster."""
    store.conn.execute("UPDATE provider SET max_concurrent = 1")
    a = ready(store, project, "a", "src/a.py")
    b = ready(store, project, "b", "src/b.py")

    plan = Scheduler(store, project).frontier()
    assert len(plan.slots) == 1
    deferred = b.ref if plan.refs == [a.ref] else a.ref
    assert "capacity" in why(plan, deferred)


def test_a_live_run_consumes_its_accounts_capacity(store, project, agent):
    store.conn.execute("UPDATE provider SET max_concurrent = 1")
    busy = ready(store, project, "busy", "src/a.py")
    store.set_task_state(busy.id, TaskState.ASSIGNED)
    run = store.start_run(busy.id, agent.id)
    store.mark_run_running(run.id, pid=1234)
    waiting = ready(store, project, "waiting", "src/b.py")

    plan = Scheduler(store, project).frontier()
    assert plan.refs == []
    assert "capacity" in why(plan, waiting.ref)


def test_work_spreads_across_two_accounts(store, project, agent, other_agent):
    """This is what makes spreading work across accounts meaningful."""
    store.conn.execute("UPDATE provider SET max_concurrent = 1")
    ready(store, project, "a", "src/a.py")
    ready(store, project, "b", "src/b.py")

    plan = Scheduler(store, project).frontier()
    assert len(plan.slots) == 2
    assert {slot.agent.name for slot in plan.slots} == {"claude", "antigravity"}


def test_an_agent_that_can_enforce_scope_is_preferred(store, project, agent, other_agent):
    """Capability, not preference: preflight refuses the other one, so leading with
    it would mean every plan opened with a slot that cannot legally start."""
    store.conn.execute("UPDATE provider SET max_concurrent = 4")
    store.conn.execute(
        "UPDATE agent SET capabilities = ? WHERE name = 'claude'", ('{"permission_hook": true}',)
    )
    ready(store, project, "a", "src/a.py")

    plan = Scheduler(store, project).frontier()
    assert plan.slots[0].agent.name == "claude"


# ---------------------------------------------------------------------------
# Machine limits and the breaker
# ---------------------------------------------------------------------------


def test_the_machine_cap_bounds_the_frontier(store, project, agent):
    store.conn.execute("UPDATE provider SET max_concurrent = 10")
    for index in range(5):
        ready(store, project, f"t{index}", f"src/t{index}.py")

    plan = Scheduler(store, project, max_parallel=2).frontier()
    assert len(plan.slots) == 2
    assert any("machine cap" in reason for _t, reason in plan.skipped)


def test_active_tasks_count_against_the_machine_cap(store, project, agent):
    store.conn.execute("UPDATE provider SET max_concurrent = 10")
    busy = ready(store, project, "busy", "src/a.py")
    store.set_task_state(busy.id, TaskState.ASSIGNED)
    ready(store, project, "next", "src/b.py")

    plan = Scheduler(store, project, max_parallel=1).frontier()
    assert plan.refs == []
    assert any("machine cap" in note for note in plan.notes)


def test_the_global_breaker_halts_everything(store, project, agent):
    """A systemic fault is the one thing no agent can fix."""
    store.set_setting("max_consecutive_failures", 0)
    ready(store, project, "a", "src/a.py")

    plan = Scheduler(store, project).frontier()
    assert plan.halted and plan.slots == []
    assert "consecutive" in plan.halt_reason


def test_an_exhausted_provider_reduces_capacity_without_halting(
    store, project, agent, other_agent
):
    """Quota exhaustion degrades throughput; only a systemic fault halts the graph."""
    store.conn.execute("UPDATE provider SET max_concurrent = 0 WHERE name = 'anthropic'")
    store.conn.execute("UPDATE provider SET max_concurrent = 2 WHERE name = 'google'")
    ready(store, project, "a", "src/a.py")

    plan = Scheduler(store, project).frontier()
    assert not plan.halted
    assert plan.slots[0].agent.name == "antigravity"


# ---------------------------------------------------------------------------
# What is not schedulable at all
# ---------------------------------------------------------------------------


def test_an_unscoped_task_is_never_scheduled(store, project, agent):
    task = store.create_task(project.id, "unscoped")
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)

    plan = Scheduler(store, project).frontier()
    assert plan.refs == []
    assert "no file scope" in why(plan, task.ref)


@pytest.mark.parametrize(
    "state", [TaskState.DISCOVERED, TaskState.CHECKPOINTED, TaskState.INTERRUPTED,
              TaskState.QUOTA_EXHAUSTED, TaskState.COMPLETED, TaskState.NEEDS_HUMAN]
)
def test_only_ready_tasks_are_picked_up(store, project, agent, state):
    """Everything resumable goes through `pegasus continue`, which is a different
    decision: it names the agent taking over."""
    task = store.create_task(project.id, "t", scope=[("src/a.py", ScopeMode.WRITE)])
    path = {
        TaskState.DISCOVERED: [],
        TaskState.CHECKPOINTED: [TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED,
                                 TaskState.RUNNING, TaskState.CHECKPOINTED],
        TaskState.INTERRUPTED: [TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED,
                                TaskState.RUNNING, TaskState.INTERRUPTED],
        TaskState.QUOTA_EXHAUSTED: [TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED,
                                    TaskState.QUOTA_EXHAUSTED],
        TaskState.COMPLETED: [TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED,
                              TaskState.RUNNING, TaskState.VERIFYING, TaskState.REVIEWING,
                              TaskState.COMPLETED],
        TaskState.NEEDS_HUMAN: [TaskState.NEEDS_HUMAN],
    }[state]
    for step in path:
        store.set_task_state(task.id, step)

    assert Scheduler(store, project).frontier().refs == []


def test_the_default_machine_cap_is_a_setting(store, project):
    assert Scheduler(store, project).max_parallel == DEFAULT_MAX_PARALLEL
    store.set_setting("max_parallel_tasks", 7)
    assert Scheduler(store, project).max_parallel == 7
