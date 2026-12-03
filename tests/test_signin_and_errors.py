"""Signing in from the app, missing project folders, and errors a person can read.

The cases come from a real first run: a chat failed with "OAuth session expired
and could not be refreshed" (Claude Code signed out), and another with
"[WinError 267] The directory name is invalid" (the project's folder was gone).
Both had a fix one click away, and neither said so.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pegasus import accounts, userfacing

# ---------------------------------------------------------------------------
# Plain-language errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,provider,title,kind",
    [
        ("success: Failed to authenticate: OAuth session expired and could not be refreshed",
         "claude_code", "Sign in to Claude Code", "sign_in"),
        ("Not logged in · Please run /login", "gemini_cli", "Sign in to Gemini (Antigravity CLI)", "sign_in"),
        ("Invalid API key", "anthropic", "Anthropic API refused the credentials", "settings"),
        ("could not start claude: [WinError 267] The directory name is invalid",
         "claude_code", "This project's folder is missing", "locate_folder"),
        ("could not start claude: [WinError 2] The system cannot find the file specified",
         "claude_code", "Claude Code isn't installed", "install"),
        ("Claude usage limit reached", "claude_code", "Usage limit reached", "switch_model"),
        ("getaddrinfo failed", "openai", "Couldn't reach the AI service", "retry"),
    ],
)
def test_real_failures_read_as_what_to_do(raw, provider, title, kind):
    info = userfacing.explain(raw, provider, r"D:\gone\project")
    assert info["title"] == title
    assert info["action"]["kind"] == kind
    assert info["technical"] == raw, "the raw error is kept as evidence"
    assert "WinError" not in info["message"] and "OAuth" not in info["message"]


def test_a_missing_folder_names_the_folder():
    info = userfacing.explain("[WinError 267] The directory name is invalid", None, r"D:\projects\missing-app")
    assert r"D:\projects\missing-app" in info["message"]


def test_an_unknown_failure_is_shown_in_its_own_words_not_guessed_at():
    info = userfacing.explain("the frobnicator overheated", "claude_code")
    assert info["title"] == "Something went wrong"
    assert "the frobnicator overheated" in info["message"]


def test_stopping_a_reply_is_not_reported_as_a_failure():
    assert userfacing.explain("Stopped at your request.")["action"] is None


# ---------------------------------------------------------------------------
# Account status probes (against fakes, never this machine's real login)
# ---------------------------------------------------------------------------


class _Ran:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr
        self.error, self.timed_out = None, False

    @property
    def ok(self):
        return self.returncode == 0


def _real_probes(monkeypatch):
    monkeypatch.setattr(accounts, "PROBES", {"claude_code": accounts._probe_claude, "gemini_cli": accounts._probe_agy})


def _cli(monkeypatch, outputs: dict[str, _Ran]):
    monkeypatch.setattr(accounts.shutil, "which", lambda name: f"C:/bin/{name}.exe" if name in outputs else None)
    monkeypatch.setattr(
        accounts.proc, "run",
        lambda command, timeout=None, **kw: outputs[Path(command[0]).stem],
    )


def test_a_signed_out_claude_code_is_reported_as_signed_out(monkeypatch):
    _real_probes(monkeypatch)
    _cli(monkeypatch, {"claude": _Ran(1, '{"loggedIn": false, "authMethod": "none"}')})
    status = accounts.status("claude_code", max_age=0)
    assert status.installed and status.signed_in is False


def test_a_signed_in_claude_code_names_how(monkeypatch):
    _real_probes(monkeypatch)
    _cli(monkeypatch, {"claude": _Ran(0, '{"loggedIn": true, "authMethod": "claude.ai", "email": "me@example.com"}')})
    status = accounts.status("claude_code", max_age=0)
    assert status.signed_in is True
    assert status.account == "me@example.com"
    assert "Claude subscription" in status.detail
    assert status.can_sign_out


def test_an_unreadable_answer_is_unknown_not_signed_out(monkeypatch):
    """An answer nobody could read must not turn a person away from a working account."""
    _real_probes(monkeypatch)
    _cli(monkeypatch, {"claude": _Ran(0, "something unexpected")})
    assert accounts.status("claude_code", max_age=0).signed_in is None


def test_agy_is_signed_in_when_it_lists_models(monkeypatch):
    _real_probes(monkeypatch)
    _cli(monkeypatch, {"agy": _Ran(0, "gemini-3.8-flash\tGemini 3.8 Flash\nclaude-sonnet-4-6\tClaude Sonnet\n")})
    status = accounts.status("gemini_cli", max_age=0)
    assert status.signed_in is True and status.sign_in == "window"


def test_a_missing_cli_is_not_installed(monkeypatch):
    _real_probes(monkeypatch)
    _cli(monkeypatch, {})
    status = accounts.status("claude_code", max_age=0)
    assert not status.installed and status.signed_in is False


def test_peek_never_waits_on_a_cli(monkeypatch):
    """The model list reads sign-in state; it must not block on a slow CLI."""
    def slow(account):
        time.sleep(2)
        return accounts.AccountStatus("claude_code", "Claude Code", True, True, "ok")

    monkeypatch.setattr(accounts, "PROBES", {"claude_code": slow})
    started = time.time()
    assert accounts.peek("claude_code") is None
    assert time.time() - started < 0.5


# ---------------------------------------------------------------------------
# A sign-in session, against a fake CLI
# ---------------------------------------------------------------------------

FAKE_LOGIN = r'''
import sys
print("Opening browser to sign in...", flush=True)
print("If the browser didn't open, visit: https://example.test/oauth?state=abc", flush=True)
print("Paste code here if prompted >", flush=True)
code = sys.stdin.readline().strip()
open(sys.argv[1], "w").write(code)
'''


def test_a_sign_in_relays_the_link_takes_a_code_and_notices_success(monkeypatch, tmp_path):
    received = tmp_path / "code.txt"
    process = subprocess.Popen(
        [sys.executable, "-c", FAKE_LOGIN, str(received)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    # "Signed in" once the fake CLI has been handed the code.
    monkeypatch.setattr(
        accounts, "status",
        lambda provider, max_age=0: accounts.AccountStatus(
            provider, provider, True, received.exists() and received.read_text() == "THE-CODE", "Signed in."
        ),
    )
    monkeypatch.setattr(accounts, "LOGIN_POLL", 0.05)
    session = accounts.LoginSession(accounts.get("claude_code"), process, accepts_code=True, message="opened")

    deadline = time.time() + 10
    while not session.view.url and time.time() < deadline:
        time.sleep(0.05)
    assert session.view.url == "https://example.test/oauth?state=abc"
    assert session.view.state == "waiting"

    session.submit_code("THE-CODE")
    while not session.done and time.time() < deadline:
        time.sleep(0.05)
    assert session.view.state == "succeeded"


def test_a_code_with_a_newline_is_refused(monkeypatch):
    session = accounts.LoginSession.__new__(accounts.LoginSession)
    session.view = accounts.LoginView("x", "claude_code", "waiting", "", accepts_code=True)
    session.process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"], stdin=subprocess.PIPE, text=True)
    session._lock = __import__("threading").Lock()
    try:
        with pytest.raises(ValueError):
            session.submit_code("abc\nrm -rf /")
    finally:
        session.process.kill()


def test_cancelling_stops_the_cli(monkeypatch):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    monkeypatch.setattr(accounts, "LOGIN_POLL", 0.05)
    session = accounts.LoginSession(accounts.get("claude_code"), process, accepts_code=True, message="opened")
    session.cancel()
    assert session.view.state == "cancelled"
    process.wait(timeout=10)


# ---------------------------------------------------------------------------
# The API: missing folders, locate, hide, and a turn refused before it runs
# ---------------------------------------------------------------------------

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from pegasus.api import create_app  # noqa: E402


@pytest.fixture
def client(store, project, pegasus_home):
    return TestClient(create_app(store.path))


def test_a_project_says_whether_its_folder_exists(client, store, project, tmp_path):
    rows = {p["name"]: p for p in client.get("/api/projects").json()}
    assert rows[project.name]["folder_exists"] is True
    assert rows[project.name]["hidden"] is False

    gone = store.create_project("gone", tmp_path / "nowhere", "main")
    rows = {p["name"]: p for p in client.get("/api/projects").json()}
    assert rows[gone.name]["folder_exists"] is False


def test_hiding_keeps_the_project_and_can_be_undone(client, store, project):
    assert client.post(f"/api/projects/{project.name}/hide").json()["hidden"] is True
    assert store.get_project(project.name).hidden_at is not None, "hidden, never deleted"
    assert client.post(f"/api/projects/{project.name}/unhide").json()["hidden"] is False


def test_a_moved_repository_can_be_found_again(client, store, project, tmp_path):
    moved = tmp_path / "moved"
    shutil.copytree(project.repo_path, moved)
    res = client.post(f"/api/projects/{project.name}/relocate", json={"repo_path": str(moved)})
    assert res.status_code == 200, res.text
    assert Path(res.json()["repo_path"]) == moved.resolve()
    assert res.json()["folder_exists"] is True


def test_relocating_to_a_different_repository_is_refused(client, store, project, tmp_path):
    """Judged by the commits this project's tasks started from."""
    from pegasus.enums import ScopeMode
    from pegasus import gitutil

    task = store.create_task(project.id, "t", scope=[("src/**", ScopeMode.WRITE)])
    store.conn.execute("UPDATE task SET base_commit = ? WHERE id = ?", (gitutil.head_sha(project.repo_path), task.id))
    other = tmp_path / "other"
    other.mkdir()
    for args in (["init", "-q"], ["-c", "user.name=x", "-c", "user.email=x@x", "commit", "-q", "--allow-empty", "-m", "unrelated"]):
        subprocess.run(["git", "-C", str(other), *args], check=True, capture_output=True)

    res = client.post(f"/api/projects/{project.name}/relocate", json={"repo_path": str(other)})
    assert res.status_code == 409
    assert "different repository" in res.json()["detail"]
    assert store.get_project(project.name).repo_path == project.repo_path, "a refusal changes nothing"


def test_relocating_to_a_plain_folder_is_refused(client, project, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    res = client.post(f"/api/projects/{project.name}/relocate", json={"repo_path": str(plain)})
    assert res.status_code == 400
    assert "not a Git repository" in res.json()["detail"]


def _thread(client, project):
    return client.post(f"/api/projects/{project.name}/threads", json={"model_key": "claude-code/opus"}).json()["ref"]


def test_a_turn_in_a_missing_folder_is_refused_before_anything_is_stored(client, store, project):
    ref = _thread(client, project)
    store.relocate_project(project.id, Path(project.repo_path).parent / "moved-away")
    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "hello"})
        event = ws.receive_json()
        while event["type"] not in ("error", "turn_start", "message"):
            event = ws.receive_json()
    assert event["type"] == "error"
    assert event["info"]["action"]["kind"] == "locate_folder"
    assert store.list_messages(store.thread_by_ref(project.id, ref).id) == []


def test_a_turn_for_a_signed_out_account_offers_sign_in(client, store, project, monkeypatch):
    monkeypatch.setattr(
        accounts, "PROBES",
        {**accounts.PROBES, "claude_code": lambda account: accounts.AccountStatus("claude_code", "Claude Code", True, False, "Not signed in.")},
    )
    accounts.status("claude_code", max_age=0)  # what peek() will then find
    ref = _thread(client, project)
    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "hello"})
        event = ws.receive_json()
        while event["type"] not in ("error", "turn_start", "message"):
            event = ws.receive_json()
    assert event["type"] == "error"
    # Names the account, so a Work project's card signs in to the Work account.
    assert event["info"]["action"] == {"kind": "sign_in", "provider": "claude_code", "account": "claude-default"}
    assert store.list_messages(store.thread_by_ref(project.id, ref).id) == []


def test_a_stored_failure_is_explained_when_read_back(client, store, project):
    from pegasus.enums import MessageRole, TurnState

    ref = _thread(client, project)
    thread = store.thread_by_ref(project.id, ref)
    message = store.append_message(thread.id, MessageRole.ASSISTANT, [], model_key="claude-code/opus", provider="claude_code", state=TurnState.STREAMING)
    store.finish_message(message.id, [], TurnState.FAILED, error="success: Failed to authenticate: OAuth session expired and could not be refreshed")

    (row,) = [m for m in client.get(f"/api/projects/{project.name}/threads/{ref}").json()["messages"] if m["error"]]
    assert row["error_info"]["title"] == "Sign in to Claude Code"


def test_the_accounts_endpoint_lists_both_clis(client):
    rows = client.get("/api/accounts").json()
    assert {r["provider"] for r in rows} == {"claude_code", "gemini_cli"}


def test_the_model_list_says_whether_the_account_is_signed_in(client, monkeypatch):
    monkeypatch.setattr(
        accounts, "PROBES",
        {**accounts.PROBES, "claude_code": lambda account: accounts.AccountStatus("claude_code", "Claude Code", True, False, "no")},
    )
    accounts.status("claude_code", max_age=0)
    rows = {r["key"]: r for r in client.get("/api/models").json()}
    assert rows["claude-code/opus"]["signed_in"] is False
    assert rows["claude-opus-5"]["signed_in"] is None, "an API model has no CLI login"
