"""The run event log: capture while the agent works.

There is a trap in asking an agent to produce its own handoff at the end of a run.
The request arrives exactly when the agent is least able to answer it - out of
quota, mid-edit, possibly mid-thought - and agents are unreliable narrators of
their own work anyway. Consider where a task's state actually lives (README
section 19.1):

    files on disk                 the worktree                perfect
    change history                commits on the branch       perfect
    what was tried and rejected   nowhere by default          LOST
    why this approach was taken   nowhere by default          LOST

The first two rows are free. The last two are the entire value of a handoff, and
they exist only if something writes them down *as they happen*. That is this
module. A checkpoint (build step 10) is then a fold over events that already
exist, which is what lets it survive an agent that dies without warning.

`RunRecorder` is deliberately the only way runs record anything, so an adapter
cannot half-implement capture: every adapter calls the same methods, and what a
resuming agent gets does not depend on which agent it is resuming.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .db.store import Store
from .enums import EventKind, StopIntent
from .models import Event, Run


class RunRecorder:
    """Append-only capture for one run.

    Every method is fire-and-forget by design: recording must never be the reason a
    run fails, and a lost event is worth less than a crashed agent.
    """

    def __init__(self, store: Store, run: Run | int) -> None:
        self.store = store
        self.run_id = run if isinstance(run, int) else run.id

    # ---- what the agent did ----------------------------------------------

    def prompt_sent(self, summary: str, tokens: int | None = None) -> Event:
        """The instruction given, not the whole conversation. Conversation history
        is explicitly not the project's memory (Decision 4)."""
        return self._append(EventKind.PROMPT_SENT, {"summary": summary, "tokens": tokens})

    def file_read(self, path: str) -> Event:
        return self._append(EventKind.FILE_READ, {"path": path})

    def file_edited(
        self,
        path: str,
        insertions: int = 0,
        deletions: int = 0,
        summary: str | None = None,
    ) -> Event:
        return self._append(
            EventKind.FILE_EDITED,
            {"path": path, "insertions": insertions, "deletions": deletions, "summary": summary},
        )

    def command_run(
        self,
        command: str,
        exit_code: int,
        seconds: float | None = None,
        output_tail: str = "",
    ) -> Event:
        return self._append(
            EventKind.COMMAND_RUN,
            {
                "command": command,
                "exit_code": exit_code,
                "seconds": seconds,
                # Bounded: the log is read into a context packet later, and an
                # unbounded command dump is the whole-repo problem in miniature.
                "output_tail": output_tail[-2000:],
            },
        )

    def test_run(
        self,
        command: str,
        passed: bool,
        failing: Iterable[str] = (),
        seconds: float | None = None,
    ) -> Event:
        return self._append(
            EventKind.TEST_RUN,
            {
                "command": command,
                "passed": passed,
                "failing": list(failing),
                "seconds": seconds,
            },
        )

    def commit(self, sha: str, subject: str = "") -> Event:
        return self._append(EventKind.COMMIT, {"sha": sha, "subject": subject})

    # ---- the two rows that are otherwise lost ----------------------------

    def decision(
        self,
        statement: str,
        rationale: str = "",
        rejected: Iterable[str] = (),
    ) -> Event:
        """A choice and its reasoning, including what was considered and rejected.

        Written to the durable `decision` table as well as the log: the log belongs
        to one run, but the reasoning has to outlive it or the next agent
        re-litigates a question that was already settled.
        """
        run = self.store.get_run(self.run_id)
        self.store.conn.execute(
            """INSERT INTO decision (task_id, run_id, statement, rationale, created_at)
               VALUES (?, ?, ?, ?, datetime('now'))""",
            (run.task_id, self.run_id, statement, rationale),
        )
        return self._append(
            EventKind.DECISION,
            {"statement": statement, "rationale": rationale, "rejected": list(rejected)},
        )

    def blocker(self, description: str, needs_human: bool = False) -> Event:
        """Something the agent could not get past. A resuming agent must not spend
        its orientation budget rediscovering this."""
        return self._append(
            EventKind.BLOCKER, {"description": description, "needs_human": needs_human}
        )

    def result(self, markdown: str) -> Event:
        """The agent's final answer - for a report or review task, the deliverable.

        Kept on the run rather than in this log's payload: the log is pushed to
        every live view, and a report can be long. The event marks where in the
        story it arrived.
        """
        truncated = self.store.record_run_output(self.run_id, markdown)
        return self._append(
            EventKind.RESULT, {"chars": len(markdown), "truncated": truncated}
        )

    # ---- liveness and cost ------------------------------------------------

    def stopped(self, intent: StopIntent, by: str | None = None) -> Event:
        """Record that a person stopped this run, and which way.

        Written to the log rather than only to the run row so the reason survives
        into the checkpoint fold and into Activity. A run that simply ends tells
        the next reader nothing about who ended it or why, and "the agent stopped"
        is exactly the sentence this product exists not to leave unexplained.
        """
        kind = (
            EventKind.TASK_PAUSED
            if intent is StopIntent.PAUSE
            else EventKind.RUN_ENDED
        )
        return self._append(
            kind,
            {"intent": intent.value, "by": by or "a person", "reason": f"{intent.value} requested"},
        )

    def resumed(self, agent: str | None = None, from_checkpoint: int | None = None) -> Event:
        """Record that a person resumed this task onto a new run.

        Deliberately says *from checkpoint*: this is attempt N+1 reading what
        attempt N left behind, not the previous agent's session waking up. No
        conversation crosses runs, and the log should not imply one did.
        """
        return self._append(
            EventKind.TASK_RESUMED,
            {"agent": agent or "", "resumed_from_checkpoint": from_checkpoint},
        )

    def heartbeat(self) -> None:
        """Liveness for startup reconciliation. Without a heartbeat and a pid,
        whether a run is alive is unknowable (README section 18.2)."""
        self.store.heartbeat(self.run_id)

    def usage(
        self, input_tokens: int = 0, output_tokens: int = 0, cost: float = 0.0
    ) -> Run:
        """Record consumption against the run. Logged *and* accumulated: the event
        is the history, the run counters are what budgets are checked against."""
        self._append(
            EventKind.TOKEN_USAGE,
            {"input_tokens": input_tokens, "output_tokens": output_tokens, "cost": cost},
        )
        return self.store.record_usage(self.run_id, input_tokens, output_tokens, cost)

    # ---- internals --------------------------------------------------------

    def _append(self, kind: EventKind, payload: dict[str, Any]) -> Event:
        return self.store.append_event(self.run_id, kind, payload)


@dataclass
class LogSummary:
    """What a run's log says, without interpreting it.

    This is the raw material the checkpoint fold consumes at build step 10. It
    counts and collects; it does not decide what the run accomplished.
    """

    events: int
    files_edited: list[str]
    files_read: list[str]
    commits: list[str]
    decisions: list[dict[str, Any]]
    blockers: list[dict[str, Any]]
    tests: list[dict[str, Any]]
    denials: list[dict[str, Any]]
    last_seq: int


def read_log(store: Store, run_id: int, from_seq: int = 1, to_seq: int | None = None) -> LogSummary:
    """Collect a run's log. Ordered, so a fold can replay it deterministically."""
    events = store.list_events(run_id, from_seq, to_seq)

    files_edited: list[str] = []
    files_read: list[str] = []
    commits: list[str] = []
    decisions: list[dict[str, Any]] = []
    blockers: list[dict[str, Any]] = []
    tests: list[dict[str, Any]] = []
    denials: list[dict[str, Any]] = []

    for event in events:
        payload = event.payload
        match event.kind:
            case EventKind.FILE_EDITED.value:
                path = payload.get("path")
                if path and path not in files_edited:
                    files_edited.append(path)
            case EventKind.FILE_READ.value:
                path = payload.get("path")
                if path and path not in files_read:
                    files_read.append(path)
            case EventKind.COMMIT.value:
                commits.append(payload.get("sha", ""))
            case EventKind.DECISION.value:
                decisions.append(payload)
            case EventKind.BLOCKER.value:
                blockers.append(payload)
            case EventKind.TEST_RUN.value:
                tests.append(payload)
            case EventKind.SCOPE_DENIED.value:
                denials.append(payload)

    return LogSummary(
        events=len(events),
        files_edited=files_edited,
        files_read=files_read,
        commits=commits,
        decisions=decisions,
        blockers=blockers,
        tests=tests,
        denials=denials,
        last_seq=events[-1].seq if events else (from_seq - 1),
    )
