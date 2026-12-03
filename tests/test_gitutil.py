from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from pegasus import gitutil
from pegasus.gitutil import GitError


def run(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def write(repo: Path, name: str, text: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def commit(repo: Path, message: str) -> str:
    run(repo, "add", "-A")
    run(repo, "commit", "-m", message)
    return gitutil.head_sha(repo)


# --- identity --------------------------------------------------------------


def test_detects_repository_and_non_repository(git_repo: Path, tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert gitutil.is_repo(git_repo)
    assert not gitutil.is_repo(plain)


def test_is_repo_survives_a_missing_directory(tmp_path: Path):
    assert not gitutil.is_repo(tmp_path / "does-not-exist")


def test_repo_root_from_a_subdirectory(git_repo: Path):
    nested = git_repo / "src" / "deep"
    nested.mkdir(parents=True)
    assert gitutil.repo_root(nested) == git_repo.resolve()


def test_default_branch_and_head(git_repo: Path):
    assert gitutil.default_branch(git_repo) == "main"
    assert gitutil.current_branch(git_repo) == "main"
    assert len(gitutil.head_sha(git_repo)) == 40
    assert gitutil.has_commits(git_repo)


def test_empty_repository_reports_no_head(tmp_path: Path):
    repo = tmp_path / "empty"
    repo.mkdir()
    run(repo, "init", "-b", "main")
    assert gitutil.has_commits(repo) is False
    assert gitutil.head_sha(repo) is None
    assert gitutil.recent_commits(repo) == []


def test_branch_and_commit_existence(git_repo: Path):
    assert gitutil.branch_exists(git_repo, "main")
    assert not gitutil.branch_exists(git_repo, "nope")
    assert gitutil.commit_exists(git_repo, "HEAD")
    assert not gitutil.commit_exists(git_repo, "deadbeef")


def test_failed_command_reports_what_ran(git_repo: Path):
    with pytest.raises(GitError) as excinfo:
        gitutil.rev_parse(git_repo, "no-such-ref")
    assert "rev-parse" in str(excinfo.value)


# --- status ----------------------------------------------------------------


def test_clean_repository(git_repo: Path):
    st = gitutil.status(git_repo)
    assert st.branch == "main"
    assert not st.is_dirty
    assert st.changed_paths == []


def test_status_separates_staged_unstaged_and_untracked(git_repo: Path):
    write(git_repo, "staged.txt", "a")
    run(git_repo, "add", "staged.txt")
    write(git_repo, "README.md", "modified\n")
    write(git_repo, "untracked.txt", "u")

    st = gitutil.status(git_repo)
    assert st.staged == ["staged.txt"]
    assert st.unstaged == ["README.md"]
    assert st.untracked == ["untracked.txt"]
    assert st.is_dirty
    assert st.changed_paths == ["README.md", "staged.txt", "untracked.txt"]


def test_untracked_file_alone_counts_as_dirty(git_repo: Path):
    """An agent that created a file but never staged it has still changed the
    workspace; a handoff that ignored it would lose the work."""
    write(git_repo, "new.py", "print('x')\n")
    assert gitutil.status(git_repo).is_dirty
    assert not gitutil.is_clean(git_repo)


def test_status_handles_paths_with_spaces_and_unicode(git_repo: Path):
    write(git_repo, "reports page/pagina ñ.txt", "x")
    st = gitutil.status(git_repo)
    assert st.untracked == ["reports page/pagina ñ.txt"]


def test_status_reports_renames_with_original_path(git_repo: Path):
    write(git_repo, "old.txt", "content that is long enough to match on rename\n" * 5)
    commit(git_repo, "add old")
    run(git_repo, "mv", "old.txt", "new.txt")

    st = gitutil.status(git_repo)
    entry = next(f for f in st.tracked if f.path == "new.txt")
    assert entry.index == "R"
    assert entry.orig_path == "old.txt"


def test_status_reports_ahead_behind(git_repo: Path, tmp_path: Path):
    upstream = tmp_path / "upstream.git"
    run(git_repo, "init", "--bare", str(upstream))
    run(git_repo, "remote", "add", "origin", str(upstream))
    run(git_repo, "push", "-u", "origin", "main")

    write(git_repo, "local.txt", "x")
    commit(git_repo, "local only")

    st = gitutil.status(git_repo)
    assert st.upstream == "origin/main"
    assert (st.ahead, st.behind) == (1, 0)


def test_detached_head_is_reported(git_repo: Path):
    write(git_repo, "a.txt", "a")
    first = commit(git_repo, "first")
    write(git_repo, "b.txt", "b")
    commit(git_repo, "second")
    run(git_repo, "checkout", "--detach", first)

    st = gitutil.status(git_repo)
    assert st.detached and st.branch is None
    assert gitutil.is_detached(git_repo)


def test_conflicted_files_are_flagged(git_repo: Path):
    write(git_repo, "shared.txt", "base\n")
    base = commit(git_repo, "base")
    run(git_repo, "checkout", "-b", "other")
    write(git_repo, "shared.txt", "other\n")
    commit(git_repo, "other change")
    run(git_repo, "checkout", "main")
    write(git_repo, "shared.txt", "main\n")
    commit(git_repo, "main change")

    merge = subprocess.run(
        ["git", "-C", str(git_repo), "merge", "other"], capture_output=True, text=True
    )
    assert merge.returncode != 0

    st = gitutil.status(git_repo)
    assert st.conflicted == ["shared.txt"]


# --- commits ---------------------------------------------------------------


def test_recent_commits_are_newest_first(git_repo: Path):
    for i in range(3):
        write(git_repo, f"f{i}.txt", str(i))
        commit(git_repo, f"change {i}")

    commits = gitutil.recent_commits(git_repo, limit=3)
    assert [c.subject for c in commits] == ["change 2", "change 1", "change 0"]
    assert all(len(c.sha) == 40 for c in commits)
    assert commits[0].author_email == "test@example.com"


def test_recent_commits_scoped_to_a_path(git_repo: Path):
    write(git_repo, "src/api.py", "api")
    commit(git_repo, "touch api")
    write(git_repo, "docs/readme.md", "docs")
    commit(git_repo, "touch docs")

    scoped = gitutil.recent_commits(git_repo, limit=10, paths=["src"])
    assert [c.subject for c in scoped] == ["touch api"]


def test_commit_subject_containing_delimiters_survives(git_repo: Path):
    write(git_repo, "x.txt", "x")
    commit(git_repo, "fix: a|b, tab\there and 'quotes'")
    assert gitutil.recent_commits(git_repo, 1)[0].subject == "fix: a|b, tab\there and 'quotes'"


def test_commits_between_lists_only_branch_work(git_repo: Path):
    base = gitutil.head_sha(git_repo)
    run(git_repo, "checkout", "-b", "task/T-001")
    write(git_repo, "a.txt", "a")
    commit(git_repo, "task work 1")
    write(git_repo, "b.txt", "b")
    commit(git_repo, "task work 2")

    between = gitutil.commits_between(git_repo, base)
    assert [c.subject for c in between] == ["task work 2", "task work 1"]
    assert gitutil.commit_count(git_repo, base) == 2


def test_merge_base_and_ancestry(git_repo: Path):
    base = gitutil.head_sha(git_repo)
    run(git_repo, "checkout", "-b", "feature")
    write(git_repo, "f.txt", "f")
    tip = commit(git_repo, "feature work")

    assert gitutil.merge_base(git_repo, "main", "feature") == base
    assert gitutil.is_ancestor(git_repo, base, tip)
    assert not gitutil.is_ancestor(git_repo, tip, base)


# --- diff ------------------------------------------------------------------


def test_changed_files_reports_add_modify_delete(git_repo: Path):
    write(git_repo, "keep.txt", "keep")
    write(git_repo, "drop.txt", "drop")
    base = commit(git_repo, "base")

    write(git_repo, "keep.txt", "changed")
    (git_repo / "drop.txt").unlink()
    write(git_repo, "added.txt", "new")
    commit(git_repo, "work")

    changes = {c.path: c.change for c in gitutil.changed_files(git_repo, base, "HEAD")}
    assert changes == {"keep.txt": "M", "drop.txt": "D", "added.txt": "A"}


def test_diff_summary_counts_lines_per_file(git_repo: Path):
    write(git_repo, "a.txt", "one\ntwo\nthree\n")
    base = commit(git_repo, "base")
    write(git_repo, "a.txt", "one\ntwo\nthree\nfour\nfive\n")
    commit(git_repo, "add lines")

    summary = gitutil.diff_summary(git_repo, base, "HEAD")
    assert summary.paths == ["a.txt"]
    assert (summary.insertions, summary.deletions) == (2, 0)
    assert summary.churn == 2


def test_diff_summary_handles_binary_files(git_repo: Path):
    base = commit(git_repo, "base") if not gitutil.is_clean(git_repo) else gitutil.head_sha(git_repo)
    (git_repo / "blob.bin").write_bytes(bytes(range(256)))
    commit(git_repo, "add binary")

    summary = gitutil.diff_summary(git_repo, base, "HEAD")
    entry = next(f for f in summary.files if f.path == "blob.bin")
    assert (entry.insertions, entry.deletions) == (0, 0)
    assert entry.change == "A"


def test_diff_uses_merge_base_not_branch_tip(git_repo: Path):
    """`base...head` is what 'what did this task change' means once the base branch
    has moved on underneath it."""
    base = gitutil.head_sha(git_repo)
    run(git_repo, "checkout", "-b", "task")
    write(git_repo, "task.txt", "task work\n")
    commit(git_repo, "task work")

    run(git_repo, "checkout", "main")
    write(git_repo, "unrelated.txt", "someone else\n")
    commit(git_repo, "unrelated main work")

    summary = gitutil.diff_summary(git_repo, "main", "task")
    assert summary.paths == ["task.txt"]


def test_diff_text_is_truncated_to_protect_the_context_packet(git_repo: Path):
    base = gitutil.head_sha(git_repo)
    write(git_repo, "big.txt", "line\n" * 5000)
    commit(git_repo, "big change")

    text = gitutil.diff_text(git_repo, base, "HEAD", max_bytes=500)
    assert len(text) < 700
    assert "diff truncated" in text


def test_diff_text_untruncated_when_allowed(git_repo: Path):
    base = gitutil.head_sha(git_repo)
    write(git_repo, "small.txt", "hello\n")
    commit(git_repo, "small change")

    text = gitutil.diff_text(git_repo, base, "HEAD", max_bytes=None)
    assert "hello" in text and "truncated" not in text


def test_staged_diff(git_repo: Path):
    write(git_repo, "s.txt", "staged content\n")
    run(git_repo, "add", "s.txt")
    summary = gitutil.diff_summary(git_repo, staged=True)
    assert summary.paths == ["s.txt"]


# --- branches --------------------------------------------------------------


def test_create_and_delete_branch_without_checkout(git_repo: Path):
    sha = gitutil.create_branch(git_repo, "task/T-001")
    assert sha == gitutil.head_sha(git_repo)
    assert gitutil.current_branch(git_repo) == "main"  # not checked out
    assert "task/T-001" in gitutil.list_branches(git_repo)

    gitutil.delete_branch(git_repo, "task/T-001", force=True)
    assert not gitutil.branch_exists(git_repo, "task/T-001")


# --- worktrees -------------------------------------------------------------


def test_main_checkout_is_listed_as_a_worktree(git_repo: Path):
    worktrees = gitutil.list_worktrees(git_repo)
    assert [w.path for w in worktrees] == [git_repo.resolve()]
    assert worktrees[0].branch == "main"


def test_add_worktree_creates_an_isolated_branch_checkout(git_repo: Path, tmp_path: Path):
    target = tmp_path / "wt" / "T-001"
    created = gitutil.add_worktree(git_repo, target, "task/T-001")

    assert created.path == target.resolve()
    assert created.branch == "task/T-001"
    assert (target / "README.md").exists()
    # It is a real, independent checkout that shares .git with the main repo.
    assert gitutil.is_same_repo(git_repo, target)
    assert gitutil.current_branch(target) == "task/T-001"
    assert {w.branch for w in gitutil.list_worktrees(git_repo)} == {"main", "task/T-001"}


def test_worktrees_do_not_see_each_others_changes(git_repo: Path, tmp_path: Path):
    """The isolation the design depends on: two agents, two workspaces."""
    a = gitutil.add_worktree(git_repo, tmp_path / "wt" / "a", "task/A").path
    b = gitutil.add_worktree(git_repo, tmp_path / "wt" / "b", "task/B").path

    write(a, "only-in-a.txt", "a")
    commit(a, "work in a")

    assert not (b / "only-in-a.txt").exists()
    assert gitutil.is_clean(b)
    assert gitutil.head_sha(a) != gitutil.head_sha(b)


def test_add_worktree_refuses_a_non_empty_directory(git_repo: Path, tmp_path: Path):
    target = tmp_path / "occupied"
    target.mkdir()
    (target / "something.txt").write_text("x", encoding="utf-8")
    with pytest.raises(GitError, match="not empty"):
        gitutil.add_worktree(git_repo, target, "task/T-002")


def test_one_branch_cannot_be_checked_out_twice(git_repo: Path, tmp_path: Path):
    """Two agents committing to one branch is the collision worktrees prevent."""
    gitutil.add_worktree(git_repo, tmp_path / "wt" / "first", "task/shared")
    with pytest.raises(GitError):
        gitutil.add_worktree(git_repo, tmp_path / "wt" / "second", "task/shared")


def test_add_worktree_reuses_an_existing_branch(git_repo: Path, tmp_path: Path):
    gitutil.create_branch(git_repo, "task/existing")
    created = gitutil.add_worktree(git_repo, tmp_path / "wt" / "e", "task/existing")
    assert created.branch == "task/existing"


def test_remove_worktree_deregisters_and_deletes(git_repo: Path, tmp_path: Path):
    target = tmp_path / "wt" / "gone"
    gitutil.add_worktree(git_repo, target, "task/gone")
    gitutil.remove_worktree(git_repo, target)

    assert not target.exists()
    assert gitutil.find_worktree(git_repo, target) is None
    # The branch survives the workspace, so the work stays inspectable.
    assert gitutil.branch_exists(git_repo, "task/gone")


def test_dirty_worktree_needs_force_to_remove(git_repo: Path, tmp_path: Path):
    """Uncommitted agent work is what a checkpoint preserves; removing it must be
    deliberate."""
    target = tmp_path / "wt" / "dirty"
    gitutil.add_worktree(git_repo, target, "task/dirty")
    write(target, "wip.txt", "half-finished")

    with pytest.raises(GitError):
        gitutil.remove_worktree(git_repo, target)
    gitutil.remove_worktree(git_repo, target, force=True)
    assert not target.exists()


def test_deleted_worktree_directory_is_prunable_then_pruned(git_repo: Path, tmp_path: Path):
    """Startup reconciliation looks for exactly this: a registration with no
    directory behind it."""
    import shutil

    target = tmp_path / "wt" / "orphan"
    gitutil.add_worktree(git_repo, target, "task/orphan")
    shutil.rmtree(target)

    found = gitutil.find_worktree(git_repo, target)
    assert found is not None and not found.exists
    assert found.prunable

    gitutil.prune_worktrees(git_repo)
    assert gitutil.find_worktree(git_repo, target) is None


# --- composite snapshot ----------------------------------------------------


def test_capture_state_is_json_safe_and_describes_the_workspace(git_repo: Path):
    import json

    base = gitutil.head_sha(git_repo)
    run(git_repo, "checkout", "-b", "task/T-009")
    write(git_repo, "done.txt", "committed work\n")
    commit(git_repo, "committed work")
    write(git_repo, "wip.txt", "uncommitted work\n")

    state = gitutil.capture_state(git_repo, base=base)
    json.dumps(state)  # must survive the trip into checkpoint.git_state

    assert state["branch"] == "task/T-009"
    assert state["dirty"] is True
    assert state["untracked"] == ["wip.txt"]
    assert state["base_commit"] == base
    assert state["diff"]["files"][0]["path"] == "done.txt"
    assert state["commits_since_base"][0].endswith("committed work")


def test_capture_state_without_a_base_skips_the_diff(git_repo: Path):
    state = gitutil.capture_state(git_repo)
    assert state["base_commit"] is None
    assert "diff" not in state
