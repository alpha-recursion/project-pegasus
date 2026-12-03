"""Verification: what decides a task is done, instead of the agent's claim.

The agent's own report is evidence, not a verdict (README section 11.4). This
module runs the project's recorded checks and compares the result to a captured
baseline, because the alternative - requiring absolute green - is unusable on real
repositories, which are routinely already red for reasons that have nothing to do
with the task in hand (section 11.6).

Three properties are load-bearing:

  * **Only recorded commands run.** `verification_command` rows are an allowlist
    discovered at `init` and overridable by a human (section 23.1). Nothing here
    invents a command to run, and nothing an agent writes into the repository can
    add one.
  * **The comparison, not the result, is the judgement.** `newly_failing` is the
    only set that blames the task. `still_failing` was already red at the base
    commit; treating it as this task's failure would make every task on a red
    repository fail forever.
  * **A check nobody can parse still counts.** When a runner does not name its
    failures in a way this module recognises, the *check* becomes the unit of
    failure. Losing the signal entirely would be worse than reporting it coarsely.

A fourth property is narrower than it sounds: **a failure is confirmed by
repeating it**. A check that fails and then passes on a re-run within the task's
retry budget is recorded as flaky rather than as a regression, and does not blame
the task. This is deliberately the cheap version - the same worktree, the same
commit, the same command - because the expensive version (re-running against the
base commit to separate a flake from a pre-existing break) needs the baseline
re-execution machinery of build step 12. What is here stops a known-unstable test
from failing Demo 1; it does not pretend to diagnose why the test is unstable.

Both gates run through the same machinery. `verify_task` judges a change in its
own worktree; `verify_integration` judges it merged (section 11.4). What differs is
where the checks run and therefore what a failure means, which is why the two are
recorded under different kinds rather than collapsed into one verdict.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import gitutil, proc
from .db.store import Store
from .enums import NO_CHECKS_REASON, CheckKind, ScopeMode, VerificationKind
from .models import Baseline, Project, Task, Verification, VerificationCommand
from .worktree import WorktreeManager

#: Patterns that pull individual failure identifiers out of a runner's output.
#:
#: Deliberately small and per-runner rather than clever: a wrong identifier is
#: worse than none, because it would be compared against a baseline that never
#: contained it and would read as newly failing. Anything not matched here falls
#: back to the check-level identifier below.
FAILURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # pytest:  FAILED tests/test_x.py::test_y - AssertionError
    re.compile(r"^(?:FAILED|ERROR)\s+(\S+::\S+|\S+\.py\S*)", re.MULTILINE),
    # go test: --- FAIL: TestThing (0.00s)
    re.compile(r"^\s*---\s+FAIL:\s+(\S+)", re.MULTILINE),
    # cargo:   test module::name ... FAILED
    re.compile(r"^test\s+(\S+)\s+\.\.\.\s+FAILED", re.MULTILINE),
    # jest / vitest / mocha:  ✕ renders the totals   |   1) renders the totals
    re.compile(r"^\s*(?:✕|×|✗)\s+(.+?)\s*(?:\(\d+\s*ms\))?$", re.MULTILINE),
)

#: Wall-clock ceiling for a single check, when the row does not state one.
DEFAULT_CHECK_TIMEOUT = 1800

#: Re-runs used to confirm a failure when the task states no retry budget of its
#: own. One is enough to tell "fails every time" from "failed once": a test that
#: needs three attempts to pass is not a flake worth ignoring, it is a bug.
DEFAULT_CONFIRM_RETRIES = 1


def check_id(kind: CheckKind, command: str) -> str:
    """The identifier for a whole check that failed without naming names.

    Stable across runs and distinguishable from any test id, so a baseline
    comparison can treat it exactly like one.
    """
    return f"{kind.value.lower()}:{command}"


def parse_failures(kind: CheckKind, command: str, output: str) -> list[str]:
    """Failure identifiers from a runner's output, in order, without duplicates."""
    found: list[str] = []
    for pattern in FAILURE_PATTERNS:
        for match in pattern.finditer(output):
            name = match.group(1).strip()
            if name and name not in found:
                found.append(name)
    return found


@dataclass
class CheckResult:
    """One command from the allowlist, and what it did."""

    kind: CheckKind
    command: str
    returncode: int
    seconds: float
    failing: list[str] = field(default_factory=list)
    stdout_tail: str = ""
    stderr_tail: str = ""
    timed_out: bool = False
    #: How many times the command was run. More than one means the first result
    #: was a failure that had to be confirmed.
    attempts: int = 1
    #: Failed, then passed unchanged. Not the task's fault and not a clean pass
    #: either - a distinction worth keeping rather than rounding to one or other.
    flaky: bool = False

    @property
    def passed(self) -> bool:
        return self.returncode == 0

    @property
    def confirmed_failure(self) -> bool:
        """Failed and kept failing. The only kind that blames anybody."""
        return not self.passed and not self.flaky

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "command": self.command,
            "returncode": self.returncode,
            "seconds": round(self.seconds, 3),
            "failing": self.failing,
            "timed_out": self.timed_out,
            "attempts": self.attempts,
            "flaky": self.flaky,
            "stderr_tail": self.stderr_tail[-500:],
        }


@dataclass
class CheckRun:
    """Every check that ran, in one place."""

    checks: list[CheckResult] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def ran(self) -> bool:
        return bool(self.checks)

    @property
    def all_passed(self) -> bool:
        """Whether anything failed *and kept failing*. A flake is not a failure."""
        return not any(check.confirmed_failure for check in self.checks)

    @property
    def failing(self) -> list[str]:
        """Confirmed failure identifiers across every check.

        A check that failed while naming nothing contributes its own id, so the
        signal survives even when the output is unparseable.
        """
        return self._names(lambda check: check.confirmed_failure)

    @property
    def flaky(self) -> list[str]:
        """Identifiers that failed once and then passed unchanged."""
        return self._names(lambda check: check.flaky)

    def _names(self, predicate) -> list[str]:
        out: list[str] = []
        for check in self.checks:
            if not predicate(check):
                continue
            names = check.failing or [check_id(check.kind, check.command)]
            for name in names:
                if name not in out:
                    out.append(name)
        return out

    def as_dict(self) -> dict[str, Any]:
        return {
            "checks": [c.as_dict() for c in self.checks],
            "seconds": round(self.seconds, 3),
        }


@dataclass
class VerificationOutcome:
    """The judgement, and everything it was judged from."""

    task_id: int
    passed: bool
    run: CheckRun
    newly_failing: list[str] = field(default_factory=list)
    still_failing: list[str] = field(default_factory=list)
    newly_passing: list[str] = field(default_factory=list)
    flaky: list[str] = field(default_factory=list)
    baseline: Baseline | None = None
    record: Verification | None = None
    reason: str = ""
    #: Nothing was checked because the project configures no checks. Not a
    #: failure of the change - routed to NO_CHECKS, never TEST_FAILURE.
    no_checks: bool = False

    @property
    def compared(self) -> bool:
        """Whether a baseline existed to compare against.

        Worth asking explicitly: an uncompared pass is a weaker claim than a
        compared one, and the difference should be visible rather than assumed.
        """
        return self.baseline is not None


class VerificationRunner:
    """Runs a project's recorded checks and records what they mean."""

    def __init__(self, store: Store, project: Project) -> None:
        self.store = store
        self.project = project
        self.worktrees = WorktreeManager(store, project)

    # ---- the allowlist ----------------------------------------------------

    def commands(self) -> list[VerificationCommand]:
        """The only commands this runner may invoke."""
        return [c for c in self.store.list_verification_commands(self.project.id) if c.enabled]

    # ---- running ----------------------------------------------------------

    def run_checks(
        self,
        cwd: Path | str,
        kinds: Iterable[CheckKind] | None = None,
        confirm_retries: int = 0,
    ) -> CheckRun:
        """Execute the allowlisted checks in `cwd`.

        The environment is the worktree's own - the developer's secrets stripped,
        caches redirected - so a check cannot reach a real service just because the
        developer's shell could.

        `confirm_retries` re-runs only the checks that failed. Re-running the whole
        suite would multiply the slowest part of the lifecycle to re-answer a
        question about one command.
        """
        wanted = set(kinds) if kinds else None
        env = self.worktrees.build_env(Path(cwd))
        run = CheckRun()
        started = time.monotonic()

        for command in self.commands():
            if wanted is not None and command.kind not in wanted:
                continue
            result = self._execute(command, Path(cwd), env)
            if not result.passed and confirm_retries > 0:
                self._confirm(result, command, Path(cwd), env, confirm_retries)
            run.checks.append(result)

        run.seconds = time.monotonic() - started
        return run

    def _confirm(
        self,
        result: CheckResult,
        command: VerificationCommand,
        cwd: Path,
        env: dict[str, str],
        retries: int,
    ) -> None:
        """Re-run a failed check to see whether it means it.

        Nothing about the workspace changes between attempts, so a different answer
        means the check is unstable rather than that the code is. A timeout is not
        retried: repeating a command that already burned its whole budget spends the
        budget again to learn nothing.
        """
        if result.timed_out:
            return
        for _ in range(retries):
            retry = self._execute(command, cwd, env)
            result.attempts += 1
            result.seconds += retry.seconds
            if retry.passed:
                result.flaky = True
                return

    def _execute(self, command: VerificationCommand, cwd: Path, env: dict[str, str]) -> CheckResult:
        working_dir = cwd / command.working_dir if command.working_dir else cwd
        timeout = command.timeout_seconds or DEFAULT_CHECK_TIMEOUT
        started = time.monotonic()

        # Through `proc.run`, so the timeout kills the whole tree. A test runner
        # that spawns its own subprocesses would otherwise keep the inherited pipe
        # open and outlive the deadline it was given.
        completed = proc.run(
            command.command,
            timeout=timeout,
            cwd=working_dir,
            shell=True,
            env=env,
        )

        if completed.error is not None:
            return CheckResult(
                kind=command.kind,
                command=command.command,
                returncode=-1,
                seconds=time.monotonic() - started,
                stderr_tail=completed.error,
            )
        if completed.timed_out:
            return CheckResult(
                kind=command.kind,
                command=command.command,
                returncode=-1,
                seconds=time.monotonic() - started,
                stderr_tail=f"timed out after {timeout}s",
                timed_out=True,
            )

        stdout, stderr = completed.stdout, completed.stderr
        return CheckResult(
            kind=command.kind,
            command=command.command,
            returncode=completed.returncode,
            seconds=time.monotonic() - started,
            failing=(
                parse_failures(command.kind, command.command, f"{stdout}\n{stderr}")
                if completed.returncode != 0
                else []
            ),
            stdout_tail=stdout[-4000:],
            stderr_tail=stderr[-4000:],
        )

    # ---- baseline ---------------------------------------------------------

    def capture_baseline(self, commit_sha: str | None = None, cwd: Path | str | None = None) -> Baseline | None:
        """Measure what the checks do at a commit, before any agent touches it.

        Returns None when there is nothing to measure - no commit, or no recorded
        commands - rather than storing an empty baseline that would later read as
        "everything was green here".
        """
        path = Path(cwd) if cwd else Path(self.project.repo_path)
        commit_sha = commit_sha or gitutil.head_sha(path)
        if not commit_sha or not self.commands():
            return None

        run = self.run_checks(path)
        return self.store.record_baseline(
            self.project.id,
            commit_sha,
            failing=run.failing,
            totals={"checks": len(run.checks), "failed": sum(1 for c in run.checks if not c.passed)},
            duration_seconds=run.seconds,
        )

    def baseline_for(self, task: Task) -> Baseline | None:
        """The baseline a task should be judged against.

        Its own base commit first - a task's diff and its baseline must refer to
        the same starting point. The project's latest is a documented fallback, not
        an equivalent: comparing against a different commit can blame a task for
        someone else's breakage, so the outcome records which was used.
        """
        if task.base_commit and self.store.has_baseline(self.project.id, task.base_commit):
            return self.store.baseline_for_commit(self.project.id, task.base_commit)
        return self.store.latest_baseline(self.project.id)

    # ---- the judgement ----------------------------------------------------

    def verify_task(
        self,
        task: Task,
        run_id: int | None = None,
        cwd: Path | str | None = None,
        commit_sha: str | None = None,
    ) -> VerificationOutcome:
        """Run a task's checks in its workspace and record what they mean.

        Records a verification row in every case, including the case where nothing
        could be checked: "we did not verify this" is a fact the merge gate needs,
        and leaving no row would let it read as "verified".
        """
        workspace = self.store.workspace_for_task(task.id)
        path = Path(cwd) if cwd else (Path(workspace.path) if workspace else None)
        if path is None:
            return self._record(
                task, CheckRun(), None, run_id, commit_sha,
                passed=False, reason="the task has no workspace to verify in",
            )
        return self._judge(task, path, run_id, commit_sha, VerificationKind.TASK)

    def verify_integration(
        self,
        task: Task,
        cwd: Path | str,
        run_id: int | None = None,
        commit_sha: str | None = None,
    ) -> VerificationOutcome:
        """The second gate: the same checks, run on the merged tree (section 11.4).

        Identical machinery on purpose. What differs is not how the suite is run
        but *where* - an integration branch carrying every other completed task -
        and therefore what a failure means: not that this change is wrong in
        itself, but that it does not survive contact with the others. Recording it
        under a distinct kind is what keeps those two answers separable, and what
        makes the second one re-runnable on its own.
        """
        return self._judge(task, Path(cwd), run_id, commit_sha, VerificationKind.INTEGRATION)

    def _judge(
        self,
        task: Task,
        path: Path,
        run_id: int | None,
        commit_sha: str | None,
        kind: VerificationKind,
    ) -> VerificationOutcome:
        if not self.commands():
            if self._untouched_read_only(task):
                # A task declared with no write scope, that changed nothing, has
                # nothing a check could prove or disprove. Passing it is exact,
                # not lenient: there is no change for "unverified" to be about.
                return self._record(
                    task, CheckRun(), None, run_id, commit_sha,
                    passed=True,
                    reason="read-only task made no changes; there is nothing to verify",
                    kind=kind,
                    flags={"no_checks": True, "read_only": True},
                )
            # No allowlist means nothing was proved. Reporting that as a pass would
            # make every task on an unconfigured project auto-complete.
            return self._record(
                task, CheckRun(), None, run_id, commit_sha,
                passed=False,
                reason=NO_CHECKS_REASON,
                kind=kind,
                flags={"no_checks": True},
            )

        # The task's own retry budget: a project that has decided its work is
        # worth two attempts has also decided its checks are.
        retries = task.max_retries if task.max_retries is not None else DEFAULT_CONFIRM_RETRIES
        checks = self.run_checks(path, confirm_retries=max(0, retries))
        baseline = self.baseline_for(task)
        commit_sha = commit_sha or gitutil.head_sha(path)

        if baseline is None:
            # Without a baseline the only defensible reading of a failure is that
            # it is this task's. Absolute green is the wrong bar, but it is the
            # only bar available, and the outcome says so.
            return self._record(
                task, checks, None, run_id, commit_sha,
                passed=checks.all_passed,
                newly_failing=checks.failing,
                reason="no baseline: judged against absolute green",
                kind=kind,
            )

        split = baseline.classify(checks.failing)
        return self._record(
            task, checks, baseline, run_id, commit_sha,
            passed=not split["newly_failing"],
            newly_failing=split["newly_failing"],
            still_failing=split["still_failing"],
            newly_passing=split["newly_passing"],
            reason="",
            kind=kind,
        )

    # A note on where flakes are *not* subtracted: `checks.failing` already
    # excludes them, so they never reach `classify` and never appear in
    # newly_failing. They are recorded separately because "unstable" is a real
    # answer, distinct from both "broken" and "fine".

    def _untouched_read_only(self, task: Task) -> bool:
        """Declared with no write scope, and its branch holds no work of its own.

        Declared, not inferred: a code task whose agent simply did nothing must
        not complete for want of checks. And the branch is asked rather than the
        run, because commits are what the integration gate would merge.
        """
        if any(s.mode is ScopeMode.WRITE for s in self.store.list_scope(task.id)):
            return False
        if not task.branch or not task.base_commit:
            return False
        try:
            return gitutil.rev_parse(self.project.repo_path, task.branch) == task.base_commit
        except gitutil.GitError:
            return False

    def _record(
        self,
        task: Task,
        checks: CheckRun,
        baseline: Baseline | None,
        run_id: int | None,
        commit_sha: str | None,
        passed: bool,
        newly_failing: list[str] | None = None,
        still_failing: list[str] | None = None,
        newly_passing: list[str] | None = None,
        reason: str = "",
        kind: VerificationKind = VerificationKind.TASK,
        flags: dict[str, bool] | None = None,
    ) -> VerificationOutcome:
        detail = checks.as_dict()
        if reason:
            detail["reason"] = reason
        detail.update(flags or {})
        record = self.store.record_verification(
            task.id,
            kind,
            run_id=run_id,
            baseline_id=baseline.id if baseline else None,
            commit_sha=commit_sha,
            passed=passed,
            newly_failing=newly_failing or [],
            still_failing=still_failing or [],
            newly_passing=newly_passing or [],
            flaky=checks.flaky,
            duration_seconds=checks.seconds,
            detail=detail,
        )
        return VerificationOutcome(
            task_id=task.id,
            passed=passed,
            run=checks,
            newly_failing=newly_failing or [],
            still_failing=still_failing or [],
            newly_passing=newly_passing or [],
            flaky=checks.flaky,
            baseline=baseline,
            record=record,
            reason=reason,
            no_checks=bool((flags or {}).get("no_checks")) and not passed,
        )
