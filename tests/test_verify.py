"""The verification engine: what decides a task is done.

The rule under test throughout is that verification is judged against a captured
baseline, never against absolute green (README section 11.6). A target repository
that is already red must not fail every task forever, and a task must not be
credited with a pass it never earned.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from pegasus.enums import CheckKind, CommandSource, ScopeMode, VerificationKind
from pegasus.verify import CheckResult, VerificationRunner, check_id, parse_failures
from pegasus.worktree import WorktreeManager

from conftest import check_command

# `checked_repo`, `checked_project` and `check_command` live in conftest.py: three
# test modules need the same steerable check, and building it once per session
# rather than once per test is most of what keeps this suite under four minutes.


@pytest.fixture
def runner(store, checked_project):
    return VerificationRunner(store, checked_project)


def task_with_workspace(store, project, pegasus_home, title="reports"):
    task = store.create_task(project.id, title, scope=[("src/**", ScopeMode.WRITE)])
    WorktreeManager(store, project).acquire(task, install=False)
    return store.get_task_by_id(task.id)


# --- failure identifiers ---------------------------------------------------


@pytest.mark.parametrize(
    "output,expected",
    [
        ("FAILED tests/test_a.py::test_b - AssertionError", "tests/test_a.py::test_b"),
        ("    --- FAIL: TestThing (0.00s)", "TestThing"),
        ("test reports::totals ... FAILED", "reports::totals"),
        ("  ✕ renders the totals (5 ms)", "renders the totals"),
    ],
)
def test_known_runners_name_their_failures(output, expected):
    assert parse_failures(CheckKind.TEST, "cmd", output) == [expected]


def test_an_unparseable_failure_still_counts_as_one():
    """Losing the signal because a runner phrases itself unusually would be worse
    than reporting it coarsely: the check itself becomes the unit of failure."""
    result = CheckResult(kind=CheckKind.TEST, command="make test", returncode=1, seconds=0.1)
    from pegasus.verify import CheckRun

    run = CheckRun(checks=[result])
    assert run.failing == [check_id(CheckKind.TEST, "make test")]


def test_a_passing_check_contributes_no_failures():
    from pegasus.verify import CheckRun

    run = CheckRun(checks=[CheckResult(CheckKind.TEST, "make test", returncode=0, seconds=0.1)])
    assert run.failing == [] and run.all_passed


# --- the allowlist ---------------------------------------------------------


def test_only_recorded_commands_run(store, checked_project, runner, checked_repo):
    """Commands are an allowlist discovered at init and overridable by a human
    (section 23.1). Nothing an agent writes into the repo can add one."""
    assert [c.command for c in runner.commands()] == [check_command()]
    result = runner.run_checks(checked_repo)
    assert len(result.checks) == 1


def test_a_disabled_command_does_not_run(store, checked_project, runner, checked_repo):
    store.conn.execute("UPDATE verification_command SET enabled = 0")
    assert runner.commands() == []
    assert runner.run_checks(checked_repo).checks == []


# --- baseline capture ------------------------------------------------------


def test_capturing_a_baseline_records_what_was_red_before_anyone_touched_it(
    store, checked_project, runner, checked_repo
):
    baseline = runner.capture_baseline()
    assert baseline is not None
    assert baseline.failing == []
    assert baseline.commit_sha and baseline.totals["checks"] == 1


def test_a_baseline_records_failures_that_were_already_there(
    store, checked_project, runner, checked_repo
):
    """The case the whole design exists for: a repository that is already red."""
    (checked_repo / "src" / "BROKEN.txt").write_text("x\n", encoding="utf-8")
    baseline = runner.capture_baseline()
    assert baseline.failing == ["tests/test_reports.py::test_totals"]


def test_no_commands_means_no_baseline_rather_than_an_empty_one(store, git_repo):
    """An empty baseline would later read as "everything was green here", which is
    a claim nobody measured."""
    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    assert VerificationRunner(store, project).capture_baseline() is None


# --- the judgement ---------------------------------------------------------


def test_a_task_that_breaks_a_previously_passing_check_is_blamed(
    store, checked_project, runner, pegasus_home
):
    runner.capture_baseline()
    task = task_with_workspace(store, checked_project, pegasus_home)
    (Path(store.workspace_for_task(task.id).path) / "src" / "BROKEN.txt").write_text("x\n")

    outcome = runner.verify_task(task)

    assert not outcome.passed
    assert outcome.newly_failing == ["tests/test_reports.py::test_totals"]


def test_a_check_that_was_already_red_does_not_blame_the_task(
    store, checked_project, runner, checked_repo, pegasus_home
):
    """Judged against the baseline, not against green: this is what makes the
    orchestrator usable on a real repository."""
    (checked_repo / "src" / "BROKEN.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(checked_repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(checked_repo), "commit", "-m", "known red"],
        check=True,
        capture_output=True,
    )
    runner.capture_baseline()
    task = task_with_workspace(store, checked_project, pegasus_home)

    outcome = runner.verify_task(task)

    assert outcome.passed
    assert outcome.still_failing == ["tests/test_reports.py::test_totals"]
    assert outcome.newly_failing == []


def test_fixing_something_incidentally_is_surfaced_not_discarded(
    store, checked_project, runner, checked_repo, pegasus_home
):
    (checked_repo / "src" / "BROKEN.txt").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(checked_repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(checked_repo), "commit", "-m", "known red"],
        check=True,
        capture_output=True,
    )
    runner.capture_baseline()
    task = task_with_workspace(store, checked_project, pegasus_home)
    (Path(store.workspace_for_task(task.id).path) / "src" / "BROKEN.txt").unlink()

    outcome = runner.verify_task(task)

    assert outcome.passed
    assert outcome.newly_passing == ["tests/test_reports.py::test_totals"]


def test_without_a_baseline_the_bar_is_absolute_green_and_it_says_so(
    store, checked_project, runner, pegasus_home
):
    """A weaker claim than a compared one, and the difference has to be visible."""
    task = task_with_workspace(store, checked_project, pegasus_home)
    outcome = runner.verify_task(task)

    assert outcome.passed and not outcome.compared
    assert "no baseline" in outcome.reason


def test_a_project_with_no_checks_does_not_pass_by_default(
    store, git_repo, pegasus_home
):
    """Otherwise every task on an unconfigured project would auto-complete, which
    is exactly the "the agent said it was done" failure the gate exists to stop."""
    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    task = task_with_workspace(store, project, pegasus_home)

    outcome = VerificationRunner(store, project).verify_task(task)

    assert not outcome.passed
    assert "no verification commands" in outcome.reason


def test_a_task_with_no_workspace_cannot_be_verified(store, checked_project, runner):
    task = store.create_task(checked_project.id, "homeless", scope=[("src/**", ScopeMode.WRITE)])
    outcome = runner.verify_task(task)
    assert not outcome.passed and "no workspace" in outcome.reason


def test_every_verification_is_recorded_including_the_ones_that_could_not_run(
    store, git_repo, pegasus_home
):
    """"We did not verify this" is a fact the merge gate needs; no row at all would
    read as "verified"."""
    project = store.create_project(name="bare", repo_path=git_repo, default_branch="main")
    task = task_with_workspace(store, project, pegasus_home)

    VerificationRunner(store, project).verify_task(task)

    records = store.list_verifications(task.id, VerificationKind.TASK)
    assert len(records) == 1 and records[0].passed is False


def test_verifications_accumulate_rather_than_overwrite(
    store, checked_project, runner, pegasus_home
):
    task = task_with_workspace(store, checked_project, pegasus_home)
    runner.verify_task(task)
    runner.verify_task(task)
    assert len(store.list_verifications(task.id)) == 2


def test_a_task_is_judged_against_its_own_base_commit(
    store, checked_project, runner, checked_repo, pegasus_home
):
    """A task's diff and its baseline must refer to the same starting point;
    comparing against a different commit can blame it for someone else's break."""
    baseline = runner.capture_baseline()
    task = task_with_workspace(store, checked_project, pegasus_home)

    assert task.base_commit == baseline.commit_sha
    assert runner.baseline_for(task).id == baseline.id


# --- confirming a failure by repeating it ----------------------------------

#: Fails the first time it runs and passes afterwards. The cheapest possible
#: stand-in for a genuinely unstable test.
FLAKY_SCRIPT = '''import pathlib, sys
marker = pathlib.Path("attempts.txt")
seen = int(marker.read_text()) if marker.exists() else 0
marker.write_text(str(seen + 1))
if seen == 0:
    print("FAILED tests/test_reports.py::test_wobbles - boom")
    sys.exit(1)
print("1 passed")
'''

#: Fails every time, however often it is asked.
STUBBORN_SCRIPT = '''import sys
print("FAILED tests/test_reports.py::test_broken - boom")
sys.exit(1)
'''


def with_script(store, project, pegasus_home, source: str, name: str, max_retries: int = 2):
    """A task whose only check is `source`, written into its own worktree."""
    task = store.create_task(
        project.id,
        "reports",
        scope=[("src/**", ScopeMode.WRITE)],
        max_retries=max_retries,
    )
    WorktreeManager(store, project).acquire(task, install=False)
    workspace = store.workspace_for_task(task.id)
    (Path(workspace.path) / name).write_text(source, encoding="utf-8")
    store.conn.execute("DELETE FROM verification_command")
    store.set_verification_command(
        project.id,
        CheckKind.TEST,
        f'"{sys.executable}" {name}',
        source=CommandSource.CONFIGURED,
    )
    return store.get_task_by_id(task.id)


def test_a_check_that_fails_then_passes_is_flaky_not_a_regression(
    store, checked_project, runner, pegasus_home
):
    """The whole point: nothing about the workspace changed between attempts, so a
    different answer means the check is unstable rather than that the code is."""
    task = with_script(store, checked_project, pegasus_home, FLAKY_SCRIPT, "flaky.py")

    outcome = runner.verify_task(task)

    assert outcome.passed
    assert outcome.flaky == ["tests/test_reports.py::test_wobbles"]
    assert outcome.newly_failing == []


def test_a_flake_is_recorded_on_the_verification_row(
    store, checked_project, runner, pegasus_home
):
    """"Unstable" is a real answer, distinct from both "broken" and "fine", so it
    is kept rather than rounded to one of them."""
    task = with_script(store, checked_project, pegasus_home, FLAKY_SCRIPT, "flaky.py")
    runner.verify_task(task)

    record = store.latest_verification(task.id)
    assert record.flaky == ["tests/test_reports.py::test_wobbles"]
    assert record.passed is True


def test_a_failure_that_repeats_is_confirmed_and_blames_the_task(
    store, checked_project, runner, pegasus_home
):
    task = with_script(store, checked_project, pegasus_home, STUBBORN_SCRIPT, "stubborn.py")

    outcome = runner.verify_task(task)

    assert not outcome.passed
    assert outcome.newly_failing == ["tests/test_reports.py::test_broken"]
    assert outcome.flaky == []


def test_the_retry_budget_is_the_tasks_own(store, checked_project, runner, pegasus_home):
    """A project that decided its work is worth two attempts decided its checks
    are. A task allowed none gets none, and its first failure stands."""
    task = with_script(
        store, checked_project, pegasus_home, FLAKY_SCRIPT, "flaky.py", max_retries=0
    )

    outcome = runner.verify_task(task)

    assert not outcome.passed
    assert outcome.flaky == []
    assert outcome.newly_failing == ["tests/test_reports.py::test_wobbles"]


def test_a_confirmed_failure_reports_how_many_attempts_it_took(
    store, checked_project, runner, pegasus_home
):
    task = with_script(store, checked_project, pegasus_home, STUBBORN_SCRIPT, "stubborn.py")
    runner.verify_task(task)

    check = store.latest_verification(task.id).detail["checks"][0]
    assert check["attempts"] == 3  # the original plus the task's two retries
    assert check["flaky"] is False


def test_a_timed_out_check_is_not_retried(store, checked_project, runner, checked_repo):
    """Repeating a command that already burned its whole budget spends the budget
    again to learn nothing."""
    store.conn.execute("DELETE FROM verification_command")
    store.set_verification_command(
        checked_project.id,
        CheckKind.TEST,
        f'"{sys.executable}" -c "import time; time.sleep(30)"',
        source=CommandSource.CONFIGURED,
        timeout_seconds=1,
    )

    result = runner.run_checks(checked_repo, confirm_retries=2)

    assert result.checks[0].timed_out
    assert result.checks[0].attempts == 1
    assert not result.checks[0].flaky


def test_a_checks_timeout_is_a_real_deadline(store, checked_project, runner, checked_repo):
    """`timeout_seconds` has to stop the work, not just describe it. It used to
    kill the shell and then block until the command finished on its own, so a
    one-second timeout on a thirty-second command took thirty seconds."""
    store.conn.execute("DELETE FROM verification_command")
    store.set_verification_command(
        checked_project.id,
        CheckKind.TEST,
        f'"{sys.executable}" -c "import time; time.sleep(30)"',
        source=CommandSource.CONFIGURED,
        timeout_seconds=1,
    )

    started = time.monotonic()
    result = runner.run_checks(checked_repo)
    elapsed = time.monotonic() - started

    assert result.checks[0].timed_out
    assert elapsed < 15, f"the deadline was not enforced: took {elapsed:.1f}s"


def test_a_baseline_is_measured_without_retries(store, checked_project, runner, pegasus_home):
    """A baseline records what the checks did here. Retrying would hide a check
    that is red-and-unstable, and every later run would then read as a regression."""
    task = with_script(store, checked_project, pegasus_home, FLAKY_SCRIPT, "flaky.py")
    workspace = store.workspace_for_task(task.id)

    baseline = runner.capture_baseline(cwd=workspace.path)

    assert baseline.failing == ["tests/test_reports.py::test_wobbles"]
