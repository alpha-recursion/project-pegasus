"""Permission modes and held tool calls (plan phase 6, pegasus/permissions.py).

The rules: a new chat starts on Ask, an existing one keeps Auto; in Ask a call
the grants do not cover is held for the person, never decided by silence, and
the floor (.git, .env, outside the repository, mutating git) is never asked
about; in Plan nothing in the repository changes; the CLI is launched in its
own plan mode and the hook outlasts the five-minute wait.
"""

from __future__ import annotations

import threading
import time

import pytest

from pegasus import permissions, prompt
from pegasus.db.store import Store
from pegasus.enums import Intent, ScopeMode
from pegasus.models import Model
from pegasus.providers.base import TurnRequest
from pegasus.providers.claude_code import ClaudeCodeProvider


@pytest.fixture
def thread(store: Store, project):
    return store.create_thread(project.id, title="t")


def _mode(store: Store, thread, mode: str):
    return store.set_thread_permission_mode(thread.id, mode)


def _answer_soon(store_path, thread_id: int, decision: str, delay: float = 0.2):
    """Answer the first pending request from another connection, as the API would."""

    def run():
        other = Store.open(store_path)
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                rows = other.list_permission_requests(thread_id)
                if rows:
                    time.sleep(delay)
                    permissions.answer(other, other.thread(thread_id), rows[0]["id"], decision, "test")
                    return
                time.sleep(0.05)
        finally:
            other.close()

    t = threading.Thread(target=run)
    t.start()
    return t


def _db_path(store: Store) -> str:
    return store.conn.execute("PRAGMA database_list").fetchone()[2]


def test_a_new_chat_starts_on_ask_and_an_unknown_mode_is_refused(store, thread):
    assert thread.permission_mode == "ask"
    with pytest.raises(ValueError):
        store.set_thread_permission_mode(thread.id, "bypass")


def test_auto_refuses_what_the_grants_do_not_cover_without_asking(store, project, thread):
    _mode(store, thread, "auto")
    decision = permissions.judge(store, project, store.thread(thread.id), paths=["src/a.py"], tool="Edit", timeout=0)
    assert not decision.allowed
    assert store.list_permission_requests(thread.id, pending_only=False) == []


def test_ask_allows_inside_the_grants_without_a_prompt(store, project, thread):
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE, granted_by="t")
    decision = permissions.judge(store, project, store.thread(thread.id), paths=["src/a.py"], tool="Edit")
    assert decision.allowed
    assert store.list_permission_requests(thread.id, pending_only=False) == []


def test_ask_holds_and_allow_once_lets_one_call_through(store, project, thread):
    t = _answer_soon(_db_path(store), thread.id, "once")
    decision = permissions.judge(store, project, store.thread(thread.id), paths=["src/a.py"], tool="Edit", poll=0.05)
    t.join()
    assert decision.allowed
    # Once is once: nothing was granted.
    assert store.list_thread_scope(thread.id) == []


def test_allow_path_grants_the_folder_with_a_name_on_it(store, project, thread):
    t = _answer_soon(_db_path(store), thread.id, "path")
    decision = permissions.judge(store, project, store.thread(thread.id), paths=["src/app/a.py"], tool="Edit", poll=0.05)
    t.join()
    assert decision.allowed
    grants = store.list_thread_scope(thread.id)
    assert [(g.path_glob, g.granted_by) for g in grants] == [("src/app/**", "test")]


def test_deny_refuses_and_the_model_is_told_not_to_work_round_it(store, project, thread):
    t = _answer_soon(_db_path(store), thread.id, "deny")
    decision = permissions.judge(store, project, store.thread(thread.id), paths=["a.py"], tool="Write", poll=0.05)
    t.join()
    assert not decision.allowed
    assert "refused" in decision.reason


def test_no_answer_is_a_denial_never_an_allow(store, project, thread):
    decision = permissions.judge(
        store, project, store.thread(thread.id), paths=["a.py"], tool="Write", timeout=0.2, poll=0.05
    )
    assert not decision.allowed
    (row,) = store.list_permission_requests(thread.id, pending_only=False)
    assert (row["status"], row["decision"]) == ("denied", "timeout")


@pytest.mark.parametrize("path", [".env", ".git/config", "../outside.py", "C:/elsewhere/x.py"])
def test_the_floor_is_never_asked_about(store, project, thread, path):
    decision = permissions.judge(store, project, store.thread(thread.id), paths=[path], tool="Write", timeout=5)
    assert not decision.allowed
    assert store.list_permission_requests(thread.id, pending_only=False) == []


def test_a_mutating_git_command_is_floor_but_a_seen_write_is_askable(store, project, thread):
    refused = permissions.judge(store, project, store.thread(thread.id), command="git commit -m x", timeout=5)
    assert not refused.allowed
    assert store.list_permission_requests(thread.id, pending_only=False) == []

    held = permissions.judge(
        store, project, store.thread(thread.id), command="echo hi > notes/a.txt", timeout=0.1, poll=0.05
    )
    assert not held.allowed
    (row,) = store.list_permission_requests(thread.id, pending_only=False)
    assert row["kind"] == "command" and row["suggested_glob"] == "notes/**"


def test_a_read_only_command_is_not_held(store, project, thread):
    assert permissions.judge(store, project, store.thread(thread.id), command="git log --oneline").allowed


def test_plan_mode_refuses_every_write_and_writing_commands(store, project, thread):
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE, granted_by="t")
    _mode(store, thread, "plan")
    current = store.thread(thread.id)
    assert not permissions.judge(store, project, current, paths=["src/a.py"], tool="Edit").allowed
    assert not permissions.judge(store, project, current, command="echo x > src/a.py").allowed
    assert not permissions.judge(store, project, current, command="pytest -q").allowed
    assert permissions.judge(store, project, current, command="git status").allowed
    assert permissions.judge(store, project, current, paths=["src/a.py"], intent=Intent.READ, tool="Read").allowed
    assert store.list_permission_requests(thread.id, pending_only=False) == []


def test_plan_mode_allows_only_the_clis_own_plan_file(store, project, thread, tmp_path, monkeypatch):
    config = tmp_path / "claude-account"
    (config / "plans").mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    current = _mode(store, thread, "plan")
    plan_file = str(config / "plans" / "my-plan.md")
    assert permissions.judge(store, project, current, paths=[plan_file], tool="Write").allowed
    assert not permissions.judge(store, project, current, paths=[str(config / "settings.json")], tool="Write").allowed
    assert not permissions.judge(store, project, current, paths=[plan_file], tool="Bash").allowed


def test_stopping_denies_what_is_still_waiting(store, thread):
    row = store.create_permission_request(
        thread.id, tool="Edit", kind="path", target="a.py", reason="r", suggested_glob="a.py"
    )
    assert permissions.deny_pending(store, thread.id) == 1
    settled = store.permission_request(row["id"])
    assert (settled["status"], settled["decision"]) == ("denied", "stopped")
    # The first answer wins; a late click changes nothing.
    after = permissions.answer(store, store.thread(thread.id), row["id"], "once", "late")
    assert after["status"] == "denied"


def _request(mode: str) -> TurnRequest:
    model = Model(
        id=1, key="claude-code/haiku", provider_id=1, display_name="Haiku",
        capabilities={"alias": "haiku"}, created_at="", updated_at="",
    )
    return TurnRequest(model=model, history=[], options={"settings": {"hooks": {}}, "permission_mode": mode})


def test_plan_mode_launches_the_cli_in_its_own_plan_mode():
    client = ClaudeCodeProvider()
    plan = client.session_argv(_request("plan"), None)
    ask = client.session_argv(_request("ask"), None)
    assert plan[plan.index("--permission-mode") + 1] == "plan"
    assert ask[ask.index("--permission-mode") + 1] == "bypassPermissions"
    # A mode change is a different process key, so the runtime restarts and resumes.
    assert client.session_key(_request("plan")) != client.session_key(_request("ask"))


def test_the_hook_outlasts_the_wait(store, project, thread):
    from pegasus.conversation import ConversationEngine

    engine = ConversationEngine(store, project)
    model = Model(
        id=1, key="claude-code/haiku", provider_id=1, display_name="Haiku",
        capabilities={"alias": "haiku", "runtime": True}, created_at="", updated_at="",
    )
    options = engine._runtime_options(store.thread(thread.id), model, None, ClaudeCodeProvider())
    hook = options["settings"]["hooks"]["PreToolUse"][0]["hooks"][0]
    assert hook["timeout"] > permissions.ASK_TIMEOUT_SECONDS
    assert options["permission_mode"] == "ask"


def test_the_packet_says_what_each_mode_means(store, project, thread):
    ask = prompt.build_conversation_prompt(store, project, store.thread(thread.id))
    assert "asks the person first" in ask
    plan = prompt.build_conversation_prompt(store, project, _mode(store, thread, "plan"))
    assert "## Plan mode" in plan and "ExitPlanMode" in plan
    advisory = prompt.write_policy(store, store.thread(thread.id), enforced=False)
    assert "Plan mode" in advisory and "refuses changes" not in advisory


def test_an_existing_chat_migrates_to_auto(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    s = Store.open(path)
    s.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE thread DROP COLUMN permission_mode")
    conn.execute("DROP TABLE permission_request")
    conn.execute("PRAGMA user_version = 18")
    conn.commit()
    conn.close()
    s = Store.open(path)
    try:
        cols = {r[1]: r[4] for r in s.conn.execute("PRAGMA table_info(thread)")}
        assert cols["permission_mode"] == "'auto'"
        s.conn.execute("SELECT * FROM permission_request").fetchall()
    finally:
        s.close()
