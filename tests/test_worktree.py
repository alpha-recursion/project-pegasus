from __future__ import annotations


import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from pegasus import gitutil
from pegasus.enums import ExitClass, WorkspaceState
from pegasus.worktree import WorktreeError, WorktreeManager, slugify


@pytest.fixture
def manager(store, project, pegasus_home):
    return WorktreeManager(store, project)


@pytest.fixture
def node_project(store, git_repo: Path, pegasus_home):
    """A project whose profile declares artifacts, caches, install and env
    templates - the full provisioning surface, without needing npm installed."""
    profile = {
        "languages": ["node"],
        "artifact_dirs": ["node_modules"],
        "cache_env": {"npm_config_cache": "npm"},
        "install_commands": [],
        "env_templates": [".env.example"],
        "requires_secrets": True,
    }
    (git_repo / ".env.example").write_text(
        "DATABASE_URL=postgres://localhost:5432/app\n"
        "API_SECRET=replace-me\n"
        "STRIPE_API_KEY=sk_live_realkey\n"
        "LOG_LEVEL=debug\n"
        "# a comment\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(git_repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(git_repo), "commit", "-m", "add env template"],
        check=True,
        capture_output=True,
    )
    proj = store.create_project(
        name="node-app", repo_path=git_repo, default_branch="main", provision_profile=profile
    )
    return WorktreeManager(store, proj)


def make_task(store, project, title="Fix reports page"):
    return store.create_task(project.id, title)


# --- naming ----------------------------------------------------------------


def test_slugify_is_branch_safe():
    assert slugify("Fix the Reports page!") == "fix-the-reports-page"
    assert slugify("   ") == ""
    assert len(slugify("x" * 200)) <= 40


def test_branch_name_leads_with_the_task_ref(manager, store, project):
    task = make_task(store, project, "Fix Reports page")
    assert manager.branch_name(task) == "pegasus/t-001-fix-reports-page"


def test_branch_prefix_is_configurable(manager, store, project):
    store.set_setting("branch_prefix", "agents")
    task = make_task(store, project)
    assert manager.branch_name(task).startswith("agents/")


def test_untitled_task_still_gets_a_branch(manager, store, project):
    task = make_task(store, project, "!!!")
    assert manager.branch_name(task) == "pegasus/t-001"


# --- provisioning ----------------------------------------------------------


def test_acquire_creates_an_isolated_checkout(manager, store, project, git_repo: Path):
    task = make_task(store, project)
    result = manager.acquire(task, install=False)

    ws = result.workspace
    path = Path(ws.path)
    assert not result.reused
    assert ws.state is WorkspaceState.READY
    assert path.exists() and (path / "README.md").exists()
    # Outside the target repo, as the design requires.
    assert not path.is_relative_to(git_repo)
    assert gitutil.current_branch(path) == "pegasus/t-001-fix-reports-page"
    assert gitutil.is_same_repo(git_repo, path)


def test_acquire_records_branch_and_base_on_the_task(manager, store, project, git_repo: Path):
    task = make_task(store, project)
    manager.acquire(task, install=False)

    task = store.get_task_by_id(task.id)
    assert task.branch == "pegasus/t-001-fix-reports-page"
    assert task.base_commit == gitutil.rev_parse(git_repo, "main")


def test_provisioning_cost_is_measured_not_guessed(manager, store, project):
    task = make_task(store, project)
    result = manager.acquire(task, install=False)
    ws = store.get_workspace(result.workspace.id)
    assert ws.provision_seconds is not None and ws.provision_seconds >= 0
    assert ws.disk_bytes and ws.disk_bytes > 0
    assert ws.provisioned_at is not None


def test_two_tasks_get_independent_workspaces(manager, store, project):
    a = manager.acquire(make_task(store, project, "backend"), install=False).workspace
    b = manager.acquire(make_task(store, project, "frontend"), install=False).workspace

    assert a.path != b.path
    (Path(a.path) / "only-a.txt").write_text("a", encoding="utf-8")
    assert not (Path(b.path) / "only-a.txt").exists()
    assert gitutil.is_clean(Path(b.path))


def test_a_task_cannot_hold_two_workspaces(manager, store, project):
    task = make_task(store, project)
    manager.acquire(task, install=False)
    with pytest.raises(WorktreeError, match="already occupies"):
        manager.acquire(task, install=False)


def test_unknown_base_is_refused_before_anything_is_created(manager, store, project):
    task = make_task(store, project)
    with pytest.raises(WorktreeError, match="does not exist"):
        manager.acquire(task, base="no-such-branch", install=False)
    assert store.list_workspaces(project.id) == []


def test_failed_worktree_creation_leaves_no_orphan_row(manager, store, project, tmp_path):
    """A row claiming a workspace that was never created would make reconciliation
    chase a directory that never existed."""
    task = make_task(store, project)
    path = manager.workspace_path(task)
    path.mkdir(parents=True)
    (path / "in-the-way.txt").write_text("x", encoding="utf-8")

    with pytest.raises(gitutil.GitError):
        manager.acquire(task, install=False)
    assert store.list_workspaces(project.id) == []


def test_acquire_from_an_explicit_base(manager, store, project, git_repo: Path):
    first = gitutil.head_sha(git_repo)
    (git_repo / "later.txt").write_text("later", encoding="utf-8")
    subprocess.run(["git", "-C", str(git_repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(git_repo), "commit", "-m", "later"], check=True, capture_output=True
    )

    task = make_task(store, project)
    result = manager.acquire(task, base=first, install=False)
    assert not (Path(result.workspace.path) / "later.txt").exists()


# --- scoped environment (section 11.2) -------------------------------------


def test_generated_env_never_copies_real_credentials(node_project, store, git_repo: Path):
    """The workaround this rule closes: copying the developer's .env into every
    agent workspace."""
    real_secret = "sk_live_THIS_MUST_NEVER_APPEAR"
    (git_repo / ".env").write_text(f"STRIPE_API_KEY={real_secret}\n", encoding="utf-8")

    task = make_task(store, node_project.project)
    result = node_project.acquire(task, install=False)
    generated = (Path(result.workspace.path) / ".env").read_text(encoding="utf-8")

    assert result.env_written
    assert real_secret not in generated
    assert "sk_live_realkey" not in generated  # not even the template's own value


def test_generated_env_scopes_secrets_but_keeps_addresses(node_project, store):
    task = make_task(store, node_project.project)
    result = node_project.acquire(task, install=False)
    values = dict(
        line.split("=", 1)
        for line in (Path(result.workspace.path) / ".env").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert values["API_SECRET"].startswith("pegasus-test-")
    assert values["STRIPE_API_KEY"].startswith("pegasus-test-")
    # Addresses and switches are not credentials, so the template value stands.
    assert values["LOG_LEVEL"] == "debug"
    assert values["DATABASE_URL"] == "postgres://localhost:5432/app"


def test_no_env_written_when_the_project_has_no_template(manager, store, project):
    task = make_task(store, project)
    result = manager.acquire(task, install=False)
    assert not result.env_written
    assert not (Path(result.workspace.path) / ".env").exists()


def test_build_env_strips_developer_secrets_and_redirects_caches(
    node_project, monkeypatch, tmp_path
):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "real-aws-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "real-token")
    monkeypatch.setenv("PATH", "/usr/bin")

    env = node_project.build_env(tmp_path)
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert "GITHUB_TOKEN" not in env
    assert env["PATH"] == "/usr/bin"
    # Shared cache, so parallel worktrees do not each re-download.
    assert env["npm_config_cache"].endswith("npm")
    assert Path(env["npm_config_cache"]).exists()


# --- install ---------------------------------------------------------------


def test_install_commands_run_in_the_worktree(store, git_repo: Path, pegasus_home):
    marker = "installed.txt"
    proj = store.create_project(
        "with-install",
        git_repo,
        "main",
        provision_profile={"install_commands": [f"git init --quiet dummy || echo x > {marker}"]},
    )
    manager = WorktreeManager(store, proj)
    result = manager.acquire(make_task(store, proj), install=True)

    assert len(result.steps) == 1
    assert result.steps[0].ok
    assert result.ok


def test_failing_install_is_reported_without_losing_the_worktree(store, git_repo: Path, pegasus_home):
    proj = store.create_project(
        "bad-install",
        git_repo,
        "main",
        provision_profile={"install_commands": ["exit 3"]},
    )
    manager = WorktreeManager(store, proj)
    result = manager.acquire(make_task(store, proj), install=True)

    assert not result.ok
    assert result.failed_steps[0].returncode == 3
    # The tree still exists: a failed install is diagnosable, not a reason to
    # discard the checkout.
    assert Path(result.workspace.path).exists()
    assert result.workspace.state is WorkspaceState.READY


def test_install_can_be_skipped(store, git_repo: Path, pegasus_home):
    proj = store.create_project(
        "skippable", git_repo, "main", provision_profile={"install_commands": ["exit 1"]}
    )
    manager = WorktreeManager(store, proj)
    result = manager.acquire(make_task(store, proj), install=False)
    assert result.steps == []
    assert result.ok


# --- reuse (the warm pool) -------------------------------------------------


def test_released_workspace_is_reused_for_the_next_task(manager, store, project):
    first = make_task(store, project, "first")
    original = manager.acquire(first, install=False).workspace
    manager.release(original.id)

    second = make_task(store, project, "second")
    result = manager.acquire(second, install=False)

    assert result.reused
    assert result.workspace.id == original.id
    assert gitutil.current_branch(Path(result.workspace.path)) == "pegasus/t-002-second"
    assert store.get_workspace(original.id).task_id == second.id


def test_artifact_dirs_do_not_block_reuse_and_survive_it(store, git_repo: Path, pegasus_home):
    """Artifact dirs are untracked by definition. If that counted as dirty, no Node
    or Python workspace would ever be reusable and the warm pool would never fire -
    yet keeping them populated is the entire saving."""
    proj = store.create_project(
        "reuse", git_repo, "main", provision_profile={"artifact_dirs": ["node_modules"]}
    )
    manager = WorktreeManager(store, proj)
    first = manager.acquire(make_task(store, proj, "first"), install=False).workspace
    path = Path(first.path)
    (path / "node_modules").mkdir()
    (path / "node_modules" / "dep.js").write_text("keep me", encoding="utf-8")
    manager.release(first.id)

    result = manager.acquire(make_task(store, proj, "second"), install=False)
    assert result.reused and Path(result.workspace.path) == path
    assert (path / "node_modules" / "dep.js").exists()


def test_a_stray_untracked_file_blocks_reuse(store, git_repo: Path, pegasus_home):
    """Anything outside the artifact dirs is somebody's work; `reset --hard` is not
    the orchestrator's call to make."""
    proj = store.create_project(
        "stray", git_repo, "main", provision_profile={"artifact_dirs": ["node_modules"]}
    )
    manager = WorktreeManager(store, proj)
    first = manager.acquire(make_task(store, proj, "first"), install=False).workspace
    (Path(first.path) / "stray.txt").write_text("leftover", encoding="utf-8")
    manager.release(first.id)

    result = manager.acquire(make_task(store, proj, "second"), install=False)
    assert not result.reused
    assert (Path(first.path) / "stray.txt").exists()


def test_a_modified_tracked_file_blocks_reuse(store, git_repo: Path, pegasus_home):
    proj = store.create_project("tracked", git_repo, "main")
    manager = WorktreeManager(store, proj)
    first = manager.acquire(make_task(store, proj, "first"), install=False).workspace
    (Path(first.path) / "README.md").write_text("edited by an agent", encoding="utf-8")
    manager.release(first.id)

    assert not manager.acquire(make_task(store, proj, "second"), install=False).reused


def test_reuse_skips_a_workspace_with_uncommitted_work(manager, store, project):
    """Dirty means somebody's unfinished work; a checkpoint preserves it, reuse
    would destroy it."""
    first = make_task(store, project, "first")
    original = manager.acquire(first, install=False).workspace
    manager.release(original.id)
    (Path(original.path) / "wip.txt").write_text("half done", encoding="utf-8")

    result = manager.acquire(make_task(store, project, "second"), install=False)
    assert not result.reused
    assert result.workspace.id != original.id


def test_reuse_skips_a_workspace_whose_directory_vanished(manager, store, project):
    import shutil

    original = manager.acquire(make_task(store, project, "first"), install=False).workspace
    manager.release(original.id)
    shutil.rmtree(original.path)

    result = manager.acquire(make_task(store, project, "second"), install=False)
    assert not result.reused


def test_reuse_can_be_refused(manager, store, project):
    original = manager.acquire(make_task(store, project, "first"), install=False).workspace
    manager.release(original.id)
    result = manager.acquire(make_task(store, project, "second"), install=False, reuse=False)
    assert not result.reused


# --- lifecycle -------------------------------------------------------------


def test_release_keeps_the_directory_for_inspection(manager, store, project):
    task = make_task(store, project)
    ws = manager.acquire(task, install=False).workspace
    released = manager.release(ws.id)

    assert released.state is WorkspaceState.RELEASED
    assert released.task_id is None
    assert Path(ws.path).exists()


def test_release_refuses_while_a_run_is_live(manager, store, project, agent):
    task = make_task(store, project)
    ws = manager.acquire(task, install=False).workspace
    run = store.start_run(task.id, agent.id, workspace_id=ws.id, pid=999)
    store.mark_run_running(run.id)

    with pytest.raises(WorktreeError, match="live run"):
        manager.release(ws.id)

    store.finish_run(run.id, ExitClass.SUCCESS)
    assert manager.release(ws.id).state is WorkspaceState.RELEASED


def test_reclaim_removes_the_tree_but_keeps_the_branch(manager, store, project, git_repo: Path):
    """Git owns the code; discarding a task's commits because its scratch directory
    aged out would be the orchestrator destroying work it does not own."""
    task = make_task(store, project)
    ws = manager.acquire(task, install=False).workspace
    manager.release(ws.id)
    reclaimed = manager.reclaim(ws.id)

    assert reclaimed.state is WorkspaceState.RECLAIMED
    assert not Path(ws.path).exists()
    assert gitutil.branch_exists(git_repo, ws.branch)
    assert gitutil.find_worktree(git_repo, ws.path) is None


def test_reclaim_can_delete_the_branch_when_asked(manager, store, project, git_repo: Path):
    ws = manager.acquire(make_task(store, project), install=False).workspace
    manager.release(ws.id)
    manager.reclaim(ws.id, delete_branch=True)
    assert not gitutil.branch_exists(git_repo, ws.branch)


def test_reclaim_needs_force_when_work_is_uncommitted(manager, store, project):
    ws = manager.acquire(make_task(store, project), install=False).workspace
    (Path(ws.path) / "wip.txt").write_text("unfinished", encoding="utf-8")

    with pytest.raises(gitutil.GitError):
        manager.reclaim(ws.id)
    manager.reclaim(ws.id, force=True)
    assert not Path(ws.path).exists()


def test_reclaim_refuses_while_a_run_is_live(manager, store, project, agent):
    task = make_task(store, project)
    ws = manager.acquire(task, install=False).workspace
    store.start_run(task.id, agent.id, workspace_id=ws.id, pid=1)
    with pytest.raises(WorktreeError, match="live run"):
        manager.reclaim(ws.id)


# --- retention (section 11.3) ----------------------------------------------


def test_gc_bounds_by_count(manager, store, project):
    # reuse=False so each task gets its own directory; otherwise the warm pool
    # hands every task the same one and there is nothing to collect.
    for i in range(4):
        ws = manager.acquire(
            make_task(store, project, f"task {i}"), install=False, reuse=False
        ).workspace
        manager.release(ws.id)

    reclaimed = manager.gc(max_age_days=3650, max_count=2)
    assert len(reclaimed) == 2
    live = [
        w for w in store.list_workspaces(project.id) if w.state is not WorkspaceState.RECLAIMED
    ]
    assert len(live) == 2


def test_gc_bounds_by_age(manager, store, project):
    ws = manager.acquire(make_task(store, project), install=False).workspace
    manager.release(ws.id)
    old = (datetime.now().astimezone() - timedelta(days=30)).isoformat(timespec="seconds")
    store.conn.execute("UPDATE workspace SET last_used_at = ? WHERE id = ?", (old, ws.id))

    reclaimed = manager.gc(max_age_days=7, max_count=100)
    assert [w.id for w in reclaimed] == [ws.id]


def test_gc_never_touches_live_workspaces(manager, store, project):
    """Whatever its age, a workspace backing current work is not garbage."""
    active = manager.acquire(make_task(store, project, "active"), install=False).workspace
    released = manager.acquire(make_task(store, project, "done"), install=False).workspace
    manager.release(released.id)

    reclaimed = manager.gc(max_age_days=0, max_count=0)
    assert [w.id for w in reclaimed] == [released.id]
    assert store.get_workspace(active.id).state is WorkspaceState.READY
    assert Path(active.path).exists()


def test_gc_respects_configured_retention(manager, store, project):
    store.set_setting("retention_max_workspaces", 1)
    store.set_setting("retention_max_age_days", 3650)
    for i in range(3):
        ws = manager.acquire(
            make_task(store, project, f"t{i}"), install=False, reuse=False
        ).workspace
        manager.release(ws.id)
    assert len(manager.gc()) == 2


# --- reconciliation --------------------------------------------------------


def test_reconcile_marks_a_vanished_directory_reclaimed(manager, store, project):
    import shutil

    ws = manager.acquire(make_task(store, project), install=False).workspace
    shutil.rmtree(ws.path)

    repairs = manager.reconcile()
    assert any("directory gone" in r for r in repairs)
    assert store.get_workspace(ws.id).state is WorkspaceState.RECLAIMED


def test_reconcile_frees_a_workspace_whose_run_died(manager, store, project, agent):
    task = make_task(store, project)
    ws = manager.acquire(task, install=False).workspace
    manager.mark_in_use(ws.id)
    run = store.start_run(task.id, agent.id, workspace_id=ws.id, pid=4242)
    store.finish_run(run.id, ExitClass.CRASH, "killed")

    repairs = manager.reconcile()
    assert any("no live run" in r for r in repairs)
    assert store.get_workspace(ws.id).state is WorkspaceState.READY


def test_reconcile_leaves_a_running_workspace_alone(manager, store, project, agent):
    task = make_task(store, project)
    ws = manager.acquire(task, install=False).workspace
    manager.mark_in_use(ws.id)
    run = store.start_run(task.id, agent.id, workspace_id=ws.id, pid=1)
    store.mark_run_running(run.id)

    manager.reconcile()
    assert store.get_workspace(ws.id).state is WorkspaceState.IN_USE


def test_reconcile_adopts_an_untracked_worktree(manager, store, project, git_repo: Path):
    """A real checkout the database forgot about - after a crash mid-provision."""
    stray = manager.workspace_root() / "T-999"
    gitutil.add_worktree(git_repo, stray, "pegasus/t-999-stray")

    repairs = manager.reconcile()
    assert any("adopted" in r for r in repairs)
    adopted = store.find_workspace_by_path(stray)
    assert adopted is not None and adopted.state is WorkspaceState.RELEASED


def test_reconcile_is_quiet_when_consistent(manager, store, project):
    manager.acquire(make_task(store, project), install=False)
    assert manager.reconcile() == []


# --- reporting -------------------------------------------------------------


def test_usage_reports_measured_cost_without_deriving_a_limit(manager, store, project):
    """Data for the scheduler (build step 19); no concurrency decision here."""
    manager.acquire(make_task(store, project, "a"), install=False)
    manager.acquire(make_task(store, project, "b"), install=False)

    usage = manager.usage()
    assert usage["workspaces"] == 2
    assert usage["disk_bytes"] > 0
    assert usage["mean_provision_seconds"] is not None
    assert "max_concurrent" not in usage
