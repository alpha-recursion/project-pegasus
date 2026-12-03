"""One graph for dependencies and file conflicts (README section 9).

A dependency says *this task runs after that one*. A file conflict says *these two
cannot run at the same time*. Section 9.2 is explicit that these are not two
systems: resolving a conflict into an ordering edge collapses both into a single
structure, and then there is one graph to visualize, one for a human to edit, and
one to reason about. Cycle detection catches circular dependencies **and** mutually
blocking pairs, for free, because they are the same shape.

So this module adds no store of its own. It reads and writes `task_edge`, the
table build step 2 already put in place, and contributes three things:

    overlap detection   which declared write scopes collide, before anything runs
    cycle rejection     an edge that would make the graph unschedulable is refused
    resolution          a human orients a conflict into an ordering edge

Four decisions here are deliberate:

**Conflicts are computed from declared scope, never from the filesystem.** A file
scope is a prediction (section 10.1), and the whole point of predicting it is to
answer "can these two run together?" *before* either has written anything. Asking
the worktrees would answer only after the collision.

**Over-reporting is the safe direction.** Two globs conflict if some path could
match both. Where the answer is genuinely ambiguous - an exotic pattern this
module cannot reason about exactly - it reports a conflict. A false conflict costs
serialization; a missed one costs two agents writing the same file.

**A conflict edge never widens anybody's scope.** Recording that T-002 and T-004
overlap changes no `task_file` row. The overlap is the signal that the
decomposition was wrong, and quietly merging or splitting scope to make it go away
would erase exactly that signal.

**Orientation is policy, not architecture** (section 9.2). Which of two conflicting
tasks goes first depends on risk, size, or what it unblocks - none of which this
module knows. So `resolve` takes the ordering from its caller and refuses only the
orderings that are structurally impossible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Iterable, Iterator

from .db.store import Store
from .enums import TERMINAL_TASK_STATES, EdgeKind, ScopeMode, TaskState
from .models import Project, Task, TaskEdge

#: States whose tasks can no longer collide with anything. A COMPLETED task's
#: files are already merged history and a CANCELLED one will never write; keeping
#: either in the conflict analysis would report collisions nobody can act on.
_SETTLED: frozenset[TaskState] = TERMINAL_TASK_STATES


class GraphError(Exception):
    pass


class CycleError(GraphError):
    """An edge was refused because it would close a loop.

    Carries the path rather than only saying "cycle": a human being told
    `T-004 -> T-002 -> T-001 -> T-004` can see which edge to remove, and one told
    "cycle detected" has to reconstruct it by hand.
    """

    def __init__(self, path: list[str]) -> None:
        self.path = path
        super().__init__("dependency cycle: " + " -> ".join(path))


# ---------------------------------------------------------------------------
# Glob overlap
#
# `scope.py` answers "does this path match this glob?". The question here is one
# step earlier and cannot be answered by matching paths, because no path exists
# yet: "could any path match *both* of these globs?"
# ---------------------------------------------------------------------------


def _variants(pattern: str) -> list[list[str]]:
    """The segment lists one declared glob is equivalent to.

    Mirrors the three readings `scope._matcher` compiles, so the conflict analysis
    and the tool boundary agree about what a rule covers. They must: a conflict
    that enforcement would not actually produce is noise, and one it would produce
    but this misses is a collision.
    """
    normalized = pattern.replace("\\", "/").strip().removeprefix("./").rstrip("/")
    if not normalized:
        return []

    forms = [normalized]
    if normalized.endswith("/**"):
        # `src/api/**` also answers for `src/api` itself.
        forms.append(normalized[:-3])
    elif not any(ch in normalized for ch in "*?["):
        # A glob-free rule is a path prefix, which is what `--scope src/api` means.
        forms.append(f"{normalized}/**")

    return [_segments(form) for form in forms]


def _segments(pattern: str) -> list[str]:
    """Split into segments, widening anything this module cannot reason about.

    A segment that contains `**` without being `**` (say `**.py`) crosses directory
    separators in the real matcher, and reasoning about that exactly is not worth
    the code. Treating it as "any number of segments" over-reports rather than
    under-reports, which is the direction that fails safe.
    """
    return ["**" if "**" in seg else seg for seg in pattern.split("/")]


def _closure(atom: str, index: int) -> list[int]:
    """Positions reachable from `index` without consuming a character."""
    positions = []
    while True:
        positions.append(index)
        if index < len(atom) and atom[index] == "*":
            index += 1
        else:
            return positions


def _steps(atom: str, index: int) -> list[tuple[int, str | None]]:
    """Ways to consume exactly one character. `None` means "any character"."""
    if index >= len(atom):
        return []
    char = atom[index]
    if char == "*":
        return [(index, None)]  # stays put; a star consumes as many as it likes
    if char == "?":
        return [(index + 1, None)]
    return [(index + 1, char)]


@lru_cache(maxsize=4096)
def _atoms_overlap(left: str, right: str) -> bool:
    """Whether some string matches both single-segment patterns.

    A product search over the two patterns read as automata. `*` and `?` are the
    only metacharacters, matching `scope._translate`, which escapes everything
    else - including `[`, so a character class is a literal here as it is there.
    """
    start = {(i, j) for i in _closure(left, 0) for j in _closure(right, 0)}
    seen = set(start)
    stack = list(start)
    while stack:
        i, j = stack.pop()
        if i == len(left) and j == len(right):
            return True
        for next_i, char_i in _steps(left, i):
            for next_j, char_j in _steps(right, j):
                if char_i is not None and char_j is not None and char_i != char_j:
                    continue
                for a in _closure(left, next_i):
                    for b in _closure(right, next_j):
                        if (a, b) not in seen:
                            seen.add((a, b))
                            stack.append((a, b))
    return False


def _segments_overlap(left: list[str], right: list[str]) -> bool:
    """Whether some path could match both segment lists.

    `**` matches zero or more whole segments; everything else matches exactly one.
    Each recursive call shortens one side, so this terminates on any input.
    """
    if not left and not right:
        return True
    if not left:
        return all(seg == "**" for seg in right)
    if not right:
        return all(seg == "**" for seg in left)
    if left[0] == "**":
        return _segments_overlap(left[1:], right) or _segments_overlap(left, right[1:])
    if right[0] == "**":
        return _segments_overlap(left, right[1:]) or _segments_overlap(left[1:], right)
    if not _atoms_overlap(left[0], right[0]):
        return False
    return _segments_overlap(left[1:], right[1:])


def globs_overlap(left: str, right: str) -> bool:
    """Whether two declared globs could ever claim the same path."""
    return any(
        _segments_overlap(a, b) for a in _variants(left) for b in _variants(right)
    )


# ---------------------------------------------------------------------------
# The graph
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Conflict:
    """Two tasks whose declared write scopes could claim the same file.

    Holds the *pairs of globs* that collide rather than a merged set, because the
    pairs are what a human needs to re-split the work. A union would say the two
    tasks overlap without saying where.
    """

    left: Task
    right: Task
    globs: tuple[tuple[str, str], ...]

    @property
    def key(self) -> tuple[int, int]:
        """Canonical, order-independent identity for the pair."""
        return (min(self.left.id, self.right.id), max(self.left.id, self.right.id))

    @property
    def reason(self) -> str:
        pairs = ", ".join(f"{a} ~ {b}" for a, b in self.globs[:5])
        more = "" if len(self.globs) <= 5 else f" (+{len(self.globs) - 5} more)"
        return f"write scopes overlap: {pairs}{more}"


@dataclass
class ConflictSync:
    """What `refresh_conflicts` changed. Reported so a caller can say so."""

    recorded: list[Conflict] = field(default_factory=list)
    cleared: list[tuple[str, str]] = field(default_factory=list)
    ordered: list[Conflict] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.recorded or self.cleared)


class TaskGraph:
    """One project's tasks and the edges between them.

    Reads the store on demand rather than caching a snapshot: the graph is mutable
    by design (section 9.1), and a cached copy would be answering questions about a
    graph that has already changed.
    """

    def __init__(self, store: Store, project: Project) -> None:
        self.store = store
        self.project = project

    # ---- reading ----------------------------------------------------------

    def tasks(self, include_settled: bool = True) -> list[Task]:
        tasks = self.store.list_tasks(self.project.id)
        if include_settled:
            return tasks
        return [t for t in tasks if t.state not in _SETTLED]

    def edges(self, kind: EdgeKind | None = None) -> list[TaskEdge]:
        return self.store.list_edges(self.project.id, kind)

    def dependencies(self, task_id: int) -> list[Task]:
        """Tasks this one waits for."""
        return [
            self.store.get_task_by_id(e.to_task_id)
            for e in self.store.edges_from(task_id, EdgeKind.DEPENDS_ON)
        ]

    def dependents(self, task_id: int) -> list[Task]:
        """Tasks waiting for this one. What completing it would unblock."""
        return [
            self.store.get_task_by_id(e.from_task_id)
            for e in self.store.edges_to(task_id, EdgeKind.DEPENDS_ON)
        ]

    def conflicting(self, task_id: int) -> list[Task]:
        """The other side of every recorded conflict, whichever way it is stored.

        A conflict is symmetric and its row is not, so both directions are read.
        """
        others = {
            e.to_task_id for e in self.store.edges_from(task_id, EdgeKind.CONFLICTS_WITH)
        } | {e.from_task_id for e in self.store.edges_to(task_id, EdgeKind.CONFLICTS_WITH)}
        return [self.store.get_task_by_id(other) for other in sorted(others)]

    def write_globs(self, task_id: int) -> list[str]:
        return [
            entry.path_glob
            for entry in self.store.list_scope(task_id)
            if entry.mode is ScopeMode.WRITE
        ]

    # ---- dependency edges -------------------------------------------------

    def add_dependency(
        self, task: Task, depends_on: Task, reason: str | None = None
    ) -> TaskEdge:
        """Record that `task` must wait for `depends_on`.

        Refused if it would close a loop. A cycle is not a slow graph, it is an
        unschedulable one: every task in it waits for a task that waits for it, so
        none is ever READY and the scheduler stalls with no failure to report.
        """
        if task.id == depends_on.id:
            raise GraphError(f"{task.ref} cannot depend on itself")
        path = self._path(depends_on.id, task.id)
        if path is not None:
            raise CycleError([task.ref, *[self.store.get_task_by_id(i).ref for i in path]])
        return self.store.add_edge(task.id, depends_on.id, EdgeKind.DEPENDS_ON, reason)

    def remove_dependency(self, task: Task, depends_on: Task) -> bool:
        return self.store.delete_edge(task.id, depends_on.id, EdgeKind.DEPENDS_ON)

    def spawn(self, parent: Task, child: Task, reason: str | None = None) -> TaskEdge:
        """Record that `parent`'s work discovered `child` (section 9.1).

        Real work finds more work, and an agent that widened its own scope instead
        would make the discovery invisible. The edge is the structured version of
        that event; promotion out of DISCOVERED stays a human or planner decision.
        """
        return self.store.add_edge(child.id, parent.id, EdgeKind.SPAWNED_BY, reason)

    # ---- conflict edges ---------------------------------------------------

    def detect_conflicts(self, include_settled: bool = False) -> list[Conflict]:
        """Every pair of live tasks whose declared write scopes could collide.

        Read scopes are not compared: a read cannot collide with anything, which is
        the same reason `scope.py` leaves reads open by default.
        """
        tasks = self.tasks(include_settled=include_settled)
        globs = {task.id: self.write_globs(task.id) for task in tasks}
        conflicts: list[Conflict] = []
        for index, left in enumerate(tasks):
            for right in tasks[index + 1 :]:
                pairs = tuple(
                    (a, b)
                    for a in globs[left.id]
                    for b in globs[right.id]
                    if globs_overlap(a, b)
                )
                if pairs:
                    conflicts.append(Conflict(left, right, pairs))
        return conflicts

    def conflicts_for(self, task: Task) -> list[Conflict]:
        return [c for c in self.detect_conflicts() if task.id in c.key]

    def is_ordered(self, left_id: int, right_id: int) -> bool:
        """Whether one of the pair already runs after the other.

        An ordered pair cannot run at the same time, so it has no conflict left to
        record - that is what resolving a conflict into an ordering edge means.
        """
        return (
            self._path(left_id, right_id) is not None
            or self._path(right_id, left_id) is not None
        )

    def refresh_conflicts(self, include_settled: bool = False) -> ConflictSync:
        """Re-run conflict analysis and make the recorded edges match it.

        Called whenever a node or a scope changes (section 9.1). It both adds and
        removes: a task that finishes, or a scope a human narrows, must be able to
        take its conflict edge away again, or the graph accumulates collisions that
        stopped being true.

        Conflict edges are stored once per pair, lowest task id first. The relation
        is symmetric; storing it twice would mean every removal had two rows to
        find and every listing showed each collision twice.
        """
        found = {c.key: c for c in self.detect_conflicts(include_settled=include_settled)}
        sync = ConflictSync()

        for key, conflict in found.items():
            if self.is_ordered(*key):
                # Already serialized by a dependency; there is nothing concurrent
                # left to warn about.
                sync.ordered.append(conflict)
                continue
            low, high = key
            existing = self.store.edges_from(low, EdgeKind.CONFLICTS_WITH)
            if not any(e.to_task_id == high for e in existing):
                self.store.add_edge(low, high, EdgeKind.CONFLICTS_WITH, conflict.reason)
                sync.recorded.append(conflict)

        for edge in self.edges(EdgeKind.CONFLICTS_WITH):
            key = (min(edge.from_task_id, edge.to_task_id), max(edge.from_task_id, edge.to_task_id))
            if key in found and not self.is_ordered(*key):
                continue
            self.store.delete_edge(edge.from_task_id, edge.to_task_id, EdgeKind.CONFLICTS_WITH)
            sync.cleared.append(
                (
                    self.store.get_task_by_id(edge.from_task_id).ref,
                    self.store.get_task_by_id(edge.to_task_id).ref,
                )
            )
        return sync

    def resolve_conflict(self, first: Task, second: Task, reason: str | None = None) -> TaskEdge:
        """Orient a conflict into an ordering: `second` runs after `first`.

        This is the human action the graph is waiting for. Note what it does *not*
        do: no `task_file` row changes. Widening or trimming either task's scope to
        make the overlap disappear would destroy the signal that the decomposition
        was wrong, and would do it silently.
        """
        if first.id == second.id:
            raise GraphError("a task cannot be ordered against itself")
        edge = self.add_dependency(
            second, first, reason or f"conflict resolved: {second.ref} runs after {first.ref}"
        )
        low, high = min(first.id, second.id), max(first.id, second.id)
        self.store.delete_edge(low, high, EdgeKind.CONFLICTS_WITH)
        self.store.delete_edge(high, low, EdgeKind.CONFLICTS_WITH)
        return edge

    # ---- structure --------------------------------------------------------

    def _adjacency(self) -> dict[int, list[int]]:
        """Task -> the tasks it waits for."""
        out: dict[int, list[int]] = {t.id: [] for t in self.tasks()}
        for edge in self.edges(EdgeKind.DEPENDS_ON):
            out.setdefault(edge.from_task_id, []).append(edge.to_task_id)
            out.setdefault(edge.to_task_id, [])
        return out

    def _path(self, start: int, goal: int) -> list[int] | None:
        """A dependency path from `start` to `goal`, or None.

        Used for cycle rejection: adding "A depends on B" closes a loop exactly
        when B already reaches A.
        """
        if start == goal:
            return [start]
        adjacency = self._adjacency()
        stack: list[tuple[int, list[int]]] = [(start, [start])]
        seen = {start}
        while stack:
            node, path = stack.pop()
            for nxt in adjacency.get(node, []):
                if nxt == goal:
                    return [*path, nxt]
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append((nxt, [*path, nxt]))
        return None

    def find_cycle(self) -> list[str] | None:
        """Any dependency cycle already in the graph, as task refs.

        `add_dependency` refuses to create one, but edges can arrive from a direct
        store write or an older database, so the graph can still be asked.
        """
        adjacency = self._adjacency()
        colour: dict[int, int] = {}

        def walk(node: int, path: list[int]) -> list[int] | None:
            colour[node] = 1
            for nxt in adjacency.get(node, []):
                if colour.get(nxt) == 1:
                    return [*path[path.index(nxt) :], nxt] if nxt in path else [nxt, node, nxt]
                if colour.get(nxt, 0) == 0:
                    found = walk(nxt, [*path, nxt])
                    if found is not None:
                        return found
            colour[node] = 2
            return None

        for node in adjacency:
            if colour.get(node, 0) == 0:
                found = walk(node, [node])
                if found is not None:
                    return [self.store.get_task_by_id(i).ref for i in found]
        return None

    def topological_order(self) -> list[Task]:
        """Dependencies before dependents, ties broken by task ref.

        Ordering only - it says nothing about what may run, which is the
        scheduler's calculation over provider capacity, machine resources and
        conflicts, and belongs to build step 19.
        """
        adjacency = self._adjacency()
        cycle = self.find_cycle()
        if cycle is not None:
            raise CycleError(cycle)

        by_id = {t.id: t for t in self.tasks()}
        ordered: list[Task] = []
        done: set[int] = set()

        def visit(node: int) -> None:
            if node in done:
                return
            done.add(node)
            for nxt in sorted(adjacency.get(node, []), key=lambda i: by_id[i].ref if i in by_id else ""):
                visit(nxt)
            if node in by_id:
                ordered.append(by_id[node])

        for node in sorted(adjacency, key=lambda i: by_id[i].ref if i in by_id else ""):
            visit(node)
        return ordered

    def blocked_by(self, task: Task) -> list[Task]:
        """Dependencies that are not COMPLETED, plus unresolved conflicts.

        Both stop a task starting, and a human asking "why has this not run?" needs
        one answer rather than two places to look.
        """
        blockers = list(self.store.unmet_dependencies(task.id))
        known = {t.id for t in blockers}
        for other in self.conflicting(task.id):
            if other.state not in _SETTLED and other.id not in known:
                blockers.append(other)
        return blockers

    def describe(self) -> Iterator[tuple[Task, list[Task], list[Task], list[Task]]]:
        """One row per task: its dependencies, dependents and conflicts."""
        for task in self.tasks():
            yield (
                task,
                self.dependencies(task.id),
                self.dependents(task.id),
                self.conflicting(task.id),
            )


def refs(tasks: Iterable[Task]) -> str:
    return ", ".join(t.ref for t in tasks)
