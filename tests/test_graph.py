"""Dependencies and file conflicts as one graph (README §9).

The tests state the rules rather than the implementation: what counts as an
overlap, what a cycle must do, and - the one that matters most - that resolving a
conflict never changes anybody's declared file scope.
"""

from __future__ import annotations

import pytest

from pegasus.enums import EdgeKind, ScopeMode, TaskState
from pegasus.graph import CycleError, GraphError, TaskGraph, globs_overlap


def make(store, project, title: str, *globs: str, mode: ScopeMode = ScopeMode.WRITE):
    return store.create_task(project.id, title, scope=[(g, mode) for g in globs])


# ---------------------------------------------------------------------------
# Glob overlap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "left,right",
    [
        ("src/api.py", "src/api.py"),                       # exact
        ("src/**", "src/api/handlers.py"),                  # ** crosses directories
        ("src/*.py", "src/api.py"),                         # * within one segment
        ("src/api", "src/api/handlers.py"),                 # prefix rule covers contents
        ("src/reports/**", "src/**/handlers.py"),           # two globs, common path exists
        ("src/**/*.py", "src/a/b/c.py"),
        ("docs/**", "docs"),                                # a directory rule covers itself
        ("src/?pi.py", "src/api.py"),                       # ? is one character
    ],
)
def test_overlapping_globs_are_detected(left: str, right: str):
    assert globs_overlap(left, right)
    assert globs_overlap(right, left), "overlap is symmetric"


@pytest.mark.parametrize(
    "left,right",
    [
        ("src/api.py", "src/ui.py"),
        ("src/api/**", "src/ui/**"),
        ("src/*.py", "src/api/handlers.py"),                # * does not cross a separator
        ("src/*.py", "src/api.ts"),
        ("tests/**", "src/**"),
        ("src/a/b.py", "src/a/c.py"),
    ],
)
def test_disjoint_globs_do_not_overlap(left: str, right: str):
    assert not globs_overlap(left, right)
    assert not globs_overlap(right, left)


# ---------------------------------------------------------------------------
# Conflict detection
# ---------------------------------------------------------------------------


def test_non_overlapping_tasks_have_no_conflict(store, project):
    make(store, project, "backend", "src/api/**")
    make(store, project, "frontend", "src/ui/**")
    assert TaskGraph(store, project).detect_conflicts() == []


def test_exact_overlap_is_a_conflict(store, project):
    left = make(store, project, "one", "src/api/handlers.py")
    right = make(store, project, "two", "src/api/handlers.py")
    conflicts = TaskGraph(store, project).detect_conflicts()
    assert len(conflicts) == 1
    assert conflicts[0].key == (left.id, right.id)
    assert conflicts[0].globs == (("src/api/handlers.py", "src/api/handlers.py"),)


def test_glob_overlap_is_a_conflict_and_names_both_sides(store, project):
    make(store, project, "one", "src/reports/**")
    make(store, project, "two", "src/**/api.py")
    conflicts = TaskGraph(store, project).detect_conflicts()
    assert len(conflicts) == 1
    assert conflicts[0].globs == (("src/reports/**", "src/**/api.py"),)
    assert "src/reports/**" in conflicts[0].reason


def test_read_scope_cannot_conflict(store, project):
    """A read cannot collide, which is why reads are open by default in scope.py."""
    make(store, project, "writer", "src/api/**")
    make(store, project, "reader", "src/api/**", mode=ScopeMode.READ)
    assert TaskGraph(store, project).detect_conflicts() == []


def test_a_settled_task_stops_conflicting(store, project):
    """A COMPLETED task's files are history; reporting a collision nobody can act
    on would train people to ignore the report."""
    one = make(store, project, "one", "src/api/**")
    make(store, project, "two", "src/api/**")
    graph = TaskGraph(store, project)
    assert graph.detect_conflicts()

    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING,
                  TaskState.VERIFYING, TaskState.REVIEWING, TaskState.COMPLETED):
        store.set_task_state(one.id, state)
    assert graph.detect_conflicts() == []


# ---------------------------------------------------------------------------
# Recording, and taking edges away again
# ---------------------------------------------------------------------------


def test_refresh_records_one_edge_per_pair(store, project):
    left = make(store, project, "one", "src/api/**")
    right = make(store, project, "two", "src/api/handlers.py")
    graph = TaskGraph(store, project)

    sync = graph.refresh_conflicts()
    assert len(sync.recorded) == 1
    edges = graph.edges(EdgeKind.CONFLICTS_WITH)
    assert len(edges) == 1
    assert (edges[0].from_task_id, edges[0].to_task_id) == (
        min(left.id, right.id),
        max(left.id, right.id),
    )
    # Symmetric to read, however it is stored.
    assert [t.id for t in graph.conflicting(left.id)] == [right.id]
    assert [t.id for t in graph.conflicting(right.id)] == [left.id]

    # Idempotent: running it again records nothing new and removes nothing.
    again = graph.refresh_conflicts()
    assert not again.changed
    assert len(graph.edges(EdgeKind.CONFLICTS_WITH)) == 1


def test_refresh_clears_a_conflict_that_stopped_being_true(store, project):
    """The graph is mutable in both directions (§9.1)."""
    one = make(store, project, "one", "src/api/**")
    two = make(store, project, "two", "src/api/**")
    graph = TaskGraph(store, project)
    graph.refresh_conflicts()
    assert graph.edges(EdgeKind.CONFLICTS_WITH)

    store.conn.execute(
        "UPDATE task_file SET path_glob = ? WHERE task_id = ?", ("src/ui/**", two.id)
    )
    sync = graph.refresh_conflicts()
    assert sync.cleared and not graph.edges(EdgeKind.CONFLICTS_WITH)
    assert graph.conflicting(one.id) == []


def test_an_ordered_pair_records_no_conflict(store, project):
    """Two tasks that cannot run at the same time have nothing left to warn about."""
    first = make(store, project, "one", "src/api/**")
    second = make(store, project, "two", "src/api/**")
    graph = TaskGraph(store, project)
    graph.add_dependency(second, first)

    sync = graph.refresh_conflicts()
    assert sync.recorded == []
    assert len(sync.ordered) == 1
    assert graph.edges(EdgeKind.CONFLICTS_WITH) == []
    # The overlap itself is still reported; only the edge is redundant.
    assert graph.detect_conflicts()


# ---------------------------------------------------------------------------
# Cycles
# ---------------------------------------------------------------------------


def test_a_cycle_is_refused_and_the_error_names_the_path(store, project):
    a = make(store, project, "a", "src/a.py")
    b = make(store, project, "b", "src/b.py")
    c = make(store, project, "c", "src/c.py")
    graph = TaskGraph(store, project)
    graph.add_dependency(a, b)
    graph.add_dependency(b, c)

    with pytest.raises(CycleError) as excinfo:
        graph.add_dependency(c, a)
    path = excinfo.value.path
    assert path[0] == c.ref and path[-1] == c.ref
    assert a.ref in path and b.ref in path
    # Refused means not written: a rejected edge that landed anyway is worse than
    # no check at all.
    assert graph.dependencies(c.id) == []


def test_a_task_cannot_depend_on_itself(store, project):
    task = make(store, project, "a", "src/a.py")
    with pytest.raises(GraphError):
        TaskGraph(store, project).add_dependency(task, task)


def test_find_cycle_sees_edges_written_around_the_graph(store, project):
    """Edges can arrive from an older database or a direct store write."""
    a = make(store, project, "a", "src/a.py")
    b = make(store, project, "b", "src/b.py")
    store.add_edge(a.id, b.id, EdgeKind.DEPENDS_ON)
    store.add_edge(b.id, a.id, EdgeKind.DEPENDS_ON)

    graph = TaskGraph(store, project)
    assert graph.find_cycle() is not None
    with pytest.raises(CycleError):
        graph.topological_order()


def test_topological_order_puts_dependencies_first(store, project):
    a = make(store, project, "a", "src/a.py")
    b = make(store, project, "b", "src/b.py")
    c = make(store, project, "c", "src/c.py")
    graph = TaskGraph(store, project)
    graph.add_dependency(c, a)
    graph.add_dependency(c, b)

    order = [t.ref for t in graph.topological_order()]
    assert order.index(a.ref) < order.index(c.ref)
    assert order.index(b.ref) < order.index(c.ref)


# ---------------------------------------------------------------------------
# Resolution by human action
# ---------------------------------------------------------------------------


def test_resolving_a_conflict_orders_it_and_leaves_scope_alone(store, project):
    """The load-bearing rule: a conflict must never silently widen file scope."""
    first = make(store, project, "one", "src/api/**")
    second = make(store, project, "two", "src/api/handlers.py")
    graph = TaskGraph(store, project)
    graph.refresh_conflicts()
    before = {
        t.id: sorted((e.path_glob, e.mode) for e in store.list_scope(t.id))
        for t in (first, second)
    }

    graph.resolve_conflict(first, second, reason="handlers are smaller")

    assert [t.id for t in graph.dependencies(second.id)] == [first.id]
    assert graph.edges(EdgeKind.CONFLICTS_WITH) == []
    assert {
        t.id: sorted((e.path_glob, e.mode) for e in store.list_scope(t.id))
        for t in (first, second)
    } == before


def test_resolving_the_wrong_way_round_is_refused(store, project):
    """An ordering that would close a loop is structurally impossible, whatever
    the operator prefers."""
    first = make(store, project, "one", "src/api/**")
    second = make(store, project, "two", "src/api/**")
    graph = TaskGraph(store, project)
    graph.add_dependency(first, second)  # first already waits for second

    with pytest.raises(CycleError):
        graph.resolve_conflict(first, second)


def test_blocked_by_reports_dependencies_and_conflicts_together(store, project):
    dep = make(store, project, "dep", "src/dep.py")
    other = make(store, project, "other", "src/api/**")
    task = make(store, project, "task", "src/api/**")
    graph = TaskGraph(store, project)
    graph.add_dependency(task, dep)
    graph.refresh_conflicts()

    blockers = {t.ref for t in graph.blocked_by(store.get_task_by_id(task.id))}
    assert blockers == {dep.ref, other.ref}


def test_spawned_by_records_where_discovered_work_came_from(store, project):
    parent = make(store, project, "parent", "src/a.py")
    child = make(store, project, "child", "src/b.py")
    graph = TaskGraph(store, project)
    graph.spawn(parent, child, reason="found while working")

    edges = graph.edges(EdgeKind.SPAWNED_BY)
    assert len(edges) == 1
    assert (edges[0].from_task_id, edges[0].to_task_id) == (child.id, parent.id)
    # A proposal is not schedulable work until somebody promotes it.
    assert store.get_task_by_id(child.id).state is TaskState.DISCOVERED
