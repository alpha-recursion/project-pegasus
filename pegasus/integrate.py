"""The second gate: merge, then verify again (README sections 11.4 and 11.5).

Verification inside an isolated worktree proves a change worked **against a base
that may no longer exist**. Several parallel tasks can each be individually green
and collectively broken - worktrees prevent concurrent writes, and do nothing about
semantic conflict. So a task is not complete when its own tests pass; it is
complete when it is integrated and the integrated suite still passes:

    task verification (in the worktree)   the change works in isolation
    integration verification (merged)     the change works with everything else

Failing the second gate is a **different outcome** from failing the first, and the
lifecycle keeps them apart. `TEST_FAILURE` says the change is wrong.
`INTEGRATION_FAILURE` says the change is fine and does not survive contact with the
others - which is fixed by rebasing and re-running, not by replanning the task.
`CONFLICT` says git could not even produce a merged tree. Collapsing all three into
"failed" would throw away the only information that says what to do next.

Three decisions here are load-bearing:

**A failed integration is rolled back, and only the orchestrator's own commit is
discarded.** Leaving a broken merge on the integration branch would fail every
later task's gate for a reason that has nothing to do with it. The reset points at
the integration branch, never at a task branch: a task's commits are the work, and
discarding them is not the orchestrator's call.

**Risk is assessed from the change, not only declared.** Section 11.5 routes merges
by what the diff actually touches - migrations, auth, config, security controls,
dependency manifests, or simply a very large diff - because a tier declared at
creation was a guess made before anybody read the code. Assessment only ever
escalates: a human who marked a task HIGH is not overruled by a small diff.

**The gate is not a queue.** If every completed task waits for a human, the
bottleneck moves from agent context to review bandwidth and the parallelism gain
disappears. Low-risk, verified, in-scope changes integrate automatically; the ones
that genuinely need a person are the only ones that wait, which is what keeps the
review meaning something.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from . import gitutil, locks, obslog
from .db.store import Store
from .enums import RiskTier, TaskState, VerificationKind
from .lifecycle import can_transition
from .models import Project, Task, Verification
from .verify import VerificationOutcome, VerificationRunner
from .worktree import WorktreeManager

#: Where completed work is integrated. Its own branch rather than the project's
#: default: integration is the orchestrator's workspace, and a gate that wrote to
#: `main` on every task would be merging unreviewed work into the branch people use.
DEFAULT_INTEGRATION_BRANCH = "pegasus/integration"

#: The directory name of the shared integration checkout, under the project's
#: worktree root. Leading underscore so it cannot collide with a task ref.
INTEGRATION_WORKSPACE = "_integration"

#: Paths whose change forces a human gate whatever the declared tier (section
#: 11.5). Deliberately about *consequence*, not size: a one-line change to an auth
#: rule or a migration is exactly the change that should not merge unattended.
SENSITIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(^|/)migrations?/", re.I), "database migration"),
    (re.compile(r"(^|/)(auth|authn|authz|permissions?|security)[./_-]", re.I), "security control"),
    (re.compile(r"(^|/)\.github/workflows/", re.I), "CI configuration"),
    (re.compile(r"(^|/)(Dockerfile|docker-compose\.ya?ml|k8s/|helm/)", re.I), "deployment configuration"),
    (re.compile(r"(^|/)(package\.json|package-lock\.json|pnpm-lock\.ya?ml|yarn\.lock|"
                r"requirements[^/]*\.txt|pyproject\.toml|uv\.lock|poetry\.lock|go\.mod|"
                r"go\.sum|Cargo\.toml|Cargo\.lock|Gemfile(\.lock)?)$", re.I), "dependency manifest"),
    (re.compile(r"(^|/)\.env", re.I), "environment configuration"),
    (re.compile(r"(^|/)(terraform|infra)/", re.I), "infrastructure definition"),
)

#: States in which a person has decided the work is not to go anywhere. The gate
#: checks them itself rather than trusting its caller, because a background gate
#: can have queued behind another for minutes after its caller last looked.
NOT_MERGED: frozenset[TaskState] = frozenset(
    {TaskState.CANCELLED, TaskState.SUPERSEDED, TaskState.PAUSED}
)

#: A diff nobody reads is not reviewed, so size is its own risk. Both apply;
#: whichever binds first wins.
LARGE_DIFF_FILES = 25
LARGE_DIFF_CHURN = 800


log = obslog.get_logger("integrate")


class IntegrationError(Exception):
    pass


@dataclass
class RiskAssessment:
    """The merge routing decision for one change (section 11.5)."""

    tier: RiskTier
    declared: RiskTier
    reasons: list[str] = field(default_factory=list)

    @property
    def requires_human(self) -> bool:
        return self.tier is not RiskTier.LOW

    @property
    def escalated(self) -> bool:
        return self.tier is not self.declared

    def as_dict(self) -> dict[str, object]:
        return {
            "tier": self.tier.value,
            "declared": self.declared.value,
            "reasons": self.reasons,
            "requires_human": self.requires_human,
        }


_ORDER = {RiskTier.LOW: 0, RiskTier.MEDIUM: 1, RiskTier.HIGH: 2}


def assess_risk(task: Task, paths: list[str], churn: int = 0) -> RiskAssessment:
    """Route this change by what it touches, never below what was declared.

    Escalation only. A person who marked a task HIGH knew something the diff does
    not show, and letting a small change talk the tier back down would make the
    declaration pointless.
    """
    return assess_paths(task.risk_tier, paths, churn)


def assess_paths(declared: RiskTier, paths: list[str], churn: int = 0) -> RiskAssessment:
    """`assess_risk` for a change that has no task yet - a conversation's working
    tree, or a selection about to be adopted. One rule, so the tier a chat shows
    is the tier the gate will later reach."""
    tier = declared
    reasons: list[str] = []

    for path in paths:
        for pattern, label in SENSITIVE_PATTERNS:
            if pattern.search(path):
                reasons.append(f"{path}: {label}")
                tier = RiskTier.HIGH if _ORDER[tier] < _ORDER[RiskTier.HIGH] else tier
                break

    if len(paths) > LARGE_DIFF_FILES:
        reasons.append(f"{len(paths)} files changed (over {LARGE_DIFF_FILES})")
        tier = tier if _ORDER[tier] >= _ORDER[RiskTier.MEDIUM] else RiskTier.MEDIUM
    if churn > LARGE_DIFF_CHURN:
        reasons.append(f"{churn} lines changed (over {LARGE_DIFF_CHURN})")
        tier = tier if _ORDER[tier] >= _ORDER[RiskTier.MEDIUM] else RiskTier.MEDIUM

    return RiskAssessment(tier=tier, declared=declared, reasons=reasons)


@dataclass
class IntegrationOutcome:
    """One pass through the second gate."""

    task: Task
    merged: bool = False
    commit: str | None = None
    conflicts: list[str] = field(default_factory=list)
    verification: VerificationOutcome | None = None
    rolled_back: bool = False
    reason: str = ""

    @property
    def passed(self) -> bool:
        return self.merged and self.verification is not None and self.verification.passed

    @property
    def record(self) -> Verification | None:
        return self.verification.record if self.verification else None


class IntegrationGate:
    """Merges a verified task into the integration branch and re-runs the checks."""

    def __init__(self, store: Store, project: Project) -> None:
        self.store = store
        self.project = project
        self.repo = Path(project.repo_path)
        self.worktrees = WorktreeManager(store, project)
        self.verifier = VerificationRunner(store, project)

    # ---- the integration branch ------------------------------------------

    @property
    def branch(self) -> str:
        return self.store.get_setting("integration_branch", DEFAULT_INTEGRATION_BRANCH)

    def workspace_path(self) -> Path:
        return self.worktrees.workspace_root() / INTEGRATION_WORKSPACE

    def ensure_workspace(self, install: bool = True) -> Path:
        """The shared checkout every task merges into.

        Created from the project's default branch the first time and reused
        thereafter, never reset: its accumulated merges are exactly what the second
        gate is testing against.
        """
        result = self.worktrees.acquire_shared(
            INTEGRATION_WORKSPACE,
            self.branch,
            base=self.project.default_branch,
            install=install,
        )
        return Path(result.workspace.path)

    # ---- the gate ---------------------------------------------------------

    def integrate(
        self,
        task: Task,
        run_id: int | None = None,
        install: bool = True,
        wait: float | None = None,
    ) -> IntegrationOutcome:
        """Merge `task`'s branch and judge the result. Routes the task either way.

        One gate at a time per project. Every caller is its own process - a
        scheduled run finishing, a person approving, an adopted change settling -
        and all of them merge, verify and possibly `reset --hard` the same shared
        checkout, so two at once would judge each other's half-finished merges.
        `wait` bounds how long to queue behind another gate; None queues for as
        long as it takes, which is right for a background process and wrong for
        a request handler (`locks.LockBusy` is raised when it runs out).
        """
        if not task.branch:
            raise IntegrationError(f"{task.ref} has no branch to integrate")
        if not gitutil.branch_exists(self.repo, task.branch):
            raise IntegrationError(
                f"{task.ref}'s branch {task.branch} does not exist; nothing to integrate"
            )

        lock = locks.integration_lock(self.project.name)

        def waiting(holder: dict[str, object] | None) -> None:
            log.info(
                "INTEGRATION_WAITING",
                f"{task.ref} is queued behind {(holder or {}).get('task') or 'another gate'}",
                project_id=self.project.id,
                task_id=task.id,
                task_ref=task.ref,
                holder=(holder or {}).get("task"),
            )

        lock.acquire(timeout=wait, holder={"task": task.ref}, on_wait=waiting)
        try:
            return self._integrate_locked(task, run_id, install)
        finally:
            lock.release()

    def _integrate_locked(
        self, task: Task, run_id: int | None, install: bool
    ) -> IntegrationOutcome:
        # Read after the lock, not before: the wait can be minutes, and a person
        # who cancelled the task in that time has decided it is not to be merged.
        current = self.store.get_task_by_id(task.id).state
        if current in NOT_MERGED:
            return IntegrationOutcome(
                task=self.store.get_task_by_id(task.id),
                reason=f"{task.ref} is {current.value}; a stopped task is not merged",
            )
        path = self.ensure_workspace(install=install)
        before = gitutil.head_sha(path)

        merge = gitutil.merge(
            path,
            task.branch,
            f"Integrate {task.ref}: {task.title}",
            author="pegasus",
        )
        if not merge.merged:
            # git could not produce a merged tree at all. That is a collision with
            # other work, not a defect in this task, and CONFLICT is the state that
            # says which.
            self._route(task, TaskState.CONFLICT)
            return IntegrationOutcome(
                task=self.store.get_task_by_id(task.id),
                merged=False,
                conflicts=merge.conflicts,
                reason=f"merge conflict in {', '.join(merge.conflicts[:5])}",
            )

        verification = self.verifier.verify_integration(
            task, cwd=path, run_id=run_id, commit_sha=merge.commit
        )
        if verification.passed:
            self._route(task, TaskState.COMPLETED)
            return IntegrationOutcome(
                task=self.store.get_task_by_id(task.id),
                merged=True,
                commit=merge.commit,
                verification=verification,
            )

        # Take back only what this gate added. The task's branch, and every commit
        # on it, is untouched - the work exists and is re-runnable.
        rolled_back = False
        if before and not merge.already_up_to_date:
            gitutil.reset_hard(path, before)
            rolled_back = True
        self._route(task, TaskState.INTEGRATION_FAILURE)
        return IntegrationOutcome(
            task=self.store.get_task_by_id(task.id),
            merged=False,
            commit=merge.commit,
            verification=verification,
            rolled_back=rolled_back,
            reason=verification.reason
            or f"{len(verification.newly_failing)} check(s) fail once merged",
        )

    def _route(self, task: Task, target: TaskState) -> None:
        current = self.store.get_task_by_id(task.id).state
        if can_transition(current, target):
            self.store.set_task_state(task.id, target)

    # ---- reporting --------------------------------------------------------

    def state(self) -> dict[str, object]:
        """What the integration branch looks like right now."""
        path = self.workspace_path()
        exists = gitutil.branch_exists(self.repo, self.branch)
        head = gitutil.rev_parse(self.repo, self.branch) if exists else None
        integrated = [
            v
            for v in self.store.conn.execute(
                """SELECT t.ref FROM verification v JOIN task t ON t.id = v.task_id
                   WHERE t.project_id = ? AND v.kind = ? AND v.passed = 1
                   ORDER BY v.id""",
                (self.project.id, VerificationKind.INTEGRATION.value),
            ).fetchall()
        ]
        return {
            "branch": self.branch,
            "exists": exists,
            "head": head,
            "workspace": str(path) if path.exists() else None,
            "integrated": [row["ref"] for row in integrated],
        }
