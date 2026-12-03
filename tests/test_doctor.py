"""`pegasus doctor`: can this machine run PEGASUS, and does the hook really launch?

The hook check is the one that matters most: a hook that cannot start answers
nothing, and for Claude Code nothing means *allow*. So the check passes only on
a real refusal, and every other outcome - silence, garbage, a crash, a hang -
must fail it. These tests state that rule from both sides.
"""

from __future__ import annotations

import sys

import pytest

from pegasus import doctor


def test_the_real_hook_launches_and_refuses_the_probe():
    check = doctor.check_hook()
    assert check.ok, check.detail
    assert check.required


@pytest.mark.parametrize(
    "script",
    [
        "pass",                                              # silence: "no opinion" = allow
        "print('not json')",                                 # garbage
        "import sys; sys.exit(3)",                           # a crash
        "print('{\"hookSpecificOutput\": {\"permissionDecision\": \"allow\"}}')",  # the wrong answer
    ],
)
def test_anything_but_a_refusal_fails_the_hook_check(monkeypatch, script):
    monkeypatch.setattr(doctor, "hook_launch_command", lambda: [sys.executable, "-c", script])
    check = doctor.check_hook()
    assert not check.ok
    assert check.fix


def test_a_hook_that_cannot_start_fails(monkeypatch):
    monkeypatch.setattr(doctor, "hook_launch_command", lambda: ["definitely-not-a-real-program-xyz"])
    check = doctor.check_hook()
    assert not check.ok
    assert "could not be started" in check.detail


def test_a_missing_agent_cli_is_reported_but_not_fatal(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    check = doctor.check_cli("claude", "Claude Code CLI", "claude", "install it")
    assert not check.ok and not check.required
    assert check.fix == "install it"


class _Fake:
    def __init__(self, returncode=0, stdout="", stderr="", error=None, timed_out=False):
        self.returncode, self.stdout, self.stderr, self.error, self.timed_out = returncode, stdout, stderr, error, timed_out

    @property
    def ok(self):
        return self.returncode == 0 and not self.error and not self.timed_out


def _fake_claude(monkeypatch, status_json, seen=None):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "C:/bin/claude.exe" if name == "claude" else None)

    def run(command, timeout=None, input=None, **kwargs):
        if command[1:] == ["--version"]:
            return _Fake(stdout="2.1.267 (Claude Code)\n")
        if seen is not None:
            seen.append(kwargs.get("env") or {})
        return _Fake(returncode=0 if '"loggedIn": true' in status_json else 1, stdout=status_json)

    monkeypatch.setattr(doctor.proc, "run", run)


def test_installed_but_signed_out_claude_is_reported_with_the_fix(monkeypatch):
    """`--version` ran fine while every chat turn failed to authenticate; the
    check said ok. Installed is not enough."""
    _fake_claude(monkeypatch, '{"loggedIn": false, "authMethod": "none"}')
    check = doctor.check_claude()
    assert not check.ok
    assert "not signed in" in check.detail
    # Since accounts have their own login folders, a terminal `claude auth login`
    # signs in ~/.claude, which Pegasus does not read: the fix must point to the app.
    assert "Settings" in check.fix and "claude auth login" not in check.fix
    check.fix.encode("cp1252")  # printable on a Windows console, or doctor crashes


def test_signed_in_claude_passes(monkeypatch):
    _fake_claude(monkeypatch, '{"loggedIn": true, "authMethod": "claude.ai"}')
    check = doctor.check_claude()
    assert check.ok
    assert "signed in" in check.detail


def test_the_sign_in_check_asks_without_the_enclosing_session(monkeypatch):
    """The check must see what a chat sees, or the two disagree."""
    monkeypatch.setenv("CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH", "1")
    seen: list = []
    _fake_claude(monkeypatch, '{"loggedIn": true}', seen)
    doctor.check_claude()
    assert seen and "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH" not in seen[0]


def test_ready_depends_only_on_required_checks():
    checks = [
        doctor.Check("python", "Python", True, True, ""),
        doctor.Check("claude", "Claude", False, False, ""),
        doctor.Check("agy", "agy", False, False, ""),
    ]
    result = doctor.report(checks)
    assert result["ready"] is True
    assert result["has_agent"] is False
    checks.append(doctor.Check("hook", "Hook", False, True, ""))
    assert doctor.report(checks)["ready"] is False


def test_the_api_reports_the_dashboard_files_too(pegasus_home):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from pegasus.api import create_app

    body = TestClient(create_app(pegasus_home / "p.db")).get("/api/doctor").json()
    keys = [c["key"] for c in body["checks"]]
    assert keys[:3] == ["python", "ui", "hook"]
    hook = next(c for c in body["checks"] if c["key"] == "hook")
    assert hook["ok"], hook["detail"]


def test_the_ui_location_can_be_configured(monkeypatch, tmp_path):
    """The installer ships the web bundle outside the Python package."""
    from pegasus import api

    monkeypatch.setenv(api.UI_DIST_ENV, str(tmp_path))
    assert api._ui_dist() == tmp_path
