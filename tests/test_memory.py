"""Durable project memory (README §12).

The hard question this layer answers is not how to store a fact but which facts
deserve storing and who is allowed to write one. §12.2 gives five rules, and every
test below states one of them rather than describing the implementation:

  * memory is written by verified tasks, never mid-run;
  * every entry carries provenance;
  * reverting, reopening or superseding a task revokes what it produced;
  * contradictions surface rather than silently coexisting;
  * confidence is recorded, and current code outranks memory (Risk 7).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from pegasus import memory as memory_mod
from pegasus.adapters import Capabilities, ClaudeCodeAdapter
from pegasus.enums import ExitClass, MemoryKind, ScopeMode, TaskState
from pegasus.events import RunRecorder
from pegasus.lifecycle import can_transition
from pegasus.memory import MemoryError_
from pegasus.pipeline import TaskPipeline
from pegasus.prompt import build_task_prompt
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


def make_task(store, project, title="reports", scope="src/reports/**"):
    return store.create_task(project.id, title, scope=[(scope, ScopeMode.WRITE)])


def complete(store, task_id):
    """Walk a task to COMPLETED along whichever legal steps it still needs."""
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING,
                  TaskState.VERIFYING, TaskState.REVIEWING, TaskState.COMPLETED):
        if can_transition(store.get_task_by_id(task_id).state, state):
            store.set_task_state(task_id, state)
    return store.get_task_by_id(task_id)


# ---------------------------------------------------------------------------
# Write authority (§12.2)
# ---------------------------------------------------------------------------


def test_a_human_can_record_a_fact_with_no_task_behind_it(store, project):
    """The rule exists because an agent mid-run is an unreliable narrator of its
    own work, not because people need permission."""
    written = memory_mod.remember(
        store, project, MemoryKind.CONSTRAINT,
        "report totals must stay integers; the billing export parses them",
        confidence=0.95,
    )
    assert written.memory.is_live
    assert written.memory.confidence == 0.95
    assert not written.conflicted


def test_an_unverified_task_cannot_write_memory(store, project):
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING):
        store.set_task_state(task.id, state)

    with pytest.raises(MemoryError_, match="never mid-run"):
        memory_mod.remember(
            store, project, MemoryKind.DECISION, "chose async jobs",
            task=store.get_task_by_id(task.id),
        )


def test_an_empty_statement_is_refused(store, project):
    with pytest.raises(MemoryError_):
        memory_mod.remember(store, project, MemoryKind.GOTCHA, "   ")


def test_harvest_turns_a_completed_tasks_decisions_into_memory(store, project, agent):
    """The `decision` table already holds what §12.1 says deserves remembering, and
    it was captured live rather than asked for afterwards."""
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id)
    RunRecorder(store, run.id).decision(
        "used a cursor rather than offset paging",
        "offset paging drifted when rows were inserted mid-scan",
    )
    task = complete(store, task.id)

    written = memory_mod.harvest(store, project, task)
    assert [m.statement for m in written] == ["used a cursor rather than offset paging"]
    assert written[0].detail.startswith("offset paging drifted")
    assert written[0].kind is MemoryKind.DECISION


def test_harvest_does_nothing_for_a_task_that_is_not_completed(store, project, agent):
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id)
    RunRecorder(store, run.id).decision("half a thought", "")

    assert memory_mod.harvest(store, project, store.get_task_by_id(task.id)) == []


def test_harvest_is_idempotent(store, project, agent):
    """Runs on every completion, and a task can complete more than once."""
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id)
    RunRecorder(store, run.id).decision("kept the existing serializer", "wire format is public")
    task = complete(store, task.id)

    memory_mod.harvest(store, project, task)
    memory_mod.harvest(store, project, task)
    assert len(store.memory_from_task(task.id)) == 1


def test_every_entry_carries_provenance(store, project, agent):
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    store.update_task_git(task.id, branch="pegasus/t-001", base_commit="abc123def456")
    run = store.start_run(task.id, agent.id)
    RunRecorder(store, run.id).decision("chose async jobs", "sync analysis timed out")
    task = complete(store, task.id)

    entry = memory_mod.harvest(store, project, task)[0]
    assert entry.source_task_id == task.id
    assert entry.source_run_id == run.id
    assert entry.source_commit == "abc123def456"


# ---------------------------------------------------------------------------
# Revocation
# ---------------------------------------------------------------------------


def test_reopening_a_task_revokes_what_it_taught(store, project, agent):
    """If the work no longer stands, neither does the reasoning behind it."""
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id)
    RunRecorder(store, run.id).decision("cached the report totals", "recomputing was slow")
    task = complete(store, task.id)
    memory_mod.harvest(store, project, task)

    task = store.set_task_state(task.id, TaskState.REOPENED)
    revoked = memory_mod.revoke_for_task(store, task, "the caching approach was wrong")

    assert len(revoked) == 1
    assert not revoked[0].is_live
    assert "caching approach was wrong" in revoked[0].invalidated_reason
    # Revoked, not deleted: a belief that turned out to be wrong is itself a fact.
    assert store.get_memory(revoked[0].id).statement == "cached the report totals"
    assert store.list_memory(project.id) == []
    assert len(store.list_memory(project.id, include_invalidated=True)) == 1


def test_a_revoked_entry_does_not_come_back_in_search(store, project):
    written = memory_mod.remember(store, project, MemoryKind.GOTCHA, "timezones drift on export")
    assert memory_mod.search(store, project, "timezones")
    store.invalidate_memory(written.memory.id, "fixed at the source")
    assert memory_mod.search(store, project, "timezones") == []


# ---------------------------------------------------------------------------
# Contradictions (§12.2)
# ---------------------------------------------------------------------------


def test_a_contradicting_entry_is_linked_and_reported(store, project):
    """Surfaced, never adjudicated: which of two contradicting facts is true is not
    something a term overlap can decide."""
    first = memory_mod.remember(
        store, project, MemoryKind.CONVENTION,
        "report totals are computed synchronously in the request handler",
    )
    second = memory_mod.remember(
        store, project, MemoryKind.CONVENTION,
        "report totals are computed asynchronously in a background handler",
    )

    assert second.conflicted
    assert [m.id for m in second.contradicts] == [first.memory.id]
    edges = store.memory_edges(second.memory.id, memory_mod.CONTRADICTS)
    assert len(edges) == 1
    # Both stay live. Resolving the disagreement is a person's job.
    assert store.get_memory(first.memory.id).is_live
    assert second.memory.is_live


def test_unrelated_entries_are_not_treated_as_contradictions(store, project):
    memory_mod.remember(store, project, MemoryKind.DECISION, "chose SQLite over Postgres for state")
    second = memory_mod.remember(
        store, project, MemoryKind.GOTCHA, "the CSV export writes CRLF on Windows only"
    )
    assert not second.conflicted


def test_saying_the_same_thing_twice_is_not_a_contradiction(store, project):
    statement = "the billing export parses report totals as integers"
    memory_mod.remember(store, project, MemoryKind.CONSTRAINT, statement)
    assert not memory_mod.remember(store, project, MemoryKind.CONSTRAINT, statement).conflicted


# ---------------------------------------------------------------------------
# Retrieval and the context packet (§7, §12.1)
# ---------------------------------------------------------------------------


def test_retrieval_matches_a_task_by_the_words_of_its_objective(store, project):
    memory_mod.remember(
        store, project, MemoryKind.DECISION,
        "pagination in the reports API is cursor based",
        confidence=0.9,
    )
    memory_mod.remember(store, project, MemoryKind.GOTCHA, "the login form debounces twice")

    task = store.create_task(
        project.id, "reports pagination", objective="Fix cursor pagination in the reports API",
        scope=[("src/reports/**", ScopeMode.WRITE)],
    )
    found = memory_mod.relevant(store, project, task)
    assert [m.statement for m in found] == ["pagination in the reports API is cursor based"]


def test_retrieval_also_matches_by_the_files_a_memory_came_from(store, project):
    """Either signal alone misses half the answer: a constraint recorded while
    editing a file is relevant to the next task editing it, whatever words it uses."""
    memory_mod.remember(
        store, project, MemoryKind.CONSTRAINT,
        "this module must stay importable without the database",
        paths=["src/reports/api.py"],
    )
    task = store.create_task(
        project.id, "unrelated wording", objective="Tidy imports",
        scope=[("src/reports/**", ScopeMode.WRITE)],
    )
    assert len(memory_mod.relevant(store, project, task)) == 1


def test_a_task_is_not_given_its_own_conclusions(store, project, agent):
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id)
    RunRecorder(store, run.id).decision("reports pagination is cursor based", "")
    task = complete(store, task.id)
    memory_mod.harvest(store, project, task)

    assert memory_mod.relevant(store, project, task) == []


def test_retrieval_is_bounded(store, project):
    """Unbounded retrieval is the whole-repository problem one layer down."""
    for index in range(30):
        memory_mod.remember(
            store, project, MemoryKind.GOTCHA, f"reports api gotcha number {index}",
            paths=["src/reports/api.py"],
        )
    task = make_task(store, project, "reports", "src/reports/**")
    assert len(memory_mod.relevant(store, project, task)) == memory_mod.MAX_RELEVANT


def test_the_prompt_carries_memory_and_says_code_outranks_it(store, project, pegasus_home):
    """Risk 7 made explicit. An agent handed a note and a file that disagree has to
    know which wins."""
    from pegasus.worktree import WorktreeManager

    memory_mod.remember(
        store, project, MemoryKind.CONSTRAINT,
        "report totals must stay integers for the billing export",
        paths=["src/reports/api.py"],
    )
    task = store.create_task(
        project.id, "reports", objective="Fix report totals",
        scope=[("src/reports/**", ScopeMode.WRITE)],
    )
    workspace = WorktreeManager(store, project).acquire(task, install=False).workspace

    prompt = build_task_prompt(store, store.get_task_by_id(task.id), workspace, project=project)
    assert "# Project memory" in prompt
    assert "report totals must stay integers" in prompt
    assert "Current code outranks all of" in prompt


def test_a_project_with_no_memory_gets_no_memory_section(store, project, pegasus_home):
    """An empty heading is context spent on nothing."""
    from pegasus.worktree import WorktreeManager

    task = make_task(store, project)
    workspace = WorktreeManager(store, project).acquire(task, install=False).workspace
    prompt = build_task_prompt(store, store.get_task_by_id(task.id), workspace, project=project)
    assert "# Project memory" not in prompt


def test_a_revoked_memory_never_reaches_a_prompt(store, project, pegasus_home):
    from pegasus.worktree import WorktreeManager

    written = memory_mod.remember(
        store, project, MemoryKind.CONSTRAINT, "reports must paginate by cursor",
        paths=["src/reports/api.py"],
    )
    store.invalidate_memory(written.memory.id, "superseded by offset paging")
    task = make_task(store, project)
    workspace = WorktreeManager(store, project).acquire(task, install=False).workspace

    prompt = build_task_prompt(store, store.get_task_by_id(task.id), workspace, project=project)
    assert "paginate by cursor" not in prompt


# ---------------------------------------------------------------------------
# The lifecycle writes memory only after the checks agree
# ---------------------------------------------------------------------------


def test_a_completed_task_contributes_its_decisions_automatically(
    store, checked_project, agent, pegasus_home
):
    VerificationRunner(store, checked_project).capture_baseline()
    pipeline = TaskPipeline(store, checked_project)
    task = store.create_task(
        checked_project.id, "reports", scope=[("src/reports/**", ScopeMode.WRITE)]
    )
    pipeline.prepare(task, install=False)
    # A decision recorded live during the run, the way an adapter records one.
    run = store.start_run(task.id, agent.id, workspace_id=store.workspace_for_task(task.id).id)
    RunRecorder(store, run.id).decision("kept the public response shape", "clients parse it")
    # `advance_task=False`: this run exists only to carry a decision, and routing
    # the task on it would move it out from under the pipeline about to drive it.
    store.finish_run(run.id, ExitClass.SUCCESS, advance_task=False)

    result = pipeline.advance(
        store.get_task_by_id(task.id), FakeAgent("real_edit"), agent, install=False
    )
    assert result.completed
    assert [m.statement for m in store.list_memory(checked_project.id)] == [
        "kept the public response shape"
    ]


def test_a_task_that_fails_its_integration_gate_teaches_nothing(
    store, checked_project, agent, pegasus_home
):
    """Memory is written by *verified* tasks. A change whose merged suite went red
    has not established that its reasoning was right."""
    VerificationRunner(store, checked_project).capture_baseline()
    pipeline = TaskPipeline(store, checked_project)

    first = store.create_task(
        checked_project.id, "half a", scope=[("src/half_a.py", ScopeMode.WRITE)]
    )
    pipeline.advance(first, FakeAgent("half_a"), agent, install=False)

    second = store.create_task(
        checked_project.id, "half b", scope=[("src/half_b.py", ScopeMode.WRITE)]
    )
    pipeline.prepare(second, install=False)
    run = store.start_run(second.id, agent.id, workspace_id=store.workspace_for_task(second.id).id)
    RunRecorder(store, run.id).decision("added the second half", "seemed independent")
    store.finish_run(run.id, ExitClass.SUCCESS, advance_task=False)
    result = pipeline.advance(
        store.get_task_by_id(second.id), FakeAgent("half_b"), agent, install=False
    )

    assert not result.completed
    assert store.memory_from_task(second.id) == []
