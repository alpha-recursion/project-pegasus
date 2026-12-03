"""Removing a project, with a backup first, and restoring it (pegasus/projects_admin.py).

Each test states one rule from the module's docstring. The reason the feature
exists is guardrail 8 (one folder, one tier): a repository opened as Personal
before tiers existed could never be registered in Work, because nothing could
remove it. Removal frees the folder; there is still no "change tier", so the
project is registered fresh in the other tier.
"""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from pegasus import attachments, config, projects_admin, tiers
from pegasus.db.store import Store
from pegasus.enums import BlockKind, ContextKind, EventKind, ExitClass, MemoryKind, MessageRole, ScopeMode
from pegasus.models import ContentBlock
from pegasus.projects_admin import RemovalRefused, RestoreRefused


@pytest.fixture
def full_project(store: Store, project, pegasus_home):
    """A project holding a row in every table removal must carry: chats,
    messages, provider sessions, context, grants, a prompt review, memory,
    an attachment file, a project setting, and the frozen task layer."""
    thread = store.create_thread(project.id, "first chat")
    store.append_message(thread.id, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="hello")])
    store.append_message(thread.id, MessageRole.ASSISTANT, [ContentBlock(kind=BlockKind.TEXT, text="hi")], provider="claude_code")
    store.record_provider_session(thread.id, "claude_code", "native-1", last_seen_message_seq=2)
    store.add_thread_context(thread.id, ContextKind.FILE, "README.md")
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE, granted_by="tester")
    store.create_prompt_review(
        thread.id, tier="personal", trigger="auto", original="fix it", account_key=None, coach_model=None
    )
    a = store.add_memory(project.id, MemoryKind.DECISION, "we use sqlite", "because local-first")
    b = store.add_memory(project.id, MemoryKind.DECISION, "no ORM", "plain SQL")
    store.add_memory_edge(a.id, b.id, "relates")
    store.set_setting(f"breaker_reset_run:{project.id}", 7)

    provider = store.upsert_provider("fakeprov")
    agent = store.register_agent("fake-agent", "claude_code", provider.id)
    task = store.create_task(project.id, "a task", scope=[("src/**", ScopeMode.WRITE)], origin_thread_id=thread.id)
    run = store.start_run(task.id, agent.id)
    store.append_event(run.id, EventKind.RUN_STARTED, {"x": 1})
    store.finish_run(run.id, ExitClass.SUCCESS, advance_task=False)

    folder = attachments.thread_dir(thread.id, "personal")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "abc.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    return thread


def _snapshot(store: Store, project_id: int) -> dict[str, list[dict]]:
    """Every owned row, ids stripped of nothing: a restore that keeps ids must
    reproduce this exactly."""
    rows = projects_admin._collect(store.conn, project_id)
    return {t: sorted((json.dumps(r, sort_keys=True, default=str) for r in rs)) for t, rs in rows.items()}


def _counts(store: Store, project_id: int) -> dict[str, int]:
    return {t: len(r) for t, r in projects_admin._collect(store.conn, project_id).items()}


def _repo_fingerprint(repo: Path) -> list[tuple[str, int]]:
    return sorted((str(p.relative_to(repo)), p.stat().st_size) for p in repo.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# Remove
# ---------------------------------------------------------------------------


def test_a_backup_is_written_before_anything_is_deleted(store, project, full_project):
    seen: dict[str, int] = {}

    def spy(s, p):
        # At the moment the backup is taken, every row is still there.
        seen.update(_counts(s, p.id))
        return projects_admin.write_backup(s, p)

    before = _counts(store, project.id)
    result = projects_admin.remove_project(store, project, backup=spy)

    assert seen == before and seen["message"] == 2 and seen["run"] == 1
    assert result.backup.path.is_file()
    assert result.backup.path.parent == config.tier_home("personal") / "backups"
    with zipfile.ZipFile(result.backup.path) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["tier"] == "personal" and manifest["project_name"] == project.name
        assert manifest["repo_path"] == project.repo_path
        assert manifest["counts"]["message"] == 2
        assert "attachments/%d/abc.png" % full_project.id in zf.namelist()
        assert json.loads(zf.read("settings.json"))[0]["key"] == f"breaker_reset_run:{project.id}"
    assert store.conn.execute("SELECT COUNT(*) FROM project").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM message").fetchone()[0] == 0
    assert store.get_setting(f"breaker_reset_run:{project.id}") is None
    assert not attachments.thread_dir(full_project.id, "personal").exists()


def test_a_failed_backup_removes_nothing(store, project, full_project):
    before = _snapshot(store, project.id)

    def broken(s, p):
        raise OSError("disk full")

    with pytest.raises(RemovalRefused, match="nothing was removed"):
        projects_admin.remove_project(store, project, backup=broken)

    assert _snapshot(store, project.id) == before
    assert attachments.thread_dir(full_project.id, "personal").joinpath("abc.png").exists()


def test_a_backup_that_does_not_read_back_leaves_no_file_and_removes_nothing(store, project, full_project, monkeypatch):
    def bad_verify(*args, **kwargs):
        raise OSError("backup did not read back")

    monkeypatch.setattr(projects_admin, "_verify", bad_verify)
    with pytest.raises(RemovalRefused):
        projects_admin.remove_project(store, project)
    assert store.get_project(project.name).id == project.id
    assert not list((config.tier_home("personal") / "backups").glob("*"))


def test_the_repository_folder_is_untouched(store, project, full_project, git_repo):
    before = _repo_fingerprint(git_repo)
    projects_admin.remove_project(store, project)
    assert git_repo.is_dir()
    assert _repo_fingerprint(git_repo) == before


def test_removal_is_refused_while_a_chat_is_answering(store, project, full_project):
    with pytest.raises(RemovalRefused, match="still answering"):
        projects_admin.remove_project(store, project, thread_busy=lambda tid: tid == full_project.id)
    assert store.get_project(project.name)
    assert not list((config.tier_home("personal") / "backups").glob("*"))


def test_removal_is_refused_while_a_run_is_beating(store, project, pegasus_home):
    provider = store.upsert_provider("fakeprov")
    agent = store.register_agent("fake-agent", "claude_code", provider.id)
    task = store.create_task(project.id, "busy", scope=[("src/**", ScopeMode.WRITE)])
    run = store.start_run(task.id, agent.id)
    store.heartbeat(run.id)
    with pytest.raises(RemovalRefused, match="still running"):
        projects_admin.remove_project(store, project)


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


def test_a_round_trip_restore_is_equal(store, project, full_project):
    before = _snapshot(store, project.id)
    settings_before = store.get_setting(f"breaker_reset_run:{project.id}")
    result = projects_admin.remove_project(store, project)

    restored = projects_admin.restore_backup(store, result.backup.path)

    assert restored.id == project.id  # ids were free, so they were kept
    assert _snapshot(store, restored.id) == before
    assert store.get_setting(f"breaker_reset_run:{restored.id}") == settings_before
    assert attachments.thread_dir(full_project.id, "personal").joinpath("abc.png").read_bytes().startswith(b"\x89PNG")
    # Memory search works again: the FTS index followed the rows back.
    assert [m.statement for m in store.search_memory(restored.id, "sqlite")] == ["we use sqlite"]


def test_a_restore_remaps_ids_that_were_taken_meanwhile(store, project, full_project, tmp_path, git_repo):
    old_thread = full_project.id
    result = projects_admin.remove_project(store, project)
    # Another project takes the old ids in the meantime.
    other_repo = tmp_path / "other"
    shutil.copytree(git_repo, other_repo)
    other = store.create_project("other", other_repo, "main")
    squatter = store.create_thread(other.id, "squatter")
    assert squatter.id == old_thread

    restored = projects_admin.restore_backup(store, result.backup.path)

    assert restored.id != other.id
    threads = store.conn.execute("SELECT id, title FROM thread WHERE project_id = ?", (restored.id,)).fetchall()
    assert [t["title"] for t in threads] == ["first chat"]
    new_thread = threads[0]["id"]
    assert new_thread != old_thread
    # Every reference followed the move consistently.
    assert store.conn.execute("SELECT COUNT(*) FROM message WHERE thread_id = ?", (new_thread,)).fetchone()[0] == 2
    task = store.conn.execute("SELECT origin_thread_id FROM task WHERE project_id = ?", (restored.id,)).fetchone()
    assert task[0] == new_thread
    assert attachments.thread_dir(new_thread, "personal").joinpath("abc.png").exists()
    # The squatter's own chat is untouched.
    assert store.conn.execute("SELECT COUNT(*) FROM message WHERE thread_id = ?", (squatter.id,)).fetchone()[0] == 0


def test_a_cross_tier_restore_is_refused(store, project, full_project):
    result = projects_admin.remove_project(store, project)
    work = Store.open(tiers.db_paths(store.path)["work"], "work")
    try:
        with pytest.raises(RestoreRefused, match="tier it was removed from"):
            projects_admin.restore_backup(work, result.backup.path)
        assert work.list_projects() == []
    finally:
        work.close()
    # Even a backup file copied into Work's own folder is refused by its manifest.
    work_copy = projects_admin.backups_dir("work") / result.backup.path.name
    work_copy.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(result.backup.path, work_copy)
    work = Store.open(tiers.db_paths(store.path)["work"], "work")
    try:
        with pytest.raises(RestoreRefused):
            projects_admin.restore_backup(work, projects_admin.backup_path("work", work_copy.name))
    finally:
        work.close()


def test_a_duplicate_restore_is_refused(store, project, full_project):
    result = projects_admin.remove_project(store, project)
    projects_admin.restore_backup(store, result.backup.path)
    before = _snapshot(store, project.id)
    with pytest.raises(RestoreRefused, match="already"):
        projects_admin.restore_backup(store, result.backup.path)
    assert _snapshot(store, project.id) == before


def test_a_restore_is_refused_when_the_folder_is_a_project_in_the_other_tier(store, project, full_project, git_repo):
    result = projects_admin.remove_project(store, project)
    work = Store.open(tiers.db_paths(store.path)["work"], "work")
    try:
        work_project = work.create_project("fresh-at-work", git_repo, "main")
        with pytest.raises(RestoreRefused, match="already"):
            projects_admin.restore_backup(store, result.backup.path, other_tier_projects=[work_project])
    finally:
        work.close()
    assert store.list_projects() == []


def test_a_backup_from_a_newer_schema_is_refused(store, project, full_project, tmp_path):
    result = projects_admin.remove_project(store, project)
    newer = tmp_path / "newer.zip"
    with zipfile.ZipFile(result.backup.path) as src, zipfile.ZipFile(newer, "w") as dst:
        for item in src.namelist():
            data = src.read(item)
            if item == "manifest.json":
                m = json.loads(data)
                m["schema_version"] = 9999
                data = json.dumps(m).encode()
            dst.writestr(item, data)
    with pytest.raises(RestoreRefused, match="newer"):
        projects_admin.restore_backup(store, newer)
    assert store.list_projects() == []


def test_backups_are_listed_per_tier_and_can_be_deleted(store, project, full_project):
    result = projects_admin.remove_project(store, project)
    listed = projects_admin.list_backups("personal")
    assert [b.path for b in listed] == [result.backup.path]
    view = listed[0].view()
    assert view["project"] == project.name and view["tier"] == "personal" and view["size"] > 0
    assert projects_admin.list_backups("work") == []

    with pytest.raises(RestoreRefused):
        projects_admin.backup_path("personal", "../pegasus.db")
    projects_admin.delete_backup("personal", result.backup.path.name)
    assert projects_admin.list_backups("personal") == []


# ---------------------------------------------------------------------------
# Through the API: freeing the folder for the other tier
# ---------------------------------------------------------------------------


fastapi = pytest.importorskip("fastapi")


@pytest.fixture
def client(store, project, pegasus_home):
    from fastapi.testclient import TestClient

    from pegasus.api import create_app

    return TestClient(create_app(store.path))


def test_a_removed_folder_can_be_registered_in_the_other_tier(client, store, project, full_project):
    # Guardrail 8 holds while the project exists - hidden or not.
    client.post(f"/api/projects/{project.name}/hide")
    clash = client.post("/api/projects", json={"repo_path": project.repo_path, "name": "at-work", "tier": "work"})
    assert clash.status_code == 409

    refused = client.post(f"/api/projects/{project.name}/remove", json={"confirm": "wrong"})
    assert refused.status_code == 422
    r = client.post(f"/api/projects/{project.name}/remove", json={"confirm": project.name})
    assert r.status_code == 200, r.text
    assert r.json()["backup"]["tier"] == "personal"

    fresh = client.post("/api/projects", json={"repo_path": project.repo_path, "name": "at-work", "tier": "work"})
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["project"]["tier"] == "work"
    # Fresh: nothing of the Personal history came across.
    threads = client.get("/api/projects/at-work/threads").json()
    assert threads == [] or threads.get("threads", []) == []

    # And the Personal backup cannot now be restored: the folder is Work's.
    backups = client.get("/api/project-backups?tier=personal").json()
    assert [b["project"] for b in backups["backups"]] == [project.name]
    blocked = client.post(f"/api/project-backups/{backups['backups'][0]['file']}/restore?tier=personal")
    assert blocked.status_code == 409
    assert client.get("/api/project-backups?tier=work").json()["backups"] == []


def test_remove_all_missing_removes_exactly_the_named_missing_projects(client, store, project, tmp_path, git_repo):
    # Registered once, then its folder went away.
    gone = store.create_project("gone", tmp_path / "gone", "main")

    r = client.post("/api/project-removals/missing", json={"names": ["gone", project.name]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [x["project"] for x in body["removed"]] == ["gone"]
    # A project whose folder is there is not removed, even when named.
    assert [x["project"] for x in body["failed"]] == [project.name]
    assert [p.name for p in store.list_projects()] == [project.name]
    assert gone.id not in [p.id for p in store.list_projects()]


def test_restore_and_delete_through_the_api(client, store, project, full_project):
    r = client.post(f"/api/projects/{project.name}/remove", json={"confirm": project.name})
    file = r.json()["backup"]["file"]
    restored = client.post(f"/api/project-backups/{file}/restore?tier=personal")
    assert restored.status_code == 200, restored.text
    assert restored.json()["project"]["name"] == project.name
    assert client.post(f"/api/project-backups/{file}/delete?tier=personal", json={"confirm": "no"}).status_code == 422
    assert client.post(f"/api/project-backups/{file}/delete?tier=personal", json={"confirm": file}).status_code == 200
    assert client.get("/api/project-backups?tier=personal").json()["backups"] == []
