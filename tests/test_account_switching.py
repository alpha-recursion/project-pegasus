"""Choosing the account a chat answers as (phase 3.5c, docs/PLAN-ACCOUNTS-AND-TIERS.md §4.2).

The rules under test: a switch is manual and stays inside the tier; a native
session belongs to the login that made it, so another account never resumes
it; a removed account is refused rather than silently replaced; and sessions
made under the shared ~/.claude login before 3.5a are never resumed.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from pegasus import accounts, tiers, userfacing  # noqa: E402
from pegasus.api import create_app  # noqa: E402
from pegasus.conversation import ConversationEngine, ConversationError  # noqa: E402
from pegasus.db.store import Store  # noqa: E402
from pegasus.enums import MessageRole  # noqa: E402
from pegasus.providers.base import CliModelClient, TurnRequest  # noqa: E402
from pegasus.tiers import TierRefused  # noqa: E402

MODEL = SimpleNamespace(key="m", capabilities={"runtime": True})
CLAUDE = SimpleNamespace(name="claude_code")


@pytest.fixture
def second(pegasus_home):
    return accounts.add_account("claude_code", "Side")


@pytest.fixture
def engine(store, project, pegasus_home):
    return ConversationEngine(store, project)


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def test_a_chosen_account_answers(second):
    assert accounts.account_for_turn("claude_code", "personal", second.key).key == second.key


def test_no_choice_means_the_tier_default(second):
    assert accounts.account_for_turn("claude_code", "personal", None).key == "claude-default"


def test_a_choice_for_another_provider_is_ignored_not_refused(second):
    """A chat that chose a Claude account and moved to Gemini answers as Gemini's account."""
    assert accounts.account_for_turn("gemini_cli", "personal", second.key).key == "gemini-default"


def test_a_removed_account_is_refused_never_replaced(second, monkeypatch):
    monkeypatch.setattr(accounts.shutil, "which", lambda name: None)
    accounts.remove_account(second.key)
    with pytest.raises(TierRefused) as refused:
        accounts.account_for_turn("claude_code", "personal", second.key)
    assert "removed" in str(refused.value)


def test_a_chosen_account_of_the_other_tier_is_refused(pegasus_home):
    work = accounts.add_account("claude_code", "Employer", tier="work")
    with pytest.raises(TierRefused):
        accounts.account_for_turn("claude_code", "personal", work.key)


# ---------------------------------------------------------------------------
# Choosing, through the engine
# ---------------------------------------------------------------------------


def test_choosing_and_clearing(engine, store, project, second):
    thread = store.create_thread(project.id, title="t")
    assert engine.select_account(thread, second.key).account_key == second.key
    assert engine.select_account(thread, None).account_key is None


def test_a_chat_cannot_even_be_pointed_across_tiers(engine, store, project):
    work = accounts.add_account("claude_code", "Employer", tier="work")
    thread = store.create_thread(project.id, title="t")
    with pytest.raises(TierRefused):
        engine.select_account(thread, work.key)
    assert store.thread(thread.id).account_key is None


def test_gemini_cannot_be_chosen_per_chat(engine, store, project):
    thread = store.create_thread(project.id, title="t")
    with pytest.raises(ConversationError):
        engine.select_account(thread, "gemini-default")


# ---------------------------------------------------------------------------
# A native session belongs to one login
# ---------------------------------------------------------------------------


def test_each_account_keeps_its_own_session(engine, store, project, second):
    thread = store.create_thread(project.id, title="t")
    store.record_provider_session(thread.id, "claude_code", provider_session_id="sess-A", account_key="claude-default")

    engine.select_account(thread, second.key)
    options = engine._runtime_options(store.thread(thread.id), MODEL, None, client=CLAUDE)

    assert options["session_id"] is None  # B never resumes A's session
    assert options["since_seq"] is None  # ...so the whole conversation is its catch-up
    assert options["env"]["CLAUDE_CONFIG_DIR"] == str(second.folder)

    engine.select_account(thread, None)
    back = engine._runtime_options(store.thread(thread.id), MODEL, None, client=CLAUDE)
    assert back["session_id"] == "sess-A"  # switching back resumes A's own


def test_the_account_is_part_of_what_fixes_a_process():
    cli = SimpleNamespace(session_argv=lambda request, resume: ["claude"])
    a = TurnRequest(model=MODEL, history=[], options={"cwd": "x", "account_key": "claude-default"})
    b = TurnRequest(model=MODEL, history=[], options={"cwd": "x", "account_key": "claude-2"})
    assert CliModelClient.session_key(cli, a) != CliModelClient.session_key(cli, b)


def test_switching_says_whether_the_next_turn_re_sends_the_conversation(store, project, second):
    client = TestClient(create_app(store.path))
    ref = client.post(f"/api/projects/{project.name}/threads", json={"title": "t"}).json()["ref"]
    thread = store.thread_by_ref(project.id, ref)
    store.append_message(thread.id, MessageRole.USER, [])

    r = client.post(f"/api/projects/{project.name}/threads/{ref}/account", json={"account_key": second.key})
    assert r.status_code == 200, r.text
    assert r.json()["account_key"] == second.key
    assert r.json()["catch_up"] is True

    work = accounts.add_account("claude_code", "Employer", tier="work")
    refused = client.post(f"/api/projects/{project.name}/threads/{ref}/account", json={"account_key": work.key})
    assert refused.status_code == 403


def test_the_limit_card_points_to_the_selector_and_offers_no_shortcut():
    info = userfacing.explain("Claude usage limit reached", "claude_code")
    assert "chat header" in info["message"]
    assert info["action"] == {"kind": "switch_model"}


# ---------------------------------------------------------------------------
# The v15 migration: sessions from the shared login are never resumed
# ---------------------------------------------------------------------------


def test_sessions_from_before_accounts_are_never_resumed(tmp_path, pegasus_home):
    path = tmp_path / "old.db"
    s = Store.open(path)
    project = s.create_project("p", tmp_path, "main")
    thread = s.create_thread(project.id, title="t")
    s.close()

    # Rewind it to v14's shape: a session table keyed (thread, provider).
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        DROP TABLE thread_provider_session;
        CREATE TABLE thread_provider_session (
            id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL, provider TEXT NOT NULL,
            provider_session_id TEXT, last_seen_message_seq INTEGER NOT NULL DEFAULT 0,
            context_digest TEXT, last_used_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE (thread_id, provider));
        """
    )
    conn.execute(
        "INSERT INTO thread_provider_session (thread_id, provider, provider_session_id, last_seen_message_seq, created_at, updated_at) "
        "VALUES (?, 'claude_code', 'old-claude', 7, 'x', 'x'), (?, 'gemini_cli', 'old-agy', 7, 'x', 'x')",
        (thread.id, thread.id),
    )
    conn.execute("PRAGMA user_version = 14")
    conn.commit()
    conn.close()

    s = Store.open(path)
    try:
        assert s.provider_session(thread.id, "claude_code", "claude-default") is None
        assert s.provider_session(thread.id, "claude_code", "legacy-shared-login").provider_session_id == "old-claude"
        # agy's login never moved, so its session is still its own.
        assert s.provider_session(thread.id, "gemini_cli", "gemini-default").provider_session_id == "old-agy"
        assert s.thread(thread.id).account_key is None
    finally:
        s.close()
