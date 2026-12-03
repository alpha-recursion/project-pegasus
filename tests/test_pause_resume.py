"""Pause and resume: a stop somebody chose, and the work surviving it.

The claim under test is narrow and load-bearing: **a deliberate stop is not a
fault.** Everything here follows from that one sentence, and each of the places it
could quietly stop being true has a test:

  * `PAUSED` is its own state, so the four things that react to a stop -
    the breaker, the scheduler, reconciliation and the attention queue - can each
    react differently to "somebody paused this" than to "this crashed";
  * pausing goes through the run's own supervision loop, so no process is killed
    by whoever happened to receive the HTTP request;
  * the work is committed and checkpointed on the way out, because a pause that
    loses the last four minutes is not a pause;
  * resuming is `continue`, not a second engine - and what the next run receives
    is the checkpoint, never a conversation, because no conversation is stored.

Written to state the rule rather than to match the implementation. Several of
these would still pass if `PAUSED` were an alias for `CANCELLED`; the ones that
would not are the point.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from pegasus.adapters import AgentRunner, Capabilities, ClaudeCodeAdapter
from pegasus.db.store import Store
from pegasus.enums import (
    DELIBERATE_EXITS,
    LIVE_TASK_STATES,
    RESUMABLE_TASK_STATES,
    TERMINAL_TASK_STATES,
    ExitClass,
    RunState,
    ScopeMode,
    StopIntent,
    TaskState,
)
from pegasus.lifecycle import can_transition
from pegasus.pipeline import PipelineError, TaskPipeline
from pegasus.reconcile import reconcile
from pegasus.scheduler import EXPLAINED, SCHEDULABLE, Scheduler
from pegasus.verify import VerificationRunner

FAKE = str(Path(__file__).with_name("fake_agent.py"))

#: Generous: the loop wakes every second, then the tree gets its grace period.
#: A tighter bound would make this test fail for being slow rather than wrong.
STOP_TIMEOUT = 40.0


class FakeAgentAdapter(ClaudeCodeAdapter):
    """Claude Code's real parsing and classification, pointed at the fake binary."""

    key = "fake_agent"
    display_name = "Fake Agent"

    def __init__(self, script: str = "work_then_hang") -> None:
        super().__init__(
            Capabilities(
                executable=sys.executable,
                version="0.0.1-fake",
                flags={"print": "--print", "output_format": "--output-format"},
                non_interactive=True,
                stream_json=True,
                permission_hook=True,
                reports_usage=True,
            )
        )
        self.script = script

    def build_command(self, ctx):
        return [sys.executable, FAKE, "--script", self.script, ctx.prompt]


@pytest.fixture
def pipeline(store, checked_project, pegasus_home):
    return TaskPipeline(store, checked_project)


@pytest.fixture
def baselined(store, checked_project, pipeline):
    return VerificationRunner(store, checked_project).capture_baseline()


def make_task(store, project, title="reports", scope=(("src/**", ScopeMode.WRITE),), **kwargs):
    return store.create_task(project.id, title, scope=list(scope), **kwargs)


def start_run_in_background(store, project, task, agent, script="work_then_hang"):
    """Launch a real run with its own database connection, and wait for RUNNING.

    The supervising thread opens its **own** `Store` on the same file, because
    SQLite connections are thread-bound - and because that is what production
    actually looks like: `Scheduler.execute` launches a separate `pegasus run`
    process per slot, each with its own connection.

    That makes this harness prove the thing worth proving. The pause request is
    written through one connection and observed through another, with nothing
    shared between them but the database. No in-process bus, no handle, no signal
    - which is why it works the same whether the far end is a thread, a
    subprocess, or a process started from somebody else's terminal.

    It drives `TaskPipeline.advance`, not `AgentRunner.run`, because that is what
    a worker actually runs. The difference matters here: capture and the
    checkpoint fold belong to the pipeline, so a harness that called the runner
    alone would show a pause that stopped the agent and saved nothing, and would
    have called that a pass.
    """
    outcome: dict[str, object] = {}

    def drive() -> None:
        worker = Store.open(store.path)
        try:
            worker_project = worker.get_project(project.name)
            worker_task = worker.get_task_by_id(task.id)
            worker_agent = worker.get_agent(agent.name)
            worker_pipeline = TaskPipeline(worker, worker_project)
            outcome["result"] = worker_pipeline.advance(
                worker_task,
                FakeAgentAdapter(script),
                worker_agent,
                prompt="do the work",
            )
        except Exception as exc:  # surfaced by the wait loop timing out
            outcome["error"] = exc
        finally:
            worker.close()

    thread = threading.Thread(target=drive, daemon=True)
    thread.start()

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if "error" in outcome:
            raise AssertionError(f"the run failed to start: {outcome['error']!r}")
        run = store.latest_run(task.id)
        if run is not None and run.state is RunState.RUNNING and run.pid:
            return thread, outcome
        time.sleep(0.05)
    raise AssertionError("the run never reached RUNNING")


def wait_for_state(store, task_id: int, *states: TaskState, timeout: float = STOP_TIMEOUT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = store.get_task_by_id(task_id)
        if task.state in states:
            return task
        time.sleep(0.1)
    raise AssertionError(
        f"task stayed {store.get_task_by_id(task_id).state.value}, "
        f"expected one of {[s.value for s in states]}"
    )


# --- the state itself ------------------------------------------------------


def test_paused_is_resumable_but_neither_terminal_nor_live():
    """The four memberships that make PAUSED behave differently from a crash.

    Each one is load-bearing somewhere else in this file: terminal would make
    reconciliation skip it, live would make reconciliation rewrite it, and not
    being resumable would make `continue` refuse it.
    """
    assert TaskState.PAUSED in RESUMABLE_TASK_STATES
    assert TaskState.PAUSED not in TERMINAL_TASK_STATES
    assert TaskState.PAUSED not in LIVE_TASK_STATES


def test_the_transitions_pause_needs_and_the_ones_it_must_not_have():
    assert can_transition(TaskState.RUNNING, TaskState.PAUSED)
    assert can_transition(TaskState.ASSIGNED, TaskState.PAUSED)
    assert can_transition(TaskState.PAUSED, TaskState.READY)
    assert can_transition(TaskState.PAUSED, TaskState.CANCELLED)
    # Resuming goes through READY so the ordinary path carries it the rest of the
    # way. A direct jump would be a second entrance to RUNNING.
    assert not can_transition(TaskState.PAUSED, TaskState.RUNNING)
    # And a paused task is not a finished one.
    assert not can_transition(TaskState.PAUSED, TaskState.COMPLETED)


def test_reopen_is_legal_from_both_settled_states():
    assert can_transition(TaskState.CANCELLED, TaskState.REOPENED)
    assert can_transition(TaskState.COMPLETED, TaskState.REOPENED)


# --- pausing a live run ----------------------------------------------------


def test_pausing_a_running_task_stops_it_and_keeps_the_work(
    store, checked_project, agent, pipeline, baselined
):
    """RUNNING -> PAUSED, with the commit and the checkpoint that make it a pause.

    The agent here never stops on its own. What ends the run is the request, seen
    by the run's own loop - and what makes it a *pause* rather than a kill is what
    is on the branch afterwards.
    """
    task = make_task(store, checked_project)
    task = pipeline.prepare(task)
    thread, outcome = start_run_in_background(store, checked_project, task, agent)

    result = pipeline.request_stop(task, StopIntent.PAUSE, requested_by="a person")
    assert result.accepted
    assert not result.immediate, "a live run must wind down, not be switched off"

    task = wait_for_state(store, task.id, TaskState.PAUSED)
    thread.join(timeout=10)

    run = store.latest_run(task.id)
    assert run.state is RunState.FINISHED
    assert run.exit_class is ExitClass.PAUSED, "a pause must not be classified as a crash"

    # The request has been carried out and must not survive to stop the next run.
    assert store.stop_request(task.id) is None

    # The work exists somewhere other than one directory on one machine.
    capture = pipeline.capture_changes(task, run, agent)
    checkpoint = store.latest_checkpoint(task.id)
    assert checkpoint is not None
    assert capture.commit or checkpoint.files_changed, "a pause that saves nothing is a kill"


def test_a_paused_run_is_not_reported_as_cancelled_or_interrupted(
    store, checked_project, agent, pipeline, baselined
):
    """The distinction the whole feature rests on.

    Both adapters read a signal-terminated process as CANCELLED, so routing a
    pause through `classify_exit` would silently turn every pause into an
    abandonment. This is the test that fails if anyone reconnects that wire.
    """
    task = make_task(store, checked_project)
    task = pipeline.prepare(task)
    thread, _ = start_run_in_background(store, checked_project, task, agent)

    pipeline.request_stop(task, StopIntent.PAUSE)
    task = wait_for_state(store, task.id, TaskState.PAUSED)
    thread.join(timeout=10)

    assert task.state is TaskState.PAUSED
    assert task.state is not TaskState.CANCELLED
    assert task.state is not TaskState.INTERRUPTED
    assert store.latest_run(task.id).exit_class is ExitClass.PAUSED


def test_cancelling_a_running_task_is_terminal_and_says_so(
    store, checked_project, agent, pipeline, baselined
):
    task = make_task(store, checked_project)
    task = pipeline.prepare(task)
    thread, _ = start_run_in_background(store, checked_project, task, agent)

    pipeline.request_stop(task, StopIntent.CANCEL, requested_by="a person")
    task = wait_for_state(store, task.id, TaskState.CANCELLED)
    thread.join(timeout=10)

    assert store.latest_run(task.id).exit_class is ExitClass.CANCELLED
    assert task.state in TERMINAL_TASK_STATES


# --- pausing before anything is running ------------------------------------


def test_pausing_an_assigned_task_with_no_run_takes_effect_immediately(
    store, checked_project, pipeline
):
    """ASSIGNED -> PAUSED, in the window where there is no loop to ask.

    A task is advanced to ASSIGNED before its run row exists. A pause asked for
    there has nothing to observe it, so it is applied directly - the alternative
    is a request that waits forever for a process that was never started.
    """
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    task = store.set_task_state(task.id, TaskState.ASSIGNED)

    result = pipeline.request_stop(task, StopIntent.PAUSE)

    assert result.accepted and result.immediate
    assert store.get_task_by_id(task.id).state is TaskState.PAUSED
    assert store.stop_request(task.id) is None


def test_pause_is_refused_on_a_task_that_is_not_running(store, checked_project, pipeline):
    """A completed task cannot be paused, and the refusal names the reason.

    The server is authoritative here on purpose: the UI disables the control, but
    correctness may not depend on that - a stale tab is a normal event.
    """
    task = make_task(store, checked_project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING,
                  TaskState.VERIFYING, TaskState.REVIEWING, TaskState.COMPLETED):
        store.set_task_state(task.id, state)
    task = store.get_task_by_id(task.id)

    with pytest.raises(PipelineError) as exc:
        pipeline.request_stop(task, StopIntent.PAUSE)
    assert "COMPLETED" in str(exc.value)
    assert store.get_task_by_id(task.id).state is TaskState.COMPLETED


# --- resuming --------------------------------------------------------------


def test_resume_moves_a_paused_task_back_through_ready(store, checked_project, pipeline):
    """PAUSED -> READY, and from there the ordinary path. No resume engine."""
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    task = store.set_task_state(task.id, TaskState.PAUSED)

    task = pipeline.resume(task)

    assert task.state is TaskState.READY
    assert can_transition(task.state, TaskState.ASSIGNED)


def test_resume_clears_a_stop_request_so_the_next_run_is_not_stopped_by_it(
    store, checked_project, pipeline
):
    """Changing your mind has to actually change the record.

    A request left behind would be read by the next run's first beat, which would
    stop instantly - the task would look like it refused to resume.
    """
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    task = store.set_task_state(task.id, TaskState.PAUSED)
    store.request_stop(task.id, StopIntent.PAUSE, "a person")

    pipeline.resume(store.get_task_by_id(task.id))

    assert store.stop_request(task.id) is None


def test_resume_refuses_anything_that_is_not_paused(store, checked_project, pipeline):
    task = make_task(store, checked_project)
    with pytest.raises(PipelineError):
        pipeline.resume(task)


def test_a_resumed_run_is_handed_the_checkpoint_and_never_a_conversation(
    store, checked_project, agent, pipeline, baselined
):
    """What continuity actually is here.

    Attempt N+1 receives what attempt N *did* - files, blockers, Git - because
    that is what a fold over the event log can produce. It receives no prompt and
    no transcript, because `read_log` has no case for PROMPT_SENT and so nothing
    is stored that could leak forward. This is resume-from-checkpoint.
    """
    from pegasus.prompt import build_task_prompt

    task = make_task(store, checked_project)
    task = pipeline.prepare(task)
    thread, _ = start_run_in_background(store, checked_project, task, agent)
    pipeline.request_stop(task, StopIntent.PAUSE)
    task = wait_for_state(store, task.id, TaskState.PAUSED)
    thread.join(timeout=10)
    pipeline.capture_changes(task, store.latest_run(task.id), agent)

    task = pipeline.resume(store.get_task_by_id(task.id))
    checkpoint = store.latest_checkpoint(task.id)
    workspace = store.workspace_for_task(task.id)
    prompt = build_task_prompt(store, task, workspace, checkpoint)

    assert "Previous work on this task" in prompt
    assert "do the work" not in prompt, "the earlier prompt must not reach the next run"


# --- the four things that react to a stop ----------------------------------


def test_a_paused_exit_does_not_count_toward_the_breaker(store, checked_project, agent):
    """Mandatory. Pausing three tasks must not halt scheduling for everyone.

    The breaker exists to catch a systemic fault no agent can fix. A person using
    the product is not that, and a breaker that cannot tell the difference stops
    the whole project for the wrong reason.
    """
    assert ExitClass.PAUSED in DELIBERATE_EXITS

    for _ in range(3):
        task = make_task(store, checked_project, title=f"t{_}")
        run = store.start_run(task.id, agent.id)
        store.finish_run(run.id, ExitClass.PAUSED, "paused by a person")

    assert store.consecutive_failures(checked_project.id) == 0


def test_a_paused_task_is_never_scheduled_but_is_still_explained(
    store, checked_project, agent
):
    """A tick must not undo a decision a person made.

    And it must not pretend the task is absent either: "nothing started" with no
    reason is the failure that makes an orchestrator impossible to trust.
    """
    assert TaskState.PAUSED not in SCHEDULABLE
    assert TaskState.PAUSED in EXPLAINED

    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    store.set_task_state(task.id, TaskState.PAUSED)

    plan = Scheduler(store, checked_project).frontier()

    assert task.ref not in plan.refs, "a paused task must never start on its own"
    reasons = {ref: why for ref, why in ((t.ref, w) for t, w in plan.skipped)}
    assert "paused" in reasons.get(task.ref, "").lower()


def test_reconciliation_leaves_a_paused_task_completely_alone(
    store, checked_project, agent, pipeline
):
    """Survives a backend restart, a machine restart, and every tick after."""
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    run = store.start_run(task.id, agent.id)
    store.finish_run(run.id, ExitClass.PAUSED, "paused")
    assert store.get_task_by_id(task.id).state is TaskState.PAUSED

    for _ in range(3):  # as many restarts as you like
        reconcile(store, checked_project)

    assert store.get_task_by_id(task.id).state is TaskState.PAUSED


# --- recovery: the interruption case ---------------------------------------


def test_a_pause_interrupted_by_a_backend_crash_becomes_paused_not_interrupted(
    store, checked_project, agent
):
    """The critical recovery path.

    Pause requested -> the orchestrator dies before the run winds down -> restart.
    The durable request is what stops this being reported as a crash: without it,
    reconciliation would route the user's own deliberate act to INTERRUPTED and
    then tell them their task had stopped unexpectedly.
    """
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    store.set_task_state(task.id, TaskState.RUNNING)
    run = store.start_run(task.id, agent.id)
    store.mark_run_running(run.id, pid=999999)
    # An open run with a heartbeat old enough to be presumed gone: the wreckage a
    # crashed orchestrator leaves behind.
    store.conn.execute(
        "UPDATE run SET heartbeat_at = ? WHERE id = ?",
        ("2000-01-01T00:00:00+00:00", run.id),
    )
    store.request_stop(task.id, StopIntent.PAUSE, "a person")

    report = reconcile(store, checked_project)

    task = store.get_task_by_id(task.id)
    assert task.state is TaskState.PAUSED, "a pause interrupted mid-flight is still a pause"
    assert task.state is not TaskState.INTERRUPTED
    assert store.latest_run(task.id).exit_class is ExitClass.PAUSED
    assert store.stop_request(task.id) is None
    assert report.repairs


def test_a_crash_with_no_pending_request_is_still_interrupted(
    store, checked_project, agent
):
    """The guard on the test above: recovery must not relabel real crashes."""
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    store.set_task_state(task.id, TaskState.RUNNING)
    run = store.start_run(task.id, agent.id)
    store.mark_run_running(run.id, pid=999999)
    store.conn.execute(
        "UPDATE run SET heartbeat_at = ? WHERE id = ?",
        ("2000-01-01T00:00:00+00:00", run.id),
    )

    reconcile(store, checked_project)

    assert store.get_task_by_id(task.id).state is TaskState.INTERRUPTED
    assert store.latest_run(task.id).exit_class is ExitClass.CRASH


def test_a_pause_asked_for_before_the_run_started_survives_an_interruption(
    store, checked_project
):
    """ASSIGNED with a pending pause and no run at all - stopped, not stranded."""
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    store.request_stop(task.id, StopIntent.PAUSE, "a person")

    reconcile(store, checked_project)

    assert store.get_task_by_id(task.id).state is TaskState.PAUSED
    assert store.stop_request(task.id) is None


# --- races -----------------------------------------------------------------


def test_a_second_pause_request_reports_the_first_rather_than_stacking(
    store, checked_project, agent, pipeline, baselined
):
    task = make_task(store, checked_project)
    task = pipeline.prepare(task)
    thread, _ = start_run_in_background(store, checked_project, task, agent)

    first = pipeline.request_stop(task, StopIntent.PAUSE)
    second = pipeline.request_stop(store.get_task_by_id(task.id), StopIntent.PAUSE)

    assert first.accepted
    assert second.already_requested
    assert second.intent is StopIntent.PAUSE

    wait_for_state(store, task.id, TaskState.PAUSED)
    thread.join(timeout=10)
    # One stop, one run, one ending.
    assert len(store.list_runs(task.id)) == 1


def test_pause_and_cancel_racing_resolve_to_exactly_one_outcome(
    store, checked_project, agent, pipeline, baselined
):
    """One field, one winner.

    Two intents held separately would let a task be paused *and* cancelled, which
    is not a state the lifecycle has. The loser is told what actually won rather
    than being silently dropped.
    """
    task = make_task(store, checked_project)
    task = pipeline.prepare(task)
    thread, _ = start_run_in_background(store, checked_project, task, agent)

    pause = pipeline.request_stop(task, StopIntent.PAUSE)
    cancel = pipeline.request_stop(store.get_task_by_id(task.id), StopIntent.CANCEL)

    assert pause.accepted
    assert not cancel.accepted, "the second intent must not overwrite the first"
    assert cancel.intent is StopIntent.PAUSE, "the loser is told what won"

    task = wait_for_state(store, task.id, TaskState.PAUSED, TaskState.CANCELLED)
    thread.join(timeout=10)
    assert task.state is TaskState.PAUSED


def test_resuming_twice_is_refused_the_second_time(store, checked_project, pipeline):
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    task = store.set_task_state(task.id, TaskState.PAUSED)

    resumed = pipeline.resume(task)
    assert resumed.state is TaskState.READY

    with pytest.raises(PipelineError):
        pipeline.resume(store.get_task_by_id(task.id))


def test_cancelling_a_paused_task_is_allowed(store, checked_project, pipeline):
    """Abandoning work you had only meant to set down for a while."""
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    task = store.set_task_state(task.id, TaskState.PAUSED)

    result = pipeline.request_stop(task, StopIntent.CANCEL)

    assert result.accepted and result.immediate
    assert store.get_task_by_id(task.id).state is TaskState.CANCELLED


# --- reopen ----------------------------------------------------------------


def test_a_cancelled_task_can_be_reopened(store, checked_project, pipeline):
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.CANCELLED, force=True)

    task, _revoked = pipeline.reopen(store.get_task_by_id(task.id), reason="changed my mind")

    assert task.state is TaskState.REOPENED


def test_a_completed_task_can_be_reopened_and_its_memory_revoked(
    store, checked_project, pipeline
):
    """Reopening revokes what the task taught, because the work no longer stands.

    Revoked rather than deleted: a belief that turned out to be wrong is itself a
    fact, and deleting it would rewrite the provenance of every packet that
    carried it.
    """
    from pegasus import memory as memory_mod
    from pegasus.enums import MemoryKind

    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.COMPLETED, force=True)
    written = memory_mod.remember(
        store,
        checked_project,
        MemoryKind.DECISION,
        statement="totals are cached in the query layer",
        task=store.get_task_by_id(task.id),
    )

    task, revoked = pipeline.reopen(store.get_task_by_id(task.id), reason="regressed")

    assert task.state is TaskState.REOPENED
    assert [e.id for e in revoked] == [written.memory.id]
    assert store.get_memory(written.memory.id).invalidated_at is not None


def test_reopen_is_refused_on_a_task_that_is_still_running(store, checked_project, pipeline):
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    task = store.set_task_state(task.id, TaskState.RUNNING)

    with pytest.raises(PipelineError):
        pipeline.reopen(task)


def test_a_reopened_task_can_be_requeued_to_ready(store, checked_project, pipeline):
    """`reopen` deliberately stops at REOPENED (revoking what a task taught is a
    separate decision from deciding it should run again) - `requeue` is the second
    half, and without it REOPENED was a dead end no command could leave."""
    task = make_task(store, checked_project)
    store.set_task_state(task.id, TaskState.CANCELLED, force=True)
    task, _revoked = pipeline.reopen(store.get_task_by_id(task.id))

    task = pipeline.requeue(task)

    assert task.state is TaskState.READY


def test_requeue_leaves_a_reopened_task_blocked_if_its_dependency_is_unmet(
    store, checked_project, pipeline
):
    from pegasus.enums import EdgeKind

    blocker = make_task(store, checked_project, title="blocker")
    task = make_task(store, checked_project, title="dependent")
    store.add_edge(task.id, blocker.id, EdgeKind.DEPENDS_ON)
    store.set_task_state(task.id, TaskState.CANCELLED, force=True)
    task, _revoked = pipeline.reopen(store.get_task_by_id(task.id))

    task = pipeline.requeue(task)

    assert task.state is TaskState.BLOCKED


def test_requeue_is_refused_on_a_task_that_is_not_reopened(store, checked_project, pipeline):
    task = make_task(store, checked_project)

    with pytest.raises(PipelineError):
        pipeline.requeue(task)
