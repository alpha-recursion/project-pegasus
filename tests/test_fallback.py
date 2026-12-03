"""Automatic fallback on a usage limit (plan phase 7, pegasus/fallback.py).

The rules: off unless a person turned it on for the chat; only a usage limit
triggers it; it crosses to the other vendor's model, never another account;
exactly one switch per turn, never a loop; refused in Work projects, where
there is no Gemini.
"""

from __future__ import annotations

import pytest

from pegasus import accounts, fallback, settings
from pegasus.api import _wire_chunk
from pegasus.conversation import ConversationEngine
from pegasus.db.store import Store
from pegasus.enums import MessageRole, ModelSource, TurnState
from pegasus.providers import ChunkKind
from pegasus.tiers import db_paths

from fake_provider import ScriptedClient

CLAUDE_LIMIT = "Claude AI usage limit reached|1763400000"
GEMINI_LIMIT = "RESOURCE_EXHAUSTED: quota exceeded"


def _seed(store: Store) -> None:
    claude = store.upsert_provider("claude_code")
    gemini = store.upsert_provider("gemini_cli")
    store.upsert_model("claude-code/sonnet", claude.id, "Claude Sonnet", source=ModelSource.BUILTIN, sort_order=1)
    store.upsert_model("claude-code/opus", claude.id, "Claude Opus", source=ModelSource.BUILTIN, sort_order=0)
    store.upsert_model("gemini-cli/pro", gemini.id, "Gemini Pro", source=ModelSource.BUILTIN, sort_order=2)
    store.upsert_model("gemini-cli/flash", gemini.id, "Gemini Flash", source=ModelSource.BUILTIN, sort_order=3)


def _client(name: str) -> ScriptedClient:
    client = ScriptedClient()
    client.name = name  # instance attribute: the tier seal reads it
    return client


@pytest.fixture
def clients(monkeypatch):
    """One scripted client per vendor, chosen by the model's provider row."""
    made = {"claude_code": _client("claude_code"), "gemini_cli": _client("gemini_cli")}
    import pegasus.conversation as conversation

    def fake_resolve(s, key):
        model = s.model_by_key(key)
        return model, made[fallback.provider_of(s, model)]

    monkeypatch.setattr(conversation, "resolve", fake_resolve)
    return made


@pytest.fixture
def engine(store, project, clients):
    _seed(store)
    return ConversationEngine(store, project)


def _on(store: Store, thread, model: str | None = None):
    return store.set_thread_fallback(thread.id, "on", model)


async def _collect(engine, thread, **kwargs):
    engine.say(thread, "fix the bug")
    return [chunk async for chunk in engine.respond(thread, **kwargs)]


# ---------------------------------------------------------------------------
# One switch, a note, a re-sent turn
# ---------------------------------------------------------------------------


async def test_a_usage_limit_switches_once_notes_it_and_resends_the_turn(engine, store, clients):
    clients["claude_code"].fail_with = CLAUDE_LIMIT
    clients["gemini_cli"].script = ["fixed it on Gemini"]
    thread = _on(store, engine.start(model_key="claude-code/sonnet"))

    chunks = await _collect(engine, thread)

    switches = [c for c in chunks if c.kind is ChunkKind.FALLBACK]
    assert len(switches) == 1
    assert switches[0].meta["from_model"] == "claude-code/sonnet"
    assert switches[0].meta["to_model"] == "gemini-cli/pro"
    # The limit is stored on its row, not shown live: a fallback followed.
    assert not [c for c in chunks if c.kind is ChunkKind.ERROR]

    assert store.thread(thread.id).model_key == "gemini-cli/pro"
    messages = store.list_messages(thread.id)
    assert [m.role for m in messages] == [
        MessageRole.USER, MessageRole.ASSISTANT, MessageRole.SYSTEM, MessageRole.ASSISTANT,
    ]
    failed, note, answer = messages[1:]
    assert failed.state is TurnState.FAILED and failed.model_key == "claude-code/sonnet"
    assert note.text == "Claude hit its usage limit - continuing on Gemini Pro."
    assert note.stop_reason == fallback.NOTE_REASON
    assert note.model_key == "claude-code/sonnet"  # what "Switch back" returns to
    assert answer.model_key == "gemini-cli/pro" and answer.text == "fixed it on Gemini"
    # The re-sent turn carried the person's message to the new model.
    assert len(clients["gemini_cli"].requests) == 1
    sent = clients["gemini_cli"].requests[0].history
    assert any(m.role is MessageRole.USER and m.text == "fix the bug" for m in sent)


async def test_a_second_limit_on_the_fallback_is_shown_never_looped(engine, store, clients):
    clients["claude_code"].fail_with = CLAUDE_LIMIT
    clients["gemini_cli"].fail_with = GEMINI_LIMIT
    thread = _on(store, engine.start(model_key="claude-code/sonnet"))

    chunks = await _collect(engine, thread)

    assert len([c for c in chunks if c.kind is ChunkKind.FALLBACK]) == 1
    errors = [c for c in chunks if c.kind is ChunkKind.ERROR]
    assert len(errors) == 1 and "RESOURCE_EXHAUSTED" in errors[0].message
    assert len(clients["claude_code"].requests) == 1
    assert len(clients["gemini_cli"].requests) == 1
    assert store.thread(thread.id).model_key == "gemini-cli/pro"


async def test_the_next_turn_may_fall_back_again_in_the_other_direction(engine, store, clients):
    clients["claude_code"].fail_with = CLAUDE_LIMIT
    thread = _on(store, engine.start(model_key="claude-code/sonnet"))
    await _collect(engine, thread)
    assert store.thread(thread.id).model_key == "gemini-cli/pro"

    clients["gemini_cli"].fail_with = GEMINI_LIMIT
    clients["claude_code"].fail_with = None
    clients["claude_code"].script = ["back on Claude"]
    chunks = await _collect(engine, thread)

    switches = [c for c in chunks if c.kind is ChunkKind.FALLBACK]
    assert [s.meta["to_model"] for s in switches] == ["claude-code/sonnet"]
    assert store.list_messages(thread.id)[-1].text == "back on Claude"


async def test_the_context_packet_is_rebuilt_for_the_new_model(engine, store, clients):
    clients["claude_code"].fail_with = CLAUDE_LIMIT
    thread = _on(store, engine.start(model_key="claude-code/sonnet"))

    await _collect(engine, thread, system="packet for claude", system_for=lambda t: f"packet for {t.model_key}")

    assert clients["claude_code"].requests[0].system == "packet for claude"
    assert clients["gemini_cli"].requests[0].system == "packet for gemini-cli/pro"


# ---------------------------------------------------------------------------
# When it does not fire
# ---------------------------------------------------------------------------


async def test_off_by_default(engine, store, clients):
    clients["claude_code"].fail_with = CLAUDE_LIMIT
    thread = engine.start(model_key="claude-code/sonnet")

    chunks = await _collect(engine, thread)

    assert not [c for c in chunks if c.kind is ChunkKind.FALLBACK]
    assert [c.message for c in chunks if c.kind is ChunkKind.ERROR] == [CLAUDE_LIMIT]
    assert clients["gemini_cli"].requests == []
    assert store.thread(thread.id).model_key == "claude-code/sonnet"


@pytest.mark.parametrize("error", ["provider returned 503", "Not logged in · Please run /login", "Stopped at your request."])
async def test_only_a_usage_limit_triggers_it(engine, store, clients, error):
    clients["claude_code"].fail_with = error
    thread = _on(store, engine.start(model_key="claude-code/sonnet"))

    chunks = await _collect(engine, thread)

    assert not [c for c in chunks if c.kind is ChunkKind.FALLBACK]
    assert clients["gemini_cli"].requests == []


async def test_a_signed_out_fallback_model_is_not_switched_to(engine, store, clients, monkeypatch):
    clients["claude_code"].fail_with = CLAUDE_LIMIT
    monkeypatch.setattr(accounts, "peek", lambda key: False if "gemini" in key else None)
    thread = _on(store, engine.start(model_key="claude-code/sonnet"))

    chunks = await _collect(engine, thread)

    assert not [c for c in chunks if c.kind is ChunkKind.FALLBACK]
    assert store.thread(thread.id).model_key == "claude-code/sonnet"
    assert clients["gemini_cli"].requests == []


async def test_it_never_switches_accounts(engine, store, clients):
    clients["claude_code"].fail_with = CLAUDE_LIMIT
    thread = _on(store, engine.start(model_key="claude-code/sonnet"))
    before = store.thread(thread.id).account_key

    await _collect(engine, thread)

    assert store.thread(thread.id).account_key == before


# ---------------------------------------------------------------------------
# Which model it continues on
# ---------------------------------------------------------------------------


def test_the_chat_s_own_choice_wins_then_the_setting_then_the_default(engine, store, project):
    thread = engine.start(model_key="claude-code/sonnet")
    assert fallback.target_for(store, thread, "claude_code").key == "gemini-cli/pro"
    assert fallback.target_for(store, thread, "gemini_cli").key == "claude-code/sonnet"

    settings.update(store, "fallback_from_claude_code", "gemini-cli/flash")
    assert fallback.target_for(store, thread, "claude_code").key == "gemini-cli/flash"

    thread = store.set_thread_fallback(thread.id, "on", "gemini-cli/pro")
    assert fallback.target_for(store, thread, "claude_code").key == "gemini-cli/pro"
    # A chat choice of the *same* vendor means nothing for that direction.
    assert fallback.target_for(store, thread, "gemini_cli").key == "claude-code/sonnet"


def test_a_setting_must_name_a_model_of_the_other_vendor(engine, store):
    with pytest.raises(settings.SettingError):
        settings.update(store, "fallback_from_claude_code", "claude-code/opus")
    with pytest.raises(settings.SettingError):
        settings.update(store, "fallback_from_claude_code", "no-such-model")
    settings.update(store, "fallback_from_gemini_cli", "claude-code/opus")
    described = {
        s["key"]: s for g in settings.describe(store)["groups"] for s in g["settings"]
    }
    assert [c["key"] for c in described["fallback_from_claude_code"]["model_choices"]] == [
        "gemini-cli/pro", "gemini-cli/flash",
    ]


# ---------------------------------------------------------------------------
# Work projects: no Gemini, so no fallback
# ---------------------------------------------------------------------------


@pytest.fixture
def work_store(store: Store):
    s = Store.open(db_paths(store.path)["work"], "work")
    yield s
    s.close()


@pytest.fixture
def work_project(work_store: Store, git_repo, tmp_path):
    import shutil

    target = tmp_path / "employer-repo"
    shutil.copytree(git_repo, target)
    accounts.add_account("claude_code", "Employer", tier="work")
    return work_store.create_project("employer", target, "main")


def test_work_projects_say_why_it_is_unavailable(work_store, work_project):
    allowed = fallback.availability(work_project)
    assert allowed.available is False
    assert "Work" in allowed.reason and "Gemini" in allowed.reason


async def test_a_work_chat_never_falls_back_even_if_switched_on(work_store, work_project, clients):
    _seed(work_store)
    engine = ConversationEngine(work_store, work_project)
    clients["claude_code"].fail_with = CLAUDE_LIMIT
    # Written straight to the row, past the API's refusal, to prove the engine
    # holds the rule on its own.
    thread = _on(work_store, engine.start(model_key="claude-code/sonnet"))

    chunks = await _collect(engine, thread)

    assert not [c for c in chunks if c.kind is ChunkKind.FALLBACK]
    assert clients["gemini_cli"].requests == []
    assert work_store.thread(thread.id).model_key == "claude-code/sonnet"


# ---------------------------------------------------------------------------
# The wire and the API
# ---------------------------------------------------------------------------


def test_the_socket_names_the_switch():
    switch = {"from_model": "a", "to_model": "b", "from_provider": "claude_code", "to_provider": "gemini_cli"}
    from pegasus.providers import StreamChunk

    wired = _wire_chunk(StreamChunk(kind=ChunkKind.FALLBACK, message="note", meta=switch))
    assert wired == {"type": "fallback", "note": "note", **switch}


def test_the_api_turns_it_on_and_off_and_refuses_a_foreign_model(store, project, pegasus_home):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from pegasus.api import create_app

    _seed(store)
    thread = store.create_thread(project.id, model_key="claude-code/sonnet")
    client = TestClient(create_app(store.path))
    base = f"/api/projects/{project.name}/threads/{thread.ref}/fallback"

    view = client.get(base).json()
    assert view["available"] is True and view["on"] is False
    assert view["targets"]["claude_code"]["key"] == "gemini-cli/pro"

    view = client.post(base, json={"on": True, "fallback_model": "gemini-cli/flash"}).json()
    assert view["on"] is True and view["targets"]["claude_code"]["key"] == "gemini-cli/flash"
    assert client.post(base, json={"fallback_model": "nope"}).status_code == 422
    assert client.post(base, json={"on": False}).json()["on"] is False


def test_the_socket_streams_the_switch_and_rebuilds_the_packet(store, project, pegasus_home, clients):
    """Through the real chat socket: one `fallback` event, then the new turn,
    and the packet the Gemini attempt gets is Gemini's (advisory), not the one
    built for Claude."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from pegasus.api import create_app
    from pegasus.prompt import ADVISORY_BOUNDARY

    _seed(store)
    clients["claude_code"].fail_with = CLAUDE_LIMIT
    clients["gemini_cli"].script = ["answered on Gemini"]
    thread = store.create_thread(project.id, model_key="claude-code/sonnet")
    store.set_thread_fallback(thread.id, "on")
    client = TestClient(create_app(store.path))

    events = []
    with client.websocket_connect(f"/api/ws/threads/{project.name}/{thread.ref}") as ws:
        ws.send_json({"type": "say", "text": "fix the bug"})
        while True:
            event = ws.receive_json()
            events.append(event)
            if event["type"] == "turn_end":
                break

    kinds = [e["type"] for e in events]
    assert kinds.count("fallback") == 1
    assert "error" not in kinds  # the limit is on its row, not shown live
    fallback_event = next(e for e in events if e["type"] == "fallback")
    assert fallback_event["to_model"] == "gemini-cli/pro"
    assert [m["role"] for m in events[-1]["messages"]] == ["ASSISTANT", "SYSTEM", "ASSISTANT"]
    assert ADVISORY_BOUNDARY not in clients["claude_code"].requests[0].system
    assert ADVISORY_BOUNDARY in clients["gemini_cli"].requests[0].system
