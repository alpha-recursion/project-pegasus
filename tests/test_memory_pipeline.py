"""The memory layer's input, which for most of this build did not exist.

`harvest` folds a completed task's `decision` rows into durable memory, and is
correctly called from the completion path. But **nothing ever wrote a decision
row**: `RunRecorder.decision` had no callers and no adapter emitted one, so the
table was always empty, so harvest always produced nothing, so memory could never
accumulate. A complete, tested, wired subsystem with no input.

These tests cover the chain end to end, because the failure was that no single
piece was broken - only the join between them.
"""

from __future__ import annotations

import pytest

from pegasus.db.store import Store
from pegasus.enums import BlockKind, MemoryKind, MessageRole, ScopeMode, TaskState
from pegasus.memory import harvest, relevant_to_thread
from pegasus.models import ContentBlock
from pegasus.prompt import build_conversation_prompt


def decide(store: Store, task, statement: str, why: str = "", run_id: int | None = None):
    """What `pegasus task decide` writes."""
    store.conn.execute(
        """INSERT INTO decision (task_id, run_id, statement, rationale, created_at)
           VALUES (?, ?, ?, ?, datetime('now'))""",
        (task.id, run_id, statement, why),
    )
    store.conn.commit()


def test_a_decision_recorded_during_a_run_survives_it(store, project):
    """The `decision` table is task-scoped, not run-scoped, precisely so a
    settled choice outlives the attempt that made it."""
    task = store.create_task(project.id, "work")
    decide(store, task, "used a cursor, not an offset", "the table is 40M rows")

    decisions = store.list_decisions(task.id)

    assert [d.statement for d in decisions] == ["used a cursor, not an offset"]
    assert decisions[0].rationale == "the table is 40M rows"


def test_nothing_becomes_memory_until_the_task_is_verified(store, project):
    """§12.2: an agent mid-run is an unreliable narrator about its own work, so
    its reasoning is held until the checks have passed."""
    task = store.create_task(project.id, "work")
    decide(store, task, "chose approach A", "because B deadlocks")

    assert harvest(store, project, task) == []
    assert store.list_memory(project.id) == []


def test_completion_turns_decisions_into_memory(store, project):
    """The join that was missing. A decision recorded live, a task that passed
    its checks, and durable memory on the other side."""
    task = store.create_task(project.id, "work")
    decide(store, task, "chose approach A", "because B deadlocks under load")
    for target in (
        TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING,
        TaskState.CHECKPOINTED, TaskState.VERIFYING, TaskState.REVIEWING,
        TaskState.COMPLETED,
    ):
        store.set_task_state(task.id, target)
    task = store.get_task_by_id(task.id)

    written = harvest(store, project, task)

    assert [m.statement for m in written] == ["chose approach A"]
    assert written[0].detail == "because B deadlocks under load"
    assert written[0].kind is MemoryKind.DECISION
    # Provenance: a reader can go and check.
    assert written[0].source_task_id == task.id


def test_harvesting_twice_does_not_duplicate(store, project):
    """Completion can be reached more than once - a reopened task that completes
    again, a retried integration. The same reasoning must not accumulate."""
    task = store.create_task(project.id, "work")
    decide(store, task, "chose approach A", "because B deadlocks")
    for target in (
        TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING,
        TaskState.CHECKPOINTED, TaskState.VERIFYING, TaskState.REVIEWING,
        TaskState.COMPLETED,
    ):
        store.set_task_state(task.id, target)
    task = store.get_task_by_id(task.id)

    harvest(store, project, task)
    second = harvest(store, project, task)

    assert second == []
    assert len(store.list_memory(project.id)) == 1


def test_duplicate_decision_rows_harvest_into_one_memory(store, project):
    """Databases written before the `task decide` fix hold every in-run decision
    twice. Harvest's dedupe set was built once before the loop, so both copies
    became memory - and both then reached every context packet."""
    task = store.create_task(project.id, "work")
    decide(store, task, "chose approach A", "because B deadlocks")
    decide(store, task, "chose approach A", "because B deadlocks")
    for target in (
        TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING,
        TaskState.CHECKPOINTED, TaskState.VERIFYING, TaskState.REVIEWING,
        TaskState.COMPLETED,
    ):
        store.set_task_state(task.id, target)
    task = store.get_task_by_id(task.id)

    written = harvest(store, project, task)

    assert [m.statement for m in written] == ["chose approach A"]
    assert len(store.list_memory(project.id)) == 1


def test_harvested_memory_reaches_a_later_conversation(store, project):
    """The whole point, end to end: what one task learned is what the next
    conversation is told - without anybody carrying it by hand."""
    task = store.create_task(project.id, "auth work", scope=[("auth.py", ScopeMode.WRITE)])
    decide(
        store, task,
        "session tokens go in the header",
        "cookies were rejected by the compliance review",
    )
    for target in (
        TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING,
        TaskState.CHECKPOINTED, TaskState.VERIFYING, TaskState.REVIEWING,
        TaskState.COMPLETED,
    ):
        store.set_task_state(task.id, target)
    harvest(store, project, store.get_task_by_id(task.id))

    thread = store.create_thread(project.id)
    store.append_message(
        thread.id,
        MessageRole.USER,
        [ContentBlock(kind=BlockKind.TEXT, text="where should session tokens live?")],
    )

    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert "session tokens go in the header" in packet
    assert "compliance review" in packet


def test_reopening_a_task_revokes_what_it_taught(store, project):
    """If the work is no longer in the repository, the reasoning behind it is no
    longer a fact about the project - and a revoked entry never reaches a model
    again, though it stays visible as provenance."""
    from pegasus.memory import revoke_for_task

    task = store.create_task(project.id, "work")
    decide(store, task, "chose approach A", "because B deadlocks")
    for target in (
        TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING,
        TaskState.CHECKPOINTED, TaskState.VERIFYING, TaskState.REVIEWING,
        TaskState.COMPLETED,
    ):
        store.set_task_state(task.id, target)
    task = store.get_task_by_id(task.id)
    harvest(store, project, task)

    store.set_task_state(task.id, TaskState.REOPENED)
    revoke_for_task(store, store.get_task_by_id(task.id), "reopened")

    thread = store.create_thread(project.id)
    store.append_message(
        thread.id, MessageRole.USER,
        [ContentBlock(kind=BlockKind.TEXT, text="what about approach A")],
    )

    assert relevant_to_thread(store, project, store.thread(thread.id)) == []
    # ...but it is still on the record, with a reason.
    everything = store.list_memory(project.id, include_invalidated=True)
    assert len(everything) == 1
    assert everything[0].invalidated_reason == "reopened"


# ---------------------------------------------------------------------------
# The agent has to be told the command exists
# ---------------------------------------------------------------------------


def test_the_task_prompt_tells_the_agent_how_to_record_a_decision(
    store, project, agent, pegasus_home
):
    """A capture mechanism nobody is told about captures nothing. This is why
    the table was empty for the whole build - not because recording was hard,
    but because no prompt ever mentioned it."""
    from pegasus.prompt import build_task_prompt
    from pegasus.worktree import WorktreeManager

    task = store.create_task(project.id, "work", scope=[("src/**", ScopeMode.WRITE)])
    workspace = WorktreeManager(store, project).acquire(task, install=False).workspace

    packet = build_task_prompt(store, task, workspace, project=project)

    assert "pegasus task decide" in packet
    assert "--why" in packet
    # And says why it matters, not just how.
    assert "reasoning" in packet.lower()
