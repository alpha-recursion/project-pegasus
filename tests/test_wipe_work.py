"""Wiping Work data (phase 3.5d), and usage that stays in its own tier.

The wipe exists so leaving an employer leaves nothing behind - and it must
never take anything with it that is not Work's: no repository, nothing
Personal. Each test below tries one of those.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from pegasus import accounts, config, tiers, wipe  # noqa: E402
from pegasus.api import create_app  # noqa: E402

CONFIRM = {"confirm": "wipe work data"}


@pytest.fixture
def client(store, project, pegasus_home):
    return TestClient(create_app(store.path))


@pytest.fixture
def work_repo(git_repo: Path, tmp_path: Path) -> Path:
    target = tmp_path / "employer-repo"
    shutil.copytree(git_repo, target)
    return target


@pytest.fixture
def with_work(client, work_repo, monkeypatch):
    monkeypatch.setattr(accounts.shutil, "which", lambda name: None)  # no real sign-out
    assert client.post("/api/projects", json={"repo_path": str(work_repo), "name": "employer", "tier": "work"}).status_code == 200
    client.post("/api/accounts?tier=work", json={"name": "Employer"})
    work = accounts.list_accounts("work")[0]
    accounts.account_env(work)  # creates its login folder
    (config.tier_home("work") / "attachments" / "1").mkdir(parents=True)
    return work


def test_nothing_happens_without_the_typed_phrase(client, with_work, store):
    for body in ({}, {"confirm": "yes"}, {"confirm": "wipe"}):
        assert client.post("/api/tiers/work/wipe", json=body).status_code == 422
    assert tiers.db_paths(store.path)["work"].exists()
    assert with_work.folder.exists()


def test_the_wipe_removes_work_and_only_work(client, with_work, store, project, work_repo):
    personal_before = [p.name for p in store.list_projects()]

    r = client.post("/api/tiers/work/wipe", json=CONFIRM)

    assert r.status_code == 200, r.text
    assert r.json()["complete"] is True
    assert not tiers.db_paths(store.path)["work"].exists()
    assert not config.tier_home("work").exists()
    assert accounts.list_accounts("work") == []
    # Personal is untouched...
    assert [p.name for p in store.list_projects()] == personal_before
    assert accounts.get("claude_code").tier == "personal"
    # ...and so is the Work repository: Pegasus never deletes code.
    assert (work_repo / ".git").exists()
    assert client.get("/api/projects?tier=work").json() == []


def test_a_repository_inside_the_work_folder_refuses_the_whole_wipe(store, pegasus_home):
    inside = config.tier_home("work") / "oops-a-repo"
    inside.mkdir(parents=True)
    with pytest.raises(wipe.WipeRefused):
        wipe.wipe_work(None, [str(inside)])
    assert inside.exists()


def test_only_a_folder_named_work_can_be_wiped(tmp_path, pegasus_home):
    with pytest.raises(wipe.WipeRefused):
        wipe.wipe_work(tmp_path / "pegasus.db")  # its parent is not a `work` folder
    assert tmp_path.exists()


def test_the_wipe_is_refused_while_a_work_chat_is_answering(client, with_work):
    lock = client.app.state.runtimes.thread_lock("work:1")
    import asyncio

    asyncio.run(lock.acquire())
    try:
        assert client.post("/api/tiers/work/wipe", json=CONFIRM).status_code == 409
    finally:
        lock.release()


def test_work_usage_never_reads_the_shared_login(client):
    """With no Work account, Work has no usage to show - not ~/.claude's."""
    r = client.get("/api/usage/plan?tier=work&provider=claude_code")
    assert r.status_code == 404
    assert tiers.SEAL_PREFIX in r.json()["detail"]
    assert client.get("/api/usage/plan?tier=work&provider=gemini_cli").status_code == 404


def test_usage_is_cached_in_its_own_tier(pegasus_home):
    from pegasus.api import _usage_cache

    personal = _usage_cache("claude_code", "claude-default", "personal")
    work = _usage_cache("claude_code", "claude-work", "work")
    assert personal is not work
    assert personal._path().parent == config.tier_home("personal")
    assert work._path().parent == config.tier_home("work")
