"""One task, end to end: the lifecycle the rest of the system exists to serve.

Everything here is composition. The pieces were built in steps 1-8 and are not
re-implemented: `WorktreeManager` provisions, `AgentRunner` drives the agent under
scope and budget, `RunRecorder` captures, `checkpoint.fold` folds, and
`VerificationRunner` judges. This module is the order they happen in, and the
decisions that connect them:

    prepare      the task reaches READY and holds a worktree
    execute      one agent attempt, under scope and budget
    capture      the agent's work becomes a commit on the task's branch
    verify       the project's own checks decide whether it worked
    checkpoint   what happened is written down, whatever happened
    review       risk decides whether a human has to look
    integrate    the change is merged and the checks are run again

Two rules shape all of it.

**An agent's claim is evidence, not a verdict** (README section 11.4). Nothing
here marks a task COMPLETED because a run exited zero. Completion requires the run
to have succeeded, the change to be recorded in Git, the checks to have run, the
comparison against the baseline to show nothing newly broken, no out-of-scope write
to have been attempted, and - the last gate - the change to still pass once merged.
Passing in an isolated worktree proves the change worked against a base that may no
longer exist, so it is the integration gate that grants COMPLETED, not this module.

**An interrupted task must survive its agent** (section 19). Every ending that is
not success takes the same path: capture what exists, write a checkpoint, leave
the worktree and the branch alone, and leave the task in the state that says *why*
it stopped - `QUOTA_EXHAUSTED`, not `FAILED`. That state is what lets run N+1
start, possibly on a different agent, from run N's checkpoint.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import checkpoint as checkpoint_mod, obslog
from . import gitutil
from .adapters.base import AgentAdapter, AgentRunner, RunOutcome
from .budget import scheduling_halted
from .db.store import Store
from .enums import (
    OPEN_RUN_STATES,
    RESUMABLE_TASK_STATES,
    STOP_INTENT_STATE,
    Intent,
    RiskTier,
    ScopeMode,
    StopIntent,
    TaskState,
)
from . import memory as memory_mod
from .integrate import IntegrationGate, IntegrationOutcome, assess_risk
from .lifecycle import can_transition
from .models import Agent, Checkpoint, Project, Review, Run, ScopeDenial, Task
from .prompt import build_task_prompt
from .scope import ScopePolicy, names_a_path
from .verify import VerificationOutcome, VerificationRunner
from .worktree import WorktreeManager

#: Who a task is auto-approved by when the risk tier does not require a human.
#: A name rather than a blank, so `review.approved_by` never reads as "somebody".
AUTO_APPROVER = "pegasus:auto"

#: Risk tiers a verified change may merge on without a human looking.
#: LOW only, deliberately: the point of tiering is that the gate keeps meaning
#: something, and a gate every change passes is not read at all. The tier compared
#: against this is the *assessed* one - what the diff actually touches - not the
#: one declared before anybody had read the code (section 11.5).
AUTO_APPROVED_TIERS: frozenset[RiskTier] = frozenset({RiskTier.LOW})


@dataclass
class CaptureResult:
    """What the agent's work looked like once Git was asked instead of the agent."""

    commit: str | None = None
    committed: list[str] = field(default_factory=list)
    out_of_scope: list[str] = field(default_factory=list)
    dirty: bool = False

    @property
    def clean(self) -> bool:
        """Whether every change the agent left behind was inside its declared scope."""
        return not self.out_of_scope


@dataclass
class LifecycleResult:
    """One pass through the lifecycle, and where it stopped."""

    task: Task
    stage: str
    outcome: RunOutcome | None = None
    capture: CaptureResult | None = None
    verification: VerificationOutcome | None = None
    checkpoint: Checkpoint | None = None
    review: Review | None = None
    integration: IntegrationOutcome | None = None
    reason: str = ""

    @property
    def completed(self) -> bool:
        return self.task.state is TaskState.COMPLETED

    @property
    def resumable(self) -> bool:
        """Whether run N+1 can pick this up from the checkpoint just written."""
        return self.task.state in RESUMABLE_TASK_STATES

    @property
    def awaiting_human(self) -> bool:
        return self.task.state in (TaskState.REVIEWING, TaskState.NEEDS_HUMAN)


@dataclass
class StopOutcome:
    """What a stop request did. Deliberately not a verdict on the task's state.

    `accepted` says the request was taken; `immediate` says there was no process
    to wait for and the transition already happened. Anything else has to be read
    back from the store, because the run stops on the agent's timescale.
    """

    task: Task
    intent: StopIntent
    accepted: bool
    immediate: bool = False
    already_requested: bool = False
    capture: CaptureResult | None = None
    detail: str = ""


class PipelineError(Exception):
    pass


log = obslog.get_logger("pipeline")


class TaskPipeline:
    """Sequences one task's lifecycle. Owns no mechanism of its own."""

    def __init__(
        self,
        store: Store,
        project: Project,
        require_scope_enforcement: bool | None = None,
        integrate: bool = True,
    ) -> None:
        self.store = store
        self.project = project
        self.worktrees = WorktreeManager(store, project)
        self.verifier = VerificationRunner(store, project)
        self.integration = IntegrationGate(store, project)
        self.require_scope_enforcement = require_scope_enforcement
        #: `integrate=False` completes a task on its isolated verification alone.
        #: A deliberate, named opt-out rather than a default, because "green in a
        #: worktree" and "green merged" are different claims (section 11.4).
        self.integrate_on_completion = integrate

    # ---- prepare ----------------------------------------------------------

    def prepare(self, task: Task, install: bool = True, provision: bool = True) -> Task:
        """Bring a task to READY with a worktree, or say why it cannot get there.

        The promotion is explicit rather than implied by starting a run: a task
        that was never READY has never been checked for unmet dependencies, and
        `RUNNING` reached from `DISCOVERED` is a state no scheduler can interpret.
        """
        # Check before provisioning: a halted project must not allocate a branch,
        # worktree or install time for work it is not allowed to schedule.
        halted = scheduling_halted(self.store, self.project.id)
        if not halted.ok:
            raise PipelineError(halted.reason)

        if not self.store.list_scope(task.id):
            if self.require_scope_enforcement is False:
                from .enums import ScopeMode
                self.store.add_scope(task.id, "**", ScopeMode.WRITE)
            else:
                raise PipelineError(
                    f"{task.ref} declares no file scope; every write would be denied"
                )

        unmet = self.store.unmet_dependencies(task.id)
        if unmet:
            names = ", ".join(t.ref for t in unmet)
            if can_transition(task.state, TaskState.BLOCKED):
                task = self.store.set_task_state(task.id, TaskState.BLOCKED)
            raise PipelineError(f"{task.ref} depends on unfinished work: {names}")

        for target in (TaskState.PLANNED, TaskState.READY):
            current = self.store.get_task_by_id(task.id).state
            if can_transition(current, target):
                self.store.set_task_state(task.id, target)

        if provision and self.store.workspace_for_task(task.id) is None:
            # `provision=False` keeps worktree creation an explicit act. Creating a
            # branch, a checkout and running install commands is a side effect
            # worth asking for; `AgentRunner.preflight` refuses cleanly without one.
            self.worktrees.acquire(task, install=install)

        return self.store.get_task_by_id(task.id)

    # ---- execute ----------------------------------------------------------

    def execute(
        self,
        task: Task,
        adapter: AgentAdapter,
        agent: Agent,
        prompt: str | None = None,
        timeout: int | None = None,
    ) -> RunOutcome:
        """One agent attempt. Scope, budget and capture are the runner's, not ours."""
        runner = AgentRunner(
            self.store,
            self.project,
            adapter,
            agent,
            require_scope_enforcement=self.require_scope_enforcement,
        )
        workspace = runner.preflight(task)
        if prompt is None:
            prompt = build_task_prompt(
                self.store,
                task,
                workspace,
                self.store.latest_checkpoint(task.id),
                project=self.project,
            )
        return runner.run(task, prompt, timeout=timeout)

    # ---- capture ----------------------------------------------------------

    def capture_changes(
        self,
        task: Task,
        run: Run | None = None,
        agent: Agent | None = None,
        author: str | None = None,
        message: str | None = None,
    ) -> CaptureResult:
        """Turn what the agent left in the worktree into a commit on its branch.

        Committing is the orchestrator's job rather than the agent's because a
        checkpoint that points at uncommitted files is not resumable by anyone
        else: the work exists only in one directory on one machine. The branch is
        the handoff.

        Only paths inside the task's declared write scope are committed. Anything
        else is left alone and reported: an out-of-scope change is the signal that
        the decomposition was wrong (section 10.1), and committing it would bury
        that signal under a merge conflict later.
        """
        workspace = self.store.workspace_for_task(task.id)
        if workspace is None:
            return CaptureResult()

        path = Path(workspace.path)
        if not path.exists():
            return CaptureResult()

        status = gitutil.status(path)
        if not status.is_dirty:
            return CaptureResult(dirty=False)

        policy = ScopePolicy.from_scope(self.store.list_scope(task.id))
        artifacts = self.worktrees.artifact_dirs()
        in_scope: list[str] = []
        out_of_scope: list[str] = []

        for candidate in status.changed_paths:
            if any(candidate == a or candidate.startswith(f"{a}/") for a in artifacts):
                # Provisioning output, not the agent's work.
                continue
            if policy.decide(candidate, Intent.WRITE).allowed:
                in_scope.append(candidate)
            else:
                out_of_scope.append(candidate)

        result = CaptureResult(out_of_scope=out_of_scope, dirty=True)
        if not in_scope:
            return result

        gitutil.stage(path, in_scope)
        if message is None:
            message = f"{task.ref}: {task.title}"
            if run is not None:
                message += f"\n\nRun #{run.attempt} via {agent.name if agent else 'an agent'}."
        # Attributed to the agent, not to the developer whose shell this ran in:
        # a commit that claims a human wrote it is a lie the history keeps. A
        # caller with no agent names its own author for the same reason.
        result.commit = gitutil.commit(
            path, message, author=author or (agent.name if agent else None)
        )
        result.committed = in_scope
        return result

    # ---- verify -----------------------------------------------------------

    def verify(self, task: Task, run: Run | None = None) -> VerificationOutcome:
        """Run the project's checks and route the task on the answer.

        A task arrives here in VERIFYING. It leaves in REVIEWING if nothing it
        touched is newly broken, and in TEST_FAILURE otherwise - which is a
        different thing from FAILED, because the work exists and can be fixed.
        """
        outcome = self.verifier.verify_task(task, run_id=run.id if run else None)
        if outcome.passed:
            target = TaskState.REVIEWING
        elif outcome.no_checks:
            # Nothing ran, so nothing failed: this is a configuration gap, and
            # calling it TEST_FAILURE would send somebody to fix correct code.
            target = TaskState.NO_CHECKS
        else:
            target = TaskState.TEST_FAILURE
        current = self.store.get_task_by_id(task.id).state
        if can_transition(current, target):
            self.store.set_task_state(task.id, target)
        return outcome

    # ---- review -----------------------------------------------------------

    def review(
        self,
        task: Task,
        verification: VerificationOutcome | None = None,
        capture: CaptureResult | None = None,
        run: Run | None = None,
    ) -> Review:
        """The merge gate: risk decides whether a human has to look.

        Three ways out, and they are not the same:

          * an out-of-scope write, or a denial recorded during the run, escalates
            to `NEEDS_HUMAN` whatever the risk tier - the scope was wrong, and no
            amount of green tests makes that safe to merge unexamined. Both halves
            of that are scoped to *this* run: `capture.out_of_scope` always was,
            and the denial query now is too. The event log is immutable, so a
            task-wide count meant one denial escalated every later run of the task
            forever, and NEEDS_HUMAN -> READY -> rerun could never come back clean;
          * a tier above LOW leaves the task in REVIEWING with a review row
            awaiting approval, because that is what a human gate is;
          * a LOW-risk, verified, in-scope change is approved automatically. Making
            somebody approve every trivial change is how a review gate stops being
            read, and then the risky one passes with the rest.
        """
        denials = self.store.scope_denials(
            self.project.id, task_id=task.id, run_id=run.id if run else None
        )
        # A read-only task can write nothing, so a command refused for what it is
        # (`awk '...'`, `python -c`) says nothing about its scope being wrong. A
        # denial that names a path still escalates, for every task.
        waived: list[ScopeDenial] = []
        if not any(s.mode is ScopeMode.WRITE for s in self.store.list_scope(task.id)):
            waived = [d for d in denials if not names_a_path(d.path, d.command)]
            denials = [d for d in denials if names_a_path(d.path, d.command)]
        violations = list(capture.out_of_scope if capture else [])
        paths, churn = self._change_shape(task)
        assessment = assess_risk(task, paths, churn)
        riders = self._riders(task)
        needs_human = bool(denials or violations or riders) or assessment.requires_human

        notes: list[str] = []
        if riders:
            # Named rather than counted: the diff a reviewer reads is measured
            # from the base commit, so these are exactly what it does not show.
            shown = "; ".join(c.summary for c in riders[:5])
            more = f" (+{len(riders) - 5} more)" if len(riders) > 5 else ""
            notes.append(
                f"merging also brings {len(riders)} commit(s) not on "
                f"{self.project.default_branch}: {shown}{more}"
            )
        if violations:
            notes.append(f"{len(violations)} out-of-scope change(s): {', '.join(violations[:5])}")
        if denials:
            notes.append(f"{len(denials)} scope denial(s) during the run")
        if waived:
            notes.append(
                f"{len(waived)} refused command(s) not escalated: read-only task"
            )
        if assessment.escalated:
            notes.append(
                f"risk raised {assessment.declared.value} -> {assessment.tier.value}: "
                + "; ".join(assessment.reasons[:3])
            )
        elif assessment.requires_human and not riders:
            # Nothing in the diff raised it: the tier was set when the task was
            # created (by a person, or by adoption widening the scope - the
            # commit message says which). Said, so a waiting review is never
            # one with no stated reason.
            notes.append(f"declared {assessment.declared.value} when the task was created")
        if verification is not None and not verification.compared:
            notes.append(verification.reason or "no baseline to compare against")

        review = self.store.open_review(
            task.id, assessment.tier, required_human=needs_human, notes="; ".join(notes)
        )

        if needs_human:
            if denials or violations:
                # The decomposition, not the change, is what needs a human.
                current = self.store.get_task_by_id(task.id).state
                if can_transition(current, TaskState.NEEDS_HUMAN):
                    self.store.set_task_state(task.id, TaskState.NEEDS_HUMAN)
            return review

        return self.store.approve_review(review.id, AUTO_APPROVER)

    def _riders(self, task: Task) -> list[gitutil.Commit]:
        """Commits a merge of this task would carry that are not on the default branch.

        A task normally branches from the default branch, so there are none. A
        change adopted from a conversation branches from the person's own HEAD,
        and when that is a feature branch its unmerged commits ride along into
        integration. The review diff is measured from the base commit and cannot
        show them, so they are named here and force a human to look.
        """
        if not task.base_commit:
            return []
        repo = Path(self.project.repo_path)
        default = self.project.default_branch
        try:
            if not gitutil.commit_exists(repo, default):
                return []
            if gitutil.is_ancestor(repo, task.base_commit, default):
                return []
            return gitutil.commits_between(repo, default, task.base_commit)
        except gitutil.GitError:
            return []

    def _change_shape(self, task: Task) -> tuple[list[str], int]:
        """What the change touches and how big it is, asked of Git.

        Section 11.5 routes merges by the diff rather than by a tier declared at
        creation, which was a guess made before anybody had read the code.
        """
        workspace = self.store.workspace_for_task(task.id)
        if workspace is None or not task.base_commit:
            return [], 0
        path = Path(workspace.path)
        if not path.exists():
            return [], 0
        try:
            summary = gitutil.diff_summary(path, task.base_commit, "HEAD")
        except gitutil.GitError:
            return [], 0
        return summary.paths, summary.churn

    def approve(
        self,
        task: Task,
        approved_by: str,
        notes: str = "",
        install: bool = True,
        wait: float | None = None,
    ) -> Review:
        """A human approving what the automatic path would not.

        Approval opens the second gate; it is not itself completion. A change a
        person is happy with can still fail once merged, and that outcome has to
        stay separable from "the reviewer said no".

        The approval is recorded before the gate is entered, so `locks.LockBusy`
        (another gate held the integration checkout for longer than `wait`) leaves
        an approved task in REVIEWING. `settle` finishes exactly that case.
        """
        review = self.store.latest_review(task.id)
        if review is None:
            raise PipelineError(f"{task.ref} has no review to approve; verify it first")
        current = self.store.get_task_by_id(task.id).state
        if review.approved and current is TaskState.COMPLETED:
            return review
        if current is not TaskState.REVIEWING:
            raise PipelineError(
                f"{task.ref} is {current.value}, not REVIEWING; only a reviewed task completes"
            )
        approved = self.store.approve_review(review.id, approved_by, notes)
        self.integrate(task, install=install, wait=wait)
        return approved

    # ---- integrate --------------------------------------------------------

    def integrate(
        self,
        task: Task,
        run: Run | None = None,
        install: bool = True,
        wait: float | None = None,
    ) -> IntegrationOutcome | None:
        """The second gate, and the only thing that grants COMPLETED.

        Passing in an isolated worktree proves the change worked against a base
        that may no longer exist (section 11.4). Parallel tasks can each be green
        and collectively broken, so the merged tree is judged too - and a failure
        there is INTEGRATION_FAILURE or CONFLICT, never TEST_FAILURE, because the
        change itself was fine.
        """
        if not self.integrate_on_completion:
            # The named opt-out. COMPLETED here means "verified in isolation", and
            # the caller has said that is the claim it wants.
            current = self.store.get_task_by_id(task.id).state
            if can_transition(current, TaskState.COMPLETED):
                self.store.set_task_state(task.id, TaskState.COMPLETED)
            self._remember(task)
            return None
        outcome = self.integration.integrate(
            task, run_id=run.id if run else None, install=install, wait=wait
        )
        if outcome.passed:
            self._remember(task)
        return outcome

    def _remember(self, task: Task) -> None:
        """Harvest what a verified task decided into durable memory (section 12.2).

        Here rather than inside the gate, and only after it passes: memory is
        written by *verified* tasks, and a task whose merged suite went red has not
        established that its reasoning was right. Failing to remember must never
        fail a task that has otherwise completed, so this cannot raise.
        """
        try:
            memory_mod.harvest(self.store, self.project, self.store.get_task_by_id(task.id))
        except Exception as exc:
            # Non-fatal, but never silent: an empty Memory screen is otherwise the
            # only sign harvesting has broken.
            log.warning(
                "MEMORY_HARVEST_FAILED",
                f"{task.ref} completed but its decisions were not harvested: {exc}",
                project_id=self.project.id,
                task_id=task.id,
                task_ref=task.ref,
                error_type=type(exc).__name__,
            )

    # ---- the whole thing --------------------------------------------------

    # ---- deliberate stops -------------------------------------------------

    def request_stop(
        self, task: Task, intent: StopIntent, requested_by: str = ""
    ) -> StopOutcome:
        """Ask a task to stop, and say what actually happened.

        Two paths, because there are two situations and only one of them has a
        process to talk to:

        **A run is live.** The request is written to the task and the run's own
        supervision loop picks it up on its next beat, stops the agent's whole
        process tree with the agent grace period, commits what is in scope,
        folds a checkpoint and finishes the run as PAUSED or CANCELLED. Nothing
        is killed from here - this method never touches a process, which is what
        keeps it correct whether the worker is a subprocess or a thread.

        **Nothing is running.** A task can be ASSIGNED before its run row exists,
        and a stop asked for in that window has no loop to observe it. The
        transition is made directly, because there is genuinely nothing to wind
        down. The request is still recorded first, so a run that starts in the
        gap stops immediately rather than racing us.

        The return value describes the request, never the eventual state. A
        caller that wants to know whether the task is paused has to read it.
        """
        # Re-read rather than trusting the caller's object. By the time a stop
        # request arrives, the task has usually moved: the run advanced it to
        # ASSIGNED and then RUNNING in another process, and an HTTP caller is
        # holding whatever the page last loaded. Judging legality against a stale
        # copy would refuse valid pauses and accept impossible ones.
        task = self.store.get_task_by_id(task.id)
        if not can_transition(task.state, STOP_INTENT_STATE[intent]):
            raise PipelineError(
                f"{task.ref} is {task.state.value}; it cannot be "
                f"{intent.value}d from there"
            )

        stoplog = log.bind(
            project_id=self.project.id, task_id=task.id, task_ref=task.ref
        )
        existing = self.store.stop_request(task.id)
        if existing is not None:
            # Somebody already asked. One field, one winner: report the standing
            # request rather than replacing it, so a pause and a cancel arriving
            # together resolve to one outcome instead of both.
            stoplog.info(
                "STOP_ALREADY_REQUESTED",
                f"{task.ref} already has a {existing.value} pending; "
                f"{intent.value} did not replace it",
                requested=intent.value,
                standing=existing.value,
                by=requested_by,
            )
            return StopOutcome(
                task=self.store.get_task_by_id(task.id),
                intent=existing,
                accepted=existing is intent,
                already_requested=True,
                detail=f"a {existing.value} was already requested for {task.ref}",
            )

        task = self.store.request_stop(task.id, intent, requested_by)
        won = self.store.stop_request(task.id)
        if won is not None and won is not intent:
            return StopOutcome(
                task=task,
                intent=won,
                accepted=False,
                already_requested=True,
                detail=f"a {won.value} was requested first",
            )

        run = self.store.latest_run(task.id)
        if run is not None and run.state in OPEN_RUN_STATES:
            stoplog.info(
                "STOP_REQUESTED",
                f"{intent.value} requested for {task.ref}; run #{run.attempt} "
                "will act on it at its next beat",
                intent=intent.value,
                by=requested_by,
                run_id=run.id,
                task_state=task.state.value,
            )
            return StopOutcome(
                task=task,
                intent=intent,
                accepted=True,
                detail=f"{intent.value} requested; the run is winding down",
            )

        # No live run: finish it here rather than leaving a request nothing will
        # ever read. Anything durable the task produced is still captured, so a
        # pause with no process behind it is as resumable as any other.
        capture = self.capture_changes(task)
        if run is not None:
            checkpoint_mod.fold(self.store, task, run, phase=intent.value)
        self.store.set_task_state(task.id, STOP_INTENT_STATE[intent])
        self.store.clear_stop_request(task.id)
        stoplog.info(
            "STOP_IMMEDIATE",
            f"{task.ref} {intent.value}d immediately; there was no live run",
            intent=intent.value,
            by=requested_by,
            task_state=STOP_INTENT_STATE[intent].value,
        )
        return StopOutcome(
            task=self.store.get_task_by_id(task.id),
            intent=intent,
            accepted=True,
            immediate=True,
            capture=capture,
            detail=f"{intent.value}d immediately; nothing was running",
        )

    def resume(self, task: Task) -> Task:
        """Move a paused task back into the queue.

        PAUSED -> READY, and then the ordinary path takes it the rest of the way:
        READY -> ASSIGNED -> RUNNING, through the same `AgentRunner` every other
        run uses. There is no resume engine and there should not be one.

        What the next run gets is the **checkpoint**, through the context packet -
        what was done, what is still open, where Git was left. It does not get the
        previous agent's conversation, because no conversation is stored anywhere:
        `read_log` has no case for PROMPT_SENT, so nothing can carry one. This is
        resume-from-checkpoint, and the resumed agent is told to confirm that
        summary against the branch rather than trust it.
        """
        task = self.store.get_task_by_id(task.id)
        if task.state is not TaskState.PAUSED:
            raise PipelineError(f"{task.ref} is {task.state.value}, not PAUSED")
        # A resume supersedes any stop still on record, or the next run would be
        # stopped by a request the user has just changed their mind about.
        self.store.clear_stop_request(task.id)
        log.info(
            "TASK_RESUMED",
            f"{task.ref} resumed from PAUSED; it rejoins the queue as READY",
            project_id=self.project.id,
            task_id=task.id,
            task_ref=task.ref,
            task_state=TaskState.READY.value,
        )
        return self.store.set_task_state(task.id, TaskState.READY)

    def reopen(self, task: Task, reason: str = "") -> tuple[Task, list[Any]]:
        """Reverse a settled task, revoking what it taught the project.

        Completion is reversible (section 18), and section 12.2 is explicit that
        reopening revokes the memory the task produced: if the work no longer
        stands, neither does the reasoning behind it. Revoked, never deleted - a
        belief that turned out to be wrong is itself a fact.
        """
        task = self.store.get_task_by_id(task.id)
        if not can_transition(task.state, TaskState.REOPENED):
            raise PipelineError(
                f"{task.ref} is {task.state.value}; only a settled task can be reopened"
            )
        task = self.store.set_task_state(task.id, TaskState.REOPENED)
        revoked = memory_mod.revoke_for_task(self.store, task, reason)
        return task, revoked

    def requeue(self, task: Task) -> Task:
        """Put a reopened task back where the scheduler can find it.

        `reopen` deliberately stops at REOPENED rather than landing on READY
        itself (section 12.2: revoking what a task taught is a separate act from
        deciding it should run again). Without this, REOPENED was a dead end - the
        lifecycle table allowed the move but nothing performed it. Dependencies are
        re-checked rather than assumed met, the same defensiveness `promote_all`
        already applies: time has passed since the task last ran, and what
        unblocked it then may not still hold.
        """
        task = self.store.get_task_by_id(task.id)
        if task.state is not TaskState.REOPENED:
            raise PipelineError(f"{task.ref} is {task.state.value}, not REOPENED")
        if self.store.unmet_dependencies(task.id):
            # REOPENED has no direct door to BLOCKED - only PLANNED, READY,
            # CANCELLED and NEEDS_HUMAN - the same route `promote_all` takes for
            # a freshly discovered task with unmet dependencies.
            self.store.set_task_state(task.id, TaskState.PLANNED)
            return self.store.set_task_state(task.id, TaskState.BLOCKED)
        return self.store.set_task_state(task.id, TaskState.READY)

    def advance(
        self,
        task: Task,
        adapter: AgentAdapter,
        agent: Agent,
        prompt: str | None = None,
        timeout: int | None = None,
        install: bool = True,
        provision: bool = True,
    ) -> LifecycleResult:
        """Create-to-complete for one task, stopping wherever it actually stops."""
        task = self.prepare(task, install=install, provision=provision)
        tasklog = log.bind(
            project_id=self.project.id,
            task_id=task.id,
            task_ref=task.ref,
            agent=agent.name,
        )
        tasklog.info(
            "LIFECYCLE_STARTED",
            f"{task.ref} entering the lifecycle from {task.state.value}",
            task_state=task.state.value,
            integrate=self.integrate_on_completion,
        )
        outcome = self.execute(task, adapter, agent, prompt=prompt, timeout=timeout)
        run = outcome.run
        tasklog = tasklog.bind(run_id=run.id)
        task = self.store.get_task_by_id(task.id)

        # Capture happens on every path, success or not. An interrupted agent's
        # half-finished work is exactly what the next one needs.
        capture = self.capture_changes(task, run, agent)
        tasklog.info(
            "CHANGES_CAPTURED",
            f"{len(capture.committed)} path(s) committed for {task.ref}",
            commit=capture.commit,
            committed=len(capture.committed),
            out_of_scope=len(capture.out_of_scope),
        )

        if not outcome.ok:
            written = checkpoint_mod.fold(self.store, task, run, phase=outcome.exit_class.value)
            tasklog.warning(
                "LIFECYCLE_STOPPED",
                f"{task.ref} stopped before verification: {outcome.detail}",
                stage="interrupted",
                exit_class=outcome.exit_class.value,
                task_state=self.store.get_task_by_id(task.id).state.value,
                checkpoint_id=written.id,
            )
            return LifecycleResult(
                task=self.store.get_task_by_id(task.id),
                stage="interrupted",
                outcome=outcome,
                capture=capture,
                checkpoint=written,
                reason=outcome.detail,
            )

        verification = self.verify(task, run)
        task = self.store.get_task_by_id(task.id)
        written = checkpoint_mod.fold(self.store, task, run, phase=task.state.value)
        tasklog.info(
            "VERIFIED" if verification.passed else "VERIFICATION_FAILED",
            f"{task.ref} verification {'passed' if verification.passed else 'failed'}",
            passed=verification.passed,
            newly_failing=verification.newly_failing[:10],
            reason=verification.reason,
            checkpoint_id=written.id,
        )

        if not verification.passed:
            return LifecycleResult(
                task=task,
                stage="verification",
                outcome=outcome,
                capture=capture,
                verification=verification,
                checkpoint=written,
                reason=verification.reason
                or f"{len(verification.newly_failing)} newly failing check(s)",
            )

        review, integration = self._review_and_integrate(
            task, verification, capture, run, install, tasklog
        )
        return LifecycleResult(
            task=self.store.get_task_by_id(task.id),
            stage="integration" if review.approved else "review",
            outcome=outcome,
            capture=capture,
            verification=verification,
            checkpoint=written,
            review=review,
            integration=integration,
            reason=_gate_reason(review, integration),
        )

    def _review_and_integrate(
        self,
        task: Task,
        verification: VerificationOutcome,
        capture: CaptureResult | None,
        run: Run | None,
        install: bool,
        tasklog: Any,
        wait: float | None = None,
    ) -> tuple[Review, IntegrationOutcome | None]:
        """The half of the lifecycle after a passing verification.

        Shared by `advance`, which reaches it after an agent's run, and `settle`,
        which reaches it with work that was already on the branch. One copy, so
        the two cannot drift on what "reviewed" or "integrated" means.
        """
        review = self.review(task, verification, capture, run)
        tasklog.info(
            "REVIEWED",
            f"{task.ref} review tier={review.risk_tier.value} "
            f"approved={review.approved}",
            risk_tier=review.risk_tier.value,
            approved=review.approved,
            required_human=review.required_human,
        )
        integration = None
        if review.approved:
            integration = self.integrate(task, run, install=install, wait=wait)
            if integration is None:
                # `integrate=False` is the named opt-out: the task completed on
                # its isolated verification alone. Worth a record of its own,
                # because "COMPLETED without the second gate" is a materially
                # weaker claim than COMPLETED and an operator should see which
                # one they got.
                tasklog.warning(
                    "INTEGRATION_SKIPPED",
                    f"{task.ref} completed without the integration gate",
                    task_state=self.store.get_task_by_id(task.id).state.value,
                )
            else:
                tasklog.info(
                    "INTEGRATED" if integration.passed else "INTEGRATION_FAILED",
                    f"{task.ref} integration "
                    f"{'passed' if integration.passed else 'failed'}: {integration.reason}",
                    passed=integration.passed,
                    reason=integration.reason,
                    task_state=self.store.get_task_by_id(task.id).state.value,
                )
        return review, integration

    # ---- work that is already on its branch --------------------------------

    def settle_refusal(self, task: Task) -> str | None:
        """Why `settle` would refuse this task, or None. Asked before a settle
        process is started, so a refusal is an answer rather than a child that
        exits with an error nobody reads."""
        return _settle_refusal(self.store, self.store.get_task_by_id(task.id))

    def settle(
        self, task: Task, install: bool = True, wait: float | None = None
    ) -> LifecycleResult:
        """Take work already committed on the task's branch through the gates.

        No agent runs here. This is the second half of `advance` for work that
        arrived some other way - changes adopted from a conversation, a task
        that stopped at NO_CHECKS before checks were configured, one whose merged
        suite failed and is being tried again, or one a person approved while
        another gate held the integration checkout. It is the same verify ->
        review -> integrate, so every rule those gates enforce applies unchanged.

        No checkpoint is folded: a checkpoint is a fold over a run's event log,
        and there is no run. What happened is the verification and review rows.
        """
        task = self.store.get_task_by_id(task.id)
        tasklog = log.bind(project_id=self.project.id, task_id=task.id, task_ref=task.ref)
        refusal = self.settle_refusal(task)
        if refusal:
            raise PipelineError(refusal)

        if task.state is TaskState.REVIEWING:
            review = self.store.latest_review(task.id)
            integration = self.integrate(task, install=install, wait=wait)
            return LifecycleResult(
                task=self.store.get_task_by_id(task.id),
                stage="integration",
                review=review,
                integration=integration,
                reason=_gate_reason(review, integration) if review else "",
            )

        workspace = self.store.workspace_for_task(task.id)
        assert workspace is not None  # settle_refusal checked

        if task.state is TaskState.INTEGRATION_FAILURE:
            # The only door back into the checks from here (section 11.4:
            # re-verify rather than replan).
            task = self.store.set_task_state(task.id, TaskState.VERIFYING)

        if install:
            failed = [s for s in self.worktrees.ensure_installed(workspace) if not s.ok]
            if failed:
                # Not fatal: the checks decide what a broken install means, and
                # they will say so in words a person can act on.
                tasklog.warning(
                    "INSTALL_FAILED",
                    f"{task.ref}: {len(failed)} install step(s) failed before settling",
                    commands=[s.command for s in failed][:5],
                )

        tasklog.info("SETTLE_STARTED", f"{task.ref} settling from {task.state.value}")
        verification = self.verify(task, None)
        task = self.store.get_task_by_id(task.id)
        tasklog.info(
            "VERIFIED" if verification.passed else "VERIFICATION_FAILED",
            f"{task.ref} verification {'passed' if verification.passed else 'failed'}",
            passed=verification.passed,
            newly_failing=verification.newly_failing[:10],
            reason=verification.reason,
        )
        if not verification.passed:
            return LifecycleResult(
                task=task,
                stage="verification",
                verification=verification,
                reason=verification.reason
                or f"{len(verification.newly_failing)} newly failing check(s)",
            )
        if task.state is not TaskState.REVIEWING:
            # Somebody cancelled or paused it while the checks ran: `verify`
            # found no legal way on, and a review of a stopped task means nothing.
            return LifecycleResult(
                task=task,
                stage="stopped",
                verification=verification,
                reason=f"{task.ref} became {task.state.value} while its checks ran",
            )

        review, integration = self._review_and_integrate(
            task, verification, None, None, install, tasklog, wait=wait
        )
        return LifecycleResult(
            task=self.store.get_task_by_id(task.id),
            stage="integration" if review.approved else "review",
            verification=verification,
            review=review,
            integration=integration,
            reason=_gate_reason(review, integration),
        )


def _settle_refusal(store: Store, task: Task) -> str | None:
    if task.state is TaskState.REVIEWING:
        review = store.latest_review(task.id)
        if review is None or not review.approved:
            return (
                f"{task.ref} is waiting for a person to approve it; "
                "approve it rather than settling it"
            )
        return None
    if task.state not in SETTLEABLE:
        return (
            f"{task.ref} is {task.state.value}; only work already on its branch can "
            "be settled (VERIFYING, NO_CHECKS, INTEGRATION_FAILURE, or an approved "
            "task still REVIEWING)"
        )
    workspace = store.workspace_for_task(task.id)
    if workspace is None or not Path(workspace.path).exists():
        return f"{task.ref} has no workspace to verify in"
    return None


#: Where `settle` may start: the work is committed and only the gates are left.
SETTLEABLE: frozenset[TaskState] = frozenset(
    {TaskState.VERIFYING, TaskState.NO_CHECKS, TaskState.INTEGRATION_FAILURE}
)


def _gate_reason(review: Review, integration: IntegrationOutcome | None) -> str:
    """Why a pass through the gates stopped short of COMPLETED, if it did."""
    if not review.approved:
        return "awaiting human approval"
    if integration is not None and not integration.passed:
        return integration.reason
    return ""
