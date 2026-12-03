"""Personal and Work kept apart (phase 3.5b, docs/PLAN-ACCOUNTS-AND-TIERS.md).

Every test here tries to get something across the seal - a prompt onto the
wrong login, a Work project into a Personal list, an attachment or a CLI
process shared between two chats that merely have the same id - and asserts it
does not get through. No real CLI runs: accounts are registry rows, and turns
go to the scripted client.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from pegasus import accounts, attachments, config, doctor, tiers  # noqa: E402
from pegasus.api import create_app  # noqa: E402
from pegasus.conversation import ConversationEngine  # noqa: E402
from pegasus.db.store import Store  # noqa: E402
from pegasus.enums import MessageRole, ModelSource, TurnState  # noqa: E402
from pegasus.runtime import thread_key  # noqa: E402
from pegasus.tiers import TierRefused  # noqa: E402

from fake_provider import ScriptedClient  # noqa: E402


@pytest.fixture
def work_store(store: Store):
    """The Work database beside the Personal one, as the API lays them out."""
    s = Store.open(tiers.db_paths(store.path)["work"], "work")
    yield s
    s.close()


@pytest.fixture
def work_repo(git_repo: Path, tmp_path: Path) -> Path:
    target = tmp_path / "employer-repo"
    shutil.copytree(git_repo, target)
    return target


@pytest.fixture
def work_project(work_store: Store, work_repo: Path):
    return work_store.create_project("employer", work_repo, "main")


def _register_account(tier: str, key: str, provider: str, monkeypatch) -> accounts.Account:
    """An account for a test-only provider, written straight into a tier's registry."""
    path = accounts.accounts_root(tier) / "registry.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    rows.append({"key": key, "provider": provider, "name": key, "own_folder": True})
    path.write_text(json.dumps(rows), encoding="utf-8")
    if provider not in accounts.PROBES:
        monkeypatch.setitem(
            accounts.PROBES, provider,
            lambda a: accounts.AccountStatus(provider, provider, True, True, "test"),
        )
    return accounts.get(key)


def _scripted_engine(store: Store, project, monkeypatch) -> tuple[ConversationEngine, ScriptedClient]:
    provider = store.upsert_provider("scripted")
    store.upsert_model("scripted-1", provider.id, "Scripted", source=ModelSource.BUILTIN)
    client = ScriptedClient(script=["the answer"])
    import pegasus.conversation as conversation

    monkeypatch.setattr(conversation, "resolve", lambda s, key: (s.model_by_key(key), client))
    return ConversationEngine(store, project), client


# ---------------------------------------------------------------------------
# A tier is where something is stored
# ---------------------------------------------------------------------------


def test_a_project_carries_the_tier_of_the_store_it_came_from(store, project, work_project, work_store):
    assert store.get_project(project.name).tier == "personal"
    assert work_store.get_project("employer").tier == "work"
    # Work's database is the one the scope hook opens when handed Work's home.
    assert tiers.db_paths(config.db_path())["work"] == config.tier_home("work") / "pegasus.db"


def test_a_work_store_refuses_to_create_a_task(work_store, work_project):
    """The orchestration layer is Personal-only, refused where every task is born."""
    with pytest.raises(TierRefused):
        work_store.create_task(work_project.id, "should not exist")


def test_the_message_table_records_the_account(store, project):
    thread = store.create_thread(project.id, title="t")
    m = store.append_message(thread.id, MessageRole.ASSISTANT, account_key="claude-default")
    assert store.list_messages(thread.id)[-1].account_key == "claude-default"
    assert m.account_key == "claude-default"


# ---------------------------------------------------------------------------
# The one rule: which account a turn may use
# ---------------------------------------------------------------------------


def test_a_work_project_with_no_work_account_is_refused_not_run_on_the_machine_login():
    with pytest.raises(TierRefused) as refused:
        accounts.account_for_turn("claude_code", "work")
    assert "Work" in str(refused.value)


def test_there_is_no_work_tier_gemini():
    with pytest.raises(TierRefused):
        accounts.account_for_turn("gemini_cli", "work")


def test_an_api_key_provider_belongs_to_no_tier_so_work_refuses_it():
    assert accounts.account_for_turn("anthropic", "personal") is None
    with pytest.raises(TierRefused):
        accounts.account_for_turn("anthropic", "work")


def test_a_work_turn_uses_the_work_account_and_its_own_folder():
    work = accounts.add_account("claude_code", "Employer", tier="work")
    chosen = accounts.account_for_turn("claude_code", "work")
    assert chosen.key == work.key
    assert chosen.folder.resolve().is_relative_to(config.tier_home("work").resolve())
    # ...and Personal never gets it.
    assert accounts.account_for_turn("claude_code", "personal").tier == "personal"


def test_a_provider_name_means_the_current_tier_s_default():
    work = accounts.add_account("claude_code", "Employer", tier="work")
    reset = tiers.current.set("work")
    try:
        assert accounts.get("claude_code").key == work.key
    finally:
        tiers.current.reset(reset)
    assert accounts.get("claude_code").tier == "personal"


# ---------------------------------------------------------------------------
# The engine applies it before anything is sent
# ---------------------------------------------------------------------------


async def test_a_refused_turn_never_reaches_the_provider(work_store, work_project, monkeypatch):
    engine, client = _scripted_engine(work_store, work_project, monkeypatch)
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "employer secrets")

    assert outcome.ok is False
    assert client.requests == []  # nothing was sent anywhere
    last = work_store.list_messages(thread.id)[-1]
    assert last.state is TurnState.FAILED
    assert last.error.startswith(tiers.SEAL_PREFIX)


async def test_an_answer_records_the_account_that_gave_it(store, project, monkeypatch):
    account = _register_account("personal", "scripted-acct", "scripted", monkeypatch)
    engine, client = _scripted_engine(store, project, monkeypatch)
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "hello")

    assert outcome.ok
    assert store.list_messages(thread.id)[-1].account_key == account.key


async def test_a_personal_account_cannot_answer_a_work_project(work_store, work_project, monkeypatch):
    """A provider whose only account is Personal is refused in Work."""
    _register_account("personal", "scripted-acct", "scripted", monkeypatch)
    engine, client = _scripted_engine(work_store, work_project, monkeypatch)
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "q")

    assert outcome.ok is False
    assert client.requests == []


def test_a_work_cli_turn_runs_against_work_s_home_and_login(work_store, work_project, monkeypatch):
    work = accounts.add_account("claude_code", "Employer", tier="work")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-personal")
    engine = ConversationEngine(work_store, work_project)
    thread = work_store.create_thread(work_project.id, title="t")
    model = SimpleNamespace(key="m", capabilities={"runtime": True})

    options = engine._runtime_options(thread, model, None, client=SimpleNamespace(name="claude_code"))

    assert options["env"]["CLAUDE_CONFIG_DIR"] == str(work.folder)
    assert "ANTHROPIC_API_KEY" not in options["env"]
    assert options["account_key"] == work.key
    hook = json.dumps(options["settings"])
    assert str(config.tier_home("work")).replace("\\", "\\\\") in hook
    assert options["runtime_key"] == f"work:{thread.id}"


# ---------------------------------------------------------------------------
# Two databases, so ids repeat: nothing filed by id alone may be shared
# ---------------------------------------------------------------------------


def test_same_thread_id_in_two_tiers_gets_two_processes():
    assert thread_key(5, "personal") != thread_key(5, "work")
    assert thread_key(5, "personal") == 5  # unchanged for everything that existed


def test_same_thread_id_in_two_tiers_gets_two_attachment_folders():
    assert attachments.thread_dir(5, "personal") != attachments.thread_dir(5, "work")
    assert attachments.thread_dir(5) == config.home() / "attachments" / "5"


# ---------------------------------------------------------------------------
# The API routes by the project a request names, never by what it claims
# ---------------------------------------------------------------------------


@pytest.fixture
def client(store, project, pegasus_home):
    return TestClient(create_app(store.path))


def test_a_work_project_registers_into_work_only(client, store, project, work_repo):
    r = client.post("/api/projects", json={"repo_path": str(work_repo), "name": "employer", "tier": "work"})
    assert r.status_code == 200, r.text
    assert r.json()["project"]["tier"] == "work"

    personal = {p["name"] for p in client.get("/api/projects").json()}
    work = {p["name"] for p in client.get("/api/projects?tier=work").json()}
    assert "employer" in work and "employer" not in personal
    assert project.name in personal and project.name not in work
    assert [p.name for p in store.list_projects()] == [project.name]


def test_a_request_naming_a_work_project_reaches_work_s_database(client, store, work_repo):
    client.post("/api/projects", json={"repo_path": str(work_repo), "name": "employer", "tier": "work"})
    # Claiming Personal changes nothing: the project decides.
    r = client.post("/api/projects/employer/threads?tier=personal", json={"title": "w"})
    assert r.status_code == 200, r.text

    work = Store.open(tiers.db_paths(store.path)["work"], "work")
    try:
        ref = r.json()["ref"]
        assert work.thread_by_ref(work.get_project("employer").id, ref).title == "w"
    finally:
        work.close()
    assert store.conn.execute("SELECT COUNT(*) FROM thread WHERE title = 'w'").fetchone()[0] == 0


def test_a_name_or_folder_in_one_tier_cannot_be_registered_in_the_other(client, project, work_repo):
    clash_name = client.post("/api/projects", json={"repo_path": str(work_repo), "name": project.name, "tier": "work"})
    assert clash_name.status_code == 409
    clash_folder = client.post("/api/projects", json={"repo_path": project.repo_path, "name": "other", "tier": "work"})
    assert clash_folder.status_code == 409


def test_a_work_project_cannot_create_a_task_through_the_api(client, work_repo):
    client.post("/api/projects", json={"repo_path": str(work_repo), "name": "employer", "tier": "work"})
    r = client.post("/api/projects/employer/tasks", json={"title": "x", "scope": ["src/**"]})
    assert r.status_code == 403
    assert tiers.SEAL_PREFIX in r.json()["detail"]


def test_the_work_model_list_offers_nothing_the_engine_would_refuse(client):
    rows = client.get("/api/models?tier=work").json()
    for row in rows:
        if row["provider"] in ("gemini_cli", "anthropic", "google", "openai"):
            assert row["available"] is False, row
        if row["provider"] == "claude_code":
            # No Work account yet.
            assert row["available"] is False and "Work" in (row["reason"] or "")


def test_accounts_are_listed_per_tier(client):
    client.post("/api/accounts?tier=work", json={"name": "Employer"})
    personal = {a["key"] for a in client.get("/api/accounts").json()}
    work = [a for a in client.get("/api/accounts?tier=work").json()]
    assert [a["tier"] for a in work] == ["work"]
    assert work[0]["key"] not in personal


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------


def test_doctor_reports_a_project_registered_in_both_tiers(store, project, work_store):
    assert doctor.check_tier_projects(store.path).ok
    work_store.create_project(project.name, Path(project.repo_path), "main")
    check = doctor.check_tier_projects(store.path)
    assert not check.ok and check.required
