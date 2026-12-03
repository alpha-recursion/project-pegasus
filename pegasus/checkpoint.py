"""Checkpoints: a fold over the event log, never a summary from a dying agent.

The trap this avoids is named in README section 19.1. Asking an agent to describe
what it did arrives exactly when it is least able to answer - out of quota,
killed, mid-edit - and agents are unreliable narrators of their own work anyway.
So a checkpoint is computed from two sources that are already true:

    the run's event log   what was tried, decided, blocked   (events.read_log)
    the repository        what actually changed              (gitutil.capture_state)

Neither needs the agent to still be alive, which is the whole point: an agent
killed without warning still leaves a resumable task behind.

The fold collects; it does not interpret. `done` is what was observed to happen
and `undone` is what was observed to be in the way. A richer "what remains of the
objective" needs a planner that knows the objective's structure, which is build
step 19 - inventing it here would mean writing down a guess and calling it state.

Two things a checkpoint must never become:

  * **A copy of the conversation.** The log's `PROMPT_SENT` events are not read
    here and nothing carries an agent's prose. What survives is what a different
    agent can act on: paths, commits, decisions, blockers, and Git.
  * **Unbounded.** A run that touched four hundred files must not produce a
    checkpoint that cannot fit in the next agent's context - that would recreate,
    one layer down, the whole-repository problem the design exists to avoid. Every
    list is capped and says how much it dropped.

`capture()` is the reliable entry point. `fold()` writes a checkpoint for a run
you already have; `capture()` first works out whether the agent behind that run is
gone and closes the run if it is, so "the process died and nobody told the
database" ends as a resumable task rather than a row that claims to be running
forever.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import gitutil, scope
from .db.store import Store
from .enums import OPEN_RUN_STATES, ExitClass
from .events import LogSummary, read_log
from .models import Checkpoint, Run, Task, Verification

#: How many entries of any one list a checkpoint keeps. Past this the next agent
#: is not being informed, it is being buried - and the overflow is reported as a
#: count so the truncation is visible rather than silent.
MAX_ITEMS = 50

#: Silence, in seconds, after which the process behind an open run is presumed
#: gone. The runner beats every second while it lives, so a minute of nothing
#: means whatever was beating has stopped.
#:
#: Deliberately the heartbeat rather than the pid: pids are reused, probing one
#: portably is awkward, and `os.kill(pid, 0)` is not a liveness check on Windows -
#: it terminates the process. The heartbeat is a fact this system wrote itself.
STALE_HEARTBEAT_SECONDS = 60


class CheckpointError(Exception):
    pass


@dataclass
class CheckpointResult:
    """A checkpoint, and what had to be repaired to write it."""

    checkpoint: Checkpoint
    run: Run
    closed_abandoned_run: bool = False


def _cap(items: list[str], label: str) -> list[str]:
    """Keep the first `MAX_ITEMS` and say what was dropped."""
    if len(items) <= MAX_ITEMS:
        return items
    return [*items[:MAX_ITEMS], f"... and {len(items) - MAX_ITEMS} more {label}"]


def agent_is_gone(run: Run, now: datetime | None = None) -> bool:
    """Whether the process behind an open run has stopped without saying so.

    A closed run is never "gone" in this sense - it ended, and its ending was
    recorded. This asks only about a run the database still believes is live.
    """
    if run.state not in OPEN_RUN_STATES:
        return False
    if not run.heartbeat_at:
        return True
    try:
        beat = datetime.fromisoformat(run.heartbeat_at)
    except ValueError:
        return True
    now = now or datetime.now().astimezone()
    if beat.tzinfo is None:
        beat = beat.replace(tzinfo=now.tzinfo)
    return (now - beat).total_seconds() > STALE_HEARTBEAT_SECONDS


def _from_seq(store: Store, task: Task, run: Run) -> int:
    """Where this checkpoint's window starts.

    Event sequence numbers are per run, so a checkpoint continues the previous one
    only when both belong to the same run. Run N+1 starts its own window at 1
    rather than at run N's offset, which would silently fold an empty range.
    """
    previous = store.latest_checkpoint(task.id)
    if previous is not None and previous.run_id == run.id:
        return previous.to_seq + 1
    return 1


def _summarize(log: LogSummary, git_state: dict[str, Any], run: Run) -> str:
    """One line a human can read in a task list, built from counts, not prose."""
    diff = git_state.get("diff") or {}
    parts = [
        f"run #{run.attempt} ended {run.exit_class or 'in progress'}",
        f"{len(log.files_edited)} file(s) edited",
    ]
    if diff.get("files"):
        parts.append(f"{len(diff['files'])} changed in git")
    if log.commits:
        parts.append(f"{len(log.commits)} commit(s)")
    if log.blockers:
        parts.append(f"{len(log.blockers)} blocker(s)")
    if log.denials:
        parts.append(f"{len(log.denials)} scope denial(s)")
    return "; ".join(parts)


def _done(log: LogSummary) -> list[str]:
    """What was observed to have happened, most durable evidence first."""
    done: list[str] = []
    for commit in log.commits:
        done.append(f"committed {commit[:12]}")
    for decision in log.decisions:
        statement = decision.get("statement")
        if statement:
            done.append(f"decided: {statement}")
    for test in log.tests:
        if test.get("passed"):
            done.append(f"passed: {test.get('command', 'tests')}")
    for path in log.files_edited:
        done.append(f"edited {path}")
    return done


def _undone(log: LogSummary) -> list[str]:
    """What was observed to be in the way. A resuming agent must not spend its
    orientation budget rediscovering any of this."""
    undone: list[str] = []
    for blocker in log.blockers:
        description = blocker.get("description")
        if description:
            undone.append(description)
    for test in log.tests:
        if not test.get("passed"):
            undone.append(f"failing: {test.get('command', 'tests')}")
    for denial in log.denials:
        path = denial.get("path")
        if path:
            undone.append(f"denied out of scope: {path}")
    return undone


def verification_state(verification: Verification) -> dict[str, Any]:
    """One judgement, in the shape a checkpoint stores and a prompt reads.

    Shared so that a task with no checkpoint - one adopted from a conversation,
    or one that failed before any run folded - tells its next agent what failed
    in exactly the words a resumed task would.
    """
    return {
        "id": verification.id,
        "passed": verification.passed,
        "newly_failing": verification.newly_failing,
        "still_failing": verification.still_failing,
        "compared_to_baseline": verification.baseline_id is not None,
    }


def _test_state(log: LogSummary, verification: Verification | None) -> dict[str, Any]:
    """What is known about the checks, from the run and from the last judgement."""
    state: dict[str, Any] = {"runs": log.tests}
    if verification is not None:
        state["verification"] = verification_state(verification)
    return state


def fold(
    store: Store,
    task: Task,
    run: Run,
    phase: str | None = None,
    workspace_path: Path | str | None = None,
) -> Checkpoint:
    """Write a checkpoint for `run` covering everything not already checkpointed.

    Safe to call after any ending, including one nobody asked for: everything it
    reads is already durable.
    """
    from_seq = _from_seq(store, task, run)
    log = read_log(store, run.id, from_seq=from_seq)

    if workspace_path is None:
        workspace = store.workspace_for_task(task.id)
        workspace_path = workspace.path if workspace else None

    git_state: dict[str, Any] = {}
    if workspace_path and Path(workspace_path).exists():
        try:
            git_state = gitutil.capture_state(workspace_path, task.base_commit)
        except gitutil.GitError as exc:
            # A checkpoint that loses the git half is still worth far more than no
            # checkpoint, so this degrades rather than raising.
            git_state = {"error": str(exc)}

    diff = git_state.get("diff") or {}
    # `diff["files"]` carries a dict per file; a checkpoint stores the paths, which
    # is what a resuming agent and the merge router both actually read.
    #
    # The two sources describe the same files differently: git reports
    # repo-relative POSIX paths, while a tool event reports whatever the agent
    # said - usually an absolute native path. Deduplicating those raw strings
    # compares `src/x.py` against `C:\workspace\T-001\src\x.py` and keeps both, so
    # a checkpoint listed one file twice and the next agent was told there were
    # two. Normalizing against the workspace root first is what makes them the
    # same string; a path genuinely outside the worktree does not normalize to a
    # relative one and correctly stays distinct.
    files_changed: list[str] = []
    seen: set[str] = set()
    for path in [f["path"] for f in (diff.get("files") or []) if f.get("path")] + list(
        log.files_edited
    ):
        canonical = scope.normalize(path, workspace_path)
        if canonical and canonical not in seen:
            seen.add(canonical)
            files_changed.append(canonical)

    return store.write_checkpoint(
        task.id,
        run.id,
        from_seq=from_seq,
        to_seq=max(log.last_seq, store.max_event_seq(run.id)),
        phase=phase or (run.exit_class or None),
        summary=_summarize(log, git_state, run),
        done=_cap(_done(log), "done"),
        undone=_cap(_undone(log), "open"),
        files_changed=_cap(files_changed, "files"),
        blockers=_cap([b.get("description", "") for b in log.blockers], "blockers"),
        git_state=git_state,
        test_state=_test_state(log, store.latest_verification(task.id)),
        # What this task has already taught the project. Produced-by, not
        # consulted-by: which entries an agent actually read is not recorded
        # anywhere, and a guess would be provenance that is not true.
        memory_refs=[m.id for m in store.memory_from_task(task.id, include_invalidated=False)],
    )


def capture(store: Store, task: Task, phase: str | None = None) -> CheckpointResult:
    """Checkpoint a task's latest run, repairing the run row if its agent is gone.

    This is what should be called when an agent stopped and nothing tidied up
    after it - by the CLI, and later by startup reconciliation. A run left open
    with no process behind it is closed as a crash first, which routes the task to
    INTERRUPTED and therefore makes it resumable; folding without closing would
    leave a checkpoint attached to a run that still claims to be running.

    A run whose agent is still beating is folded but *not* closed: a checkpoint is
    a window over the log, windows do not overlap, and the runner will fold the
    rest when it finishes.
    """
    run = store.latest_run(task.id)
    if run is None:
        raise CheckpointError(f"{task.ref} has no runs to checkpoint")

    closed = False
    if agent_is_gone(run):
        run = store.finish_run(
            run.id,
            ExitClass.CRASH,
            "agent stopped without closing its run; checkpointed from the log",
        )
        closed = True

    # Re-read: closing the run above routed the task, and the checkpoint's phase
    # should describe where the task actually is now.
    task = store.get_task_by_id(task.id)
    written = fold(store, task, run, phase=phase)
    return CheckpointResult(checkpoint=written, run=run, closed_abandoned_run=closed)
