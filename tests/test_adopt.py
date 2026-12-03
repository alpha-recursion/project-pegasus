"""Adopting a conversation's working-tree changes as a task.

Each test states one rule from `pegasus/adopt.py` or the plan it came from, and
drives real git: the working tree, the task worktree, the commit and the merge
are all real, because the bugs worth catching here are in how git behaves -
renames, deletions, untracked files, a branch that is not main.

The first rule is the one every test checks in passing: **the person's working
tree is read, never written.**
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from pegasus import adopt as adopt_mod, gitutil, locks
from pegasus.adopt import AdoptError, Pick
from pegasus.enums import RiskTier, ScopeMode, StopIntent, TaskState, VerificationKind
from pegasus.integrate import IntegrationGate
from pegasus.lifecycle import can_transition
from pegasus.pipeline import PipelineError, TaskPipeline
from pegasus.prompt import build_task_prompt
from pegasus.reconcile import reconcile
from pegasus.verify import VerificationRunner


@pytest.fixture(autouse=True)
def _home(pegasus_home):
    """Worktrees and locks live under PEGASUS_HOME; every test gets its own."""
    return pegasus_home


@pytest.fixture
def thread(store, checked_project):
    return store.create_thread(checked_project.id, "chat")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def snapshot(repo: Path) -> tuple[bytes, dict[str, bytes]]:
    """`git status` and the bytes of every file: what "untouched" means."""
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain=v2", "--untracked-files=all", "-z"],
        check=True,
        capture_output=True,
    ).stdout
    files = {
        p.relative_to(repo).as_posix(): p.read_bytes()
        for p in sorted(repo.rglob("*"))
        if p.is_file() and ".git" not in p.relative_to(repo).parts
    }
    return status, files


def write(repo: Path, rel: str, text: str | bytes) -> None:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        target.write_bytes(text)
    else:
        target.write_text(text, encoding="utf-8")


def grant(store, thread, glob: str = "src/**") -> None:
    store.grant_thread_scope(thread.id, glob, ScopeMode.WRITE, granted_by="test")


def adopt(store, project, thread, *paths: str, title: str = "adopted change", **kw):
    return adopt_mod.adopt(
        store, project, thread, title=title, picks=[Pick(p) for p in paths], by="tester", **kw
    )


def committed_files(repo: Path, commit: str) -> set[str]:
    return set(git(repo, "show", "--name-only", "--format=", commit).splitlines())


def task_count(store, project) -> int:
    return len(store.list_tasks(project.id))


# ---------------------------------------------------------------------------
# What adopting does
# ---------------------------------------------------------------------------


def test_adopting_commits_the_selection_on_a_task_branch_and_leaves_the_tree_alone(
    store, checked_project, checked_repo, thread
):
    grant(store, thread)
    write(checked_repo, "src/new.py", "print('new')\n")
    write(checked_repo, "src/keep.txt", "edited\n")
    head = gitutil.head_sha(checked_repo)
    before = snapshot(checked_repo)

    adopted = adopt(store, checked_project, thread, "src/new.py", "src/keep.txt")

    task = adopted.task
    assert task.state is TaskState.VERIFYING
    assert task.origin_thread_id == thread.id
    assert task.risk_tier is RiskTier.LOW
    # Branched from the person's HEAD, so the diff and its base agree.
    assert task.base_commit == head
    assert git(checked_repo, "rev-parse", f"{adopted.commit}^") == head
    assert committed_files(checked_repo, adopted.commit) == {"src/new.py", "src/keep.txt"}
    # A neutral author, and a message that says what nobody can know.
    assert git(checked_repo, "log", "-1", "--format=%an", adopted.commit) == adopt_mod.ADOPT_AUTHOR
    message = git(checked_repo, "log", "-1", "--format=%B", adopted.commit)
    assert thread.ref in message and "not attributable" in message
    # The rule every other test leans on: nothing in the repository changed.
    assert snapshot(checked_repo) == before


def test_the_task_worktree_lives_under_pegasus_home(store, checked_project, checked_repo, thread, pegasus_home):
    grant(store, thread)
    write(checked_repo, "src/new.py", "x = 1\n")

    adopted = adopt(store, checked_project, thread, "src/new.py")

    workspace = store.workspace_for_task(adopted.task.id)
    assert Path(workspace.path).is_relative_to(pegasus_home)
    assert (Path(workspace.path) / "src" / "new.py").read_text(encoding="utf-8") == "x = 1\n"


def test_a_low_risk_adoption_settles_all_the_way_to_completed(
    store, checked_project, checked_repo, thread
):
    grant(store, thread)
    write(checked_repo, "src/new.py", "print('new')\n")
    adopted = adopt(store, checked_project, thread, "src/new.py")

    result = TaskPipeline(store, checked_project).settle(adopted.task, install=False)

    assert result.task.state is TaskState.COMPLETED
    assert result.integration is not None and result.integration.passed
    kinds = {v.kind for v in store.list_verifications(adopted.task.id)}
    assert kinds == {VerificationKind.TASK, VerificationKind.INTEGRATION}
    assert (IntegrationGate(store, checked_project).workspace_path() / "src" / "new.py").exists()


def test_a_file_outside_the_grants_widens_scope_by_that_path_and_forces_review(
    store, checked_project, checked_repo, thread
):
    grant(store, thread, "docs/**")
    write(checked_repo, "src/new.py", "print('new')\n")

    adopted = adopt(store, checked_project, thread, "src/new.py")

    assert adopted.widened == ["src/new.py"]
    task = store.get_task_by_id(adopted.task.id)
    assert task.risk_tier is RiskTier.MEDIUM
    scope = {(s.path_glob, s.mode) for s in store.list_scope(task.id)}
    assert ("src/new.py", ScopeMode.WRITE) in scope
    assert ("docs/**", ScopeMode.WRITE) in scope

    pipeline = TaskPipeline(store, checked_project)
    result = pipeline.settle(task, install=False)
    assert result.task.state is TaskState.REVIEWING
    assert not result.review.approved and result.review.required_human
    # A review waiting on a person always says why: here, and in the history.
    assert "declared MEDIUM" in result.review.notes
    message = git(checked_repo, "log", "-1", "--format=%B", adopted.commit)
    assert "Scope widened" in message and "src/new.py" in message

    pipeline.approve(store.get_task_by_id(task.id), approved_by="tester", install=False)
    assert store.get_task_by_id(task.id).state is TaskState.COMPLETED


def test_a_sensitive_path_is_escalated_by_the_same_rule_the_gate_uses(
    store, checked_project, checked_repo, thread
):
    grant(store, thread, "**")
    write(checked_repo, "db/migrations/0001_init.sql", "create table t (id int);\n")

    shown = adopt_mod.preview(store, checked_project, thread)
    assert shown.risk.tier is RiskTier.HIGH
    assert any("migration" in r for r in shown.approval_reasons)

    adopted = adopt(store, checked_project, thread, "db/migrations/0001_init.sql")
    result = TaskPipeline(store, checked_project).settle(adopted.task, install=False)
    assert result.task.state is TaskState.REVIEWING
    assert result.review.risk_tier is RiskTier.HIGH


def test_commits_the_branch_carries_beyond_main_are_named_and_force_review(
    store, checked_project, checked_repo, thread
):
    git(checked_repo, "checkout", "-q", "-b", "feature")
    write(checked_repo, "src/feature.txt", "feature work\n")
    git(checked_repo, "add", "src/feature.txt")
    git(checked_repo, "commit", "-q", "-m", "feature: groundwork")
    grant(store, thread)
    write(checked_repo, "src/keep.txt", "edited on the feature branch\n")

    shown = adopt_mod.preview(store, checked_project, thread)
    assert shown.riders_total == 1 and shown.riders[0].subject == "feature: groundwork"
    assert shown.needs_approval

    adopted = adopt(store, checked_project, thread, "src/keep.txt")
    assert adopted.riders == 1
    pipeline = TaskPipeline(store, checked_project)
    result = pipeline.settle(adopted.task, install=False)
    assert result.task.state is TaskState.REVIEWING
    # The reviewer is told what the diff cannot show them.
    assert "merging also brings 1 commit(s) not on main" in result.review.notes
    assert "feature: groundwork" in result.review.notes

    pipeline.approve(store.get_task_by_id(adopted.task.id), approved_by="tester", install=False)
    integration = IntegrationGate(store, checked_project).workspace_path()
    assert store.get_task_by_id(adopted.task.id).state is TaskState.COMPLETED
    assert (integration / "src" / "feature.txt").exists()


def test_deletions_renames_nested_new_files_and_binaries_all_carry_over(
    store, checked_project, checked_repo, thread
):
    grant(store, thread, "**")
    (checked_repo / "src" / "keep.txt").unlink()
    (checked_repo / "docs").mkdir(exist_ok=True)
    git(checked_repo, "mv", "README.md", "docs/README.md")
    write(checked_repo, "src/pkg/deep/mod.py", "VALUE = 1\n")
    blob = bytes(range(256)) * 4
    write(checked_repo, "src/pkg/blob.bin", blob)
    before = snapshot(checked_repo)

    shown = adopt_mod.preview(store, checked_project, thread)
    by_path = {c.path: c for c in shown.files}
    assert by_path["docs/README.md"].change == "R"
    assert by_path["docs/README.md"].orig_path == "README.md"
    assert by_path["src/keep.txt"].change == "D"

    adopted = adopt(
        store, checked_project, thread,
        "src/keep.txt", "docs/README.md", "src/pkg/deep/mod.py", "src/pkg/blob.bin",
    )

    tree = set(git(checked_repo, "ls-tree", "-r", "--name-only", adopted.commit).splitlines())
    assert "src/keep.txt" not in tree and "README.md" not in tree
    assert {"docs/README.md", "src/pkg/deep/mod.py", "src/pkg/blob.bin"} <= tree
    shown_blob = subprocess.run(
        ["git", "-C", str(checked_repo), "show", f"{adopted.commit}:src/pkg/blob.bin"],
        check=True, capture_output=True,
    ).stdout
    assert shown_blob == blob
    assert snapshot(checked_repo) == before


def test_a_path_with_brackets_is_scoped_literally(store, checked_project, checked_repo, thread):
    """`app/[id]/page.tsx` is an everyday Next.js path; `[` must not be a class."""
    grant(store, thread, "app/**")
    write(checked_repo, "app/[id]/page.tsx", "export default function Page() {}\n")

    adopted = adopt(store, checked_project, thread, "app/[id]/page.tsx")

    assert committed_files(checked_repo, adopted.commit) == {"app/[id]/page.tsx"}


def test_a_pre_existing_failure_is_not_blamed_on_the_adopted_change(
    store, checked_project, checked_repo, thread
):
    """Judged against a baseline (section 11.6), like every task."""
    write(checked_repo, "src/BROKEN.txt", "red before anybody chatted\n")
    git(checked_repo, "add", "src/BROKEN.txt")
    git(checked_repo, "commit", "-q", "-m", "already red")
    VerificationRunner(store, checked_project).capture_baseline()
    grant(store, thread)
    write(checked_repo, "src/new.py", "print('fine')\n")

    shown = adopt_mod.preview(store, checked_project, thread)
    assert shown.baseline == "exact"

    adopted = adopt(store, checked_project, thread, "src/new.py")
    result = TaskPipeline(store, checked_project).settle(adopted.task, install=False)

    assert result.verification.passed
    assert "tests/test_reports.py::test_totals" in result.verification.still_failing
    assert result.task.state is TaskState.COMPLETED


def test_a_failing_adoption_can_be_handed_to_an_agent_that_is_told_what_failed(
    store, checked_project, checked_repo, thread
):
    grant(store, thread)
    write(checked_repo, "src/BROKEN.txt", "breaks the check\n")
    adopted = adopt(store, checked_project, thread, "src/BROKEN.txt")
    pipeline = TaskPipeline(store, checked_project)

    result = pipeline.settle(adopted.task, install=False)
    task = store.get_task_by_id(adopted.task.id)
    assert task.state is TaskState.TEST_FAILURE
    assert result.stage == "verification"

    # No run ever folded a checkpoint, and the agent must still learn what failed.
    assert store.latest_checkpoint(task.id) is None
    prompt = build_task_prompt(
        store, task, store.workspace_for_task(task.id), None, project=checked_project
    )
    assert "Where this task stands" in prompt
    assert "tests/test_reports.py::test_totals" in prompt

    # "Hand to an agent" is the ordinary run path, which starts from READY.
    assert can_transition(TaskState.TEST_FAILURE, TaskState.ASSIGNED)
    ready = pipeline.prepare(task, install=False, provision=False)
    assert ready.state is TaskState.READY


def test_two_adoptions_of_different_files_from_one_conversation_both_succeed(
    store, checked_project, checked_repo, thread
):
    """Duplicates are judged by what an open task committed, not by its scope:
    both inherit `src/**`, and that must not make the second one a duplicate."""
    grant(store, thread)
    write(checked_repo, "src/a.py", "a = 1\n")
    first = adopt(store, checked_project, thread, "src/a.py", title="a")
    write(checked_repo, "src/b.py", "b = 1\n")

    second = adopt(store, checked_project, thread, "src/b.py", title="b")

    assert first.task.ref != second.task.ref
    assert [t.ref for t in store.tasks_for_thread(thread.id)] == [first.task.ref, second.task.ref]


def test_deleting_the_conversation_leaves_the_task_and_forgets_its_origin(
    store, checked_project, checked_repo, thread
):
    grant(store, thread)
    write(checked_repo, "src/new.py", "x = 1\n")
    adopted = adopt(store, checked_project, thread, "src/new.py")

    store.delete_thread(thread.id)

    task = store.get_task_by_id(adopted.task.id)
    assert task.origin_thread_id is None
    assert task.state is TaskState.VERIFYING


# ---------------------------------------------------------------------------
# What adopting refuses - and that a refusal leaves no task behind
# ---------------------------------------------------------------------------


def test_a_clean_tree_has_nothing_to_adopt(store, checked_project, thread):
    shown = adopt_mod.preview(store, checked_project, thread)
    assert not shown.available and "clean" in shown.reason

    with pytest.raises(AdoptError, match="no uncommitted change"):
        adopt(store, checked_project, thread, "src/keep.txt")
    assert task_count(store, checked_project) == 0


def test_an_empty_selection_and_a_blank_title_are_refused(store, checked_project, checked_repo, thread):
    write(checked_repo, "src/new.py", "x = 1\n")
    with pytest.raises(AdoptError) as empty:
        adopt_mod.adopt(store, checked_project, thread, title="t", picks=[])
    assert empty.value.status == 400
    with pytest.raises(AdoptError) as untitled:
        adopt(store, checked_project, thread, "src/new.py", title="  ")
    assert untitled.value.status == 400
    assert task_count(store, checked_project) == 0


def test_secrets_are_refused_even_when_selected(store, checked_project, checked_repo, thread):
    """The floor applies to widened scope too: `.env` never leaves the tree."""
    grant(store, thread, "**")
    write(checked_repo, ".env", "API_KEY=real-secret\n")

    shown = adopt_mod.preview(store, checked_project, thread)
    env = next(c for c in shown.files if c.path == ".env")
    assert env.refused and "protected" in env.refused
    assert ".env" not in shown.selected

    with pytest.raises(AdoptError, match="cannot be adopted"):
        adopt(store, checked_project, thread, ".env")
    assert task_count(store, checked_project) == 0


def test_a_merge_in_progress_is_refused(store, checked_project, checked_repo, thread):
    git(checked_repo, "checkout", "-q", "-b", "other")
    write(checked_repo, "src/keep.txt", "other side\n")
    git(checked_repo, "commit", "-q", "-am", "other")
    git(checked_repo, "checkout", "-q", "main")
    write(checked_repo, "src/keep.txt", "main side\n")
    git(checked_repo, "commit", "-q", "-am", "main")
    subprocess.run(["git", "-C", str(checked_repo), "merge", "other"], capture_output=True)
    assert gitutil.operation_in_progress(checked_repo) == "merge"

    shown = adopt_mod.preview(store, checked_project, thread)
    assert not shown.available and "merge" in shown.reason
    with pytest.raises(AdoptError, match="merge"):
        adopt(store, checked_project, thread, "src/keep.txt")
    assert task_count(store, checked_project) == 0


def test_a_repository_with_no_commits_is_refused(store, tmp_path, thread):
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q", "-b", "main")
    write(empty, "a.py", "x = 1\n")
    project = store.create_project(name="empty", repo_path=empty, default_branch="main")
    chat = store.create_thread(project.id, "chat")

    shown = adopt_mod.preview(store, project, chat)
    assert not shown.available and "no commits" in shown.reason
    with pytest.raises(AdoptError, match="no commits"):
        adopt(store, project, chat, "a.py")
    assert task_count(store, project) == 0


def test_the_same_file_is_not_adopted_twice_while_the_first_task_is_open(
    store, checked_project, checked_repo, thread
):
    grant(store, thread)
    write(checked_repo, "src/a.py", "a = 1\n")
    first = adopt(store, checked_project, thread, "src/a.py")
    write(checked_repo, "src/a.py", "a = 2\n")

    with pytest.raises(AdoptError) as duplicate:
        adopt(store, checked_project, thread, "src/a.py")
    assert duplicate.value.task_ref == first.task.ref
    assert task_count(store, checked_project) == 1

    # Once the first is settled, adopting the file again is ordinary.
    TaskPipeline(store, checked_project).settle(first.task, install=False)
    assert store.get_task_by_id(first.task.id).state is TaskState.COMPLETED
    again = adopt(store, checked_project, thread, "src/a.py")
    assert again.task.ref != first.task.ref


def test_a_file_edited_after_the_preview_is_refused(store, checked_project, checked_repo, thread):
    grant(store, thread)
    write(checked_repo, "src/a.py", "a = 1\n")
    shown = adopt_mod.preview(store, checked_project, thread)
    seen = next(c for c in shown.files if c.path == "src/a.py").fingerprint

    write(checked_repo, "src/a.py", "a = 1  # and then some more\n")

    with pytest.raises(AdoptError, match="changed since you reviewed it"):
        adopt_mod.adopt(
            store, checked_project, thread, title="t",
            picks=[Pick("src/a.py", fingerprint=seen, checked=True)],
        )
    assert task_count(store, checked_project) == 0


def test_a_head_that_moved_since_the_preview_is_refused(store, checked_project, checked_repo, thread):
    grant(store, thread)
    write(checked_repo, "src/a.py", "a = 1\n")
    shown = adopt_mod.preview(store, checked_project, thread)
    write(checked_repo, "src/other.txt", "committed meanwhile\n")
    git(checked_repo, "add", "src/other.txt")
    git(checked_repo, "commit", "-q", "-m", "meanwhile")

    with pytest.raises(AdoptError, match="HEAD moved"):
        adopt(store, checked_project, thread, "src/a.py", expected_head=shown.head)
    assert task_count(store, checked_project) == 0


def test_more_files_than_a_conversation_writes_is_refused(store, checked_project, thread):
    picks = [Pick(f"gen/{i}.js") for i in range(adopt_mod.MAX_ADOPT_FILES + 1)]
    with pytest.raises(AdoptError, match="generated output") as refused:
        adopt_mod.adopt(store, checked_project, thread, title="t", picks=picks)
    assert refused.value.status == 400
    assert task_count(store, checked_project) == 0


@pytest.mark.skipif(os.name == "nt", reason="Windows filenames cannot contain * or ?")
def test_a_glob_character_in_a_filename_is_refused(store, checked_project, checked_repo, thread):
    grant(store, thread, "**")
    write(checked_repo, "src/weird*.py", "x = 1\n")
    shown = adopt_mod.preview(store, checked_project, thread)
    weird = next(c for c in shown.files if c.path == "src/weird*.py")
    assert weird.refused and "*" in weird.refused


def test_a_symlink_is_refused(store, checked_project, checked_repo, thread):
    grant(store, thread, "**")
    try:
        os.symlink(checked_repo / "README.md", checked_repo / "src" / "link.md")
    except (OSError, NotImplementedError):
        pytest.skip("this platform or account cannot create symlinks")
    shown = adopt_mod.preview(store, checked_project, thread)
    link = next(c for c in shown.files if c.path == "src/link.md")
    assert link.refused and "link" in link.refused


def test_a_failure_after_the_task_exists_cancels_it_and_says_why(
    store, checked_project, checked_repo, thread, monkeypatch
):
    grant(store, thread)
    write(checked_repo, "src/new.py", "x = 1\n")

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(adopt_mod, "_materialize", boom)
    with pytest.raises(AdoptError) as failed:
        adopt(store, checked_project, thread, "src/new.py")

    assert failed.value.task_ref is not None
    assert "disk full" in str(failed.value)
    task = store.get_task(checked_project.id, failed.value.task_ref)
    assert task.state is TaskState.CANCELLED


def test_a_second_adoption_from_one_conversation_waits_its_turn(
    store, checked_project, checked_repo, thread
):
    """Two requests from one double click land on two worker threads."""
    grant(store, thread)
    write(checked_repo, "src/new.py", "x = 1\n")
    held = locks.adopt_lock(checked_project.name, thread.ref)
    held.acquire()
    try:
        with pytest.raises(AdoptError, match="already being adopted"):
            adopt(store, checked_project, thread, "src/new.py")
    finally:
        held.release()
    assert task_count(store, checked_project) == 0


def test_a_project_without_checks_stops_at_no_checks_and_settles_once_it_has_them(
    store, checked_project, checked_repo, thread
):
    """ "Nothing to check" is not a pass - on this path either."""
    from pegasus.enums import CheckKind, CommandSource
    from conftest import check_command

    for command in store.list_verification_commands(checked_project.id):
        store.conn.execute("DELETE FROM verification_command WHERE id = ?", (command.id,))
    grant(store, thread)
    write(checked_repo, "src/new.py", "x = 1\n")
    assert adopt_mod.preview(store, checked_project, thread).no_checks

    adopted = adopt(store, checked_project, thread, "src/new.py")
    pipeline = TaskPipeline(store, checked_project)
    pipeline.settle(adopted.task, install=False)
    assert store.get_task_by_id(adopted.task.id).state is TaskState.NO_CHECKS

    store.set_verification_command(
        checked_project.id, CheckKind.TEST, check_command(), source=CommandSource.CONFIGURED
    )
    pipeline.settle(adopted.task, install=False)
    assert store.get_task_by_id(adopted.task.id).state is TaskState.COMPLETED


# ---------------------------------------------------------------------------
# Stopping, crashing and queueing
# ---------------------------------------------------------------------------


def test_a_cancelled_adoption_is_never_merged(store, checked_project, checked_repo, thread):
    grant(store, thread)
    write(checked_repo, "src/new.py", "x = 1\n")
    adopted = adopt(store, checked_project, thread, "src/new.py")
    pipeline = TaskPipeline(store, checked_project)

    outcome = pipeline.request_stop(adopted.task, StopIntent.CANCEL, requested_by="tester")
    assert outcome.immediate
    task = store.get_task_by_id(adopted.task.id)
    assert task.state is TaskState.CANCELLED

    with pytest.raises(PipelineError):
        pipeline.settle(task, install=False)
    # And the gate refuses it on its own, whoever calls it.
    merged = IntegrationGate(store, checked_project).integrate(task, install=False)
    assert not merged.merged and "not merged" in merged.reason
    assert not gitutil.branch_exists(checked_repo, "pegasus/integration")


def test_a_stranded_adoption_is_reported_not_forced_and_settle_resumes_it(
    store, checked_project, checked_repo, thread
):
    """A settle process that died leaves VERIFYING with no run. Reconciliation
    has no legal repair for that and says so; running settle again is the fix."""
    grant(store, thread)
    write(checked_repo, "src/new.py", "x = 1\n")
    adopted = adopt(store, checked_project, thread, "src/new.py")

    report = reconcile(store, checked_project)

    assert any("no legal repair" in str(r) for r in report.repairs)
    assert store.get_task_by_id(adopted.task.id).state is TaskState.VERIFYING
    TaskPipeline(store, checked_project).settle(adopted.task, install=False)
    assert store.get_task_by_id(adopted.task.id).state is TaskState.COMPLETED


def test_an_approval_queued_behind_another_gate_is_finished_by_settle(
    store, checked_project, checked_repo, thread
):
    grant(store, thread, "docs/**")
    write(checked_repo, "src/new.py", "x = 1\n")
    adopted = adopt(store, checked_project, thread, "src/new.py")  # widened: needs approval
    pipeline = TaskPipeline(store, checked_project)
    pipeline.settle(adopted.task, install=False)
    task = store.get_task_by_id(adopted.task.id)
    assert task.state is TaskState.REVIEWING

    other = locks.integration_lock(checked_project.name)
    other.acquire(holder={"task": "T-999"})
    try:
        with pytest.raises(locks.LockBusy, match="T-999"):
            pipeline.approve(task, approved_by="tester", install=False, wait=0)
    finally:
        other.release()
    # The approval stood; only the merge waited.
    assert store.latest_review(task.id).approved
    assert store.get_task_by_id(task.id).state is TaskState.REVIEWING

    pipeline.settle(task, install=False)
    assert store.get_task_by_id(task.id).state is TaskState.COMPLETED


def test_settle_refuses_a_task_nobody_has_approved(store, checked_project, checked_repo, thread):
    grant(store, thread, "docs/**")
    write(checked_repo, "src/new.py", "x = 1\n")
    adopted = adopt(store, checked_project, thread, "src/new.py")
    pipeline = TaskPipeline(store, checked_project)
    pipeline.settle(adopted.task, install=False)

    refusal = pipeline.settle_refusal(adopted.task)
    assert refusal and "approve" in refusal
    with pytest.raises(PipelineError, match="approve"):
        pipeline.settle(adopted.task, install=False)
