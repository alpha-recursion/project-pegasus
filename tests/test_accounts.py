"""AI accounts with login folders of their own (phase 3.5a, docs/PLAN-ACCOUNTS-AND-TIERS.md).

Each test states a guardrail and tries to break it. None of them runs a real
CLI: the autouse fixture in conftest.py replaces every status probe, and the
environment tests only inspect what *would* be handed to `claude`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pegasus import accounts, config, doctor


@pytest.fixture(autouse=True)
def _home(pegasus_home: Path) -> Path:
    return pegasus_home


def test_the_defaults_exist_before_anybody_adds_an_account():
    rows = {a.provider: a for a in accounts.list_accounts()}
    assert rows["claude_code"].key == "claude-default"
    assert rows["claude_code"].own_folder is True
    # agy has no verified per-folder setting, so it keeps its own login.
    assert rows["gemini_cli"].own_folder is False
    assert rows["gemini_cli"].folder is None


def test_a_provider_name_means_its_default_account():
    """Sign-in cards and routes written before accounts keep meaning what they meant."""
    assert accounts.get("claude_code").key == "claude-default"
    assert accounts.get("gemini_cli").key == "gemini-default"
    with pytest.raises(KeyError):
        accounts.get("nobody")


def test_the_default_claude_account_never_uses_the_shared_login(pegasus_home):
    """~/.claude is shared with the Claude app and terminals; the default no longer uses it."""
    folder = accounts.get("claude_code").folder
    assert folder is not None
    assert folder.resolve() != (Path.home() / ".claude").resolve()
    assert folder.resolve().is_relative_to(pegasus_home.resolve())


def test_every_claude_process_gets_its_own_folder_and_no_override(monkeypatch):
    for name in accounts.CLAUDE_OVERRIDES:
        monkeypatch.setenv(name, "from-the-environment")
    account = accounts.get("claude_code")

    env, dropped = accounts.account_env(account)

    assert env["CLAUDE_CONFIG_DIR"] == str(account.folder)
    assert account.folder.is_dir()
    for name in accounts.CLAUDE_OVERRIDES:
        if name != "CLAUDE_CONFIG_DIR":
            assert name not in env, name
    assert set(dropped) == set(accounts.CLAUDE_OVERRIDES)


def test_an_enclosing_claude_session_does_not_leak_into_an_account(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "desktop")
    env, _ = accounts.account_env(accounts.get("claude_code"))
    assert not any(k.startswith("CLAUDE_CODE_") for k in env)


def test_gemini_keeps_agy_s_own_login():
    env, dropped = accounts.account_env(accounts.get("gemini_cli"))
    assert dropped == []
    assert env.get("CLAUDE_CONFIG_DIR") != str(accounts.accounts_root())


def test_two_accounts_get_two_folders():
    second = accounts.add_account("claude_code", "Side projects")
    first = accounts.get("claude_code")
    assert second.key != first.key
    assert second.folder != first.folder
    assert accounts.account_env(second)[0]["CLAUDE_CONFIG_DIR"] == str(second.folder)
    # The first account of its kind stays the default.
    assert accounts.default_for("claude_code") == first


def test_adding_refuses_what_is_not_supported():
    # agy has no verified per-folder login, which is also why Work has no Gemini.
    with pytest.raises(ValueError):
        accounts.add_account("gemini_cli", "Another Google")
    with pytest.raises(ValueError):
        accounts.add_account("claude_code", "Elsewhere", tier="shared")
    with pytest.raises(ValueError):
        accounts.add_account("claude_code", "   ")
    accounts.add_account("claude_code", "Side")
    with pytest.raises(ValueError):
        accounts.add_account("claude_code", "side")


def test_the_default_account_cannot_be_removed():
    with pytest.raises(ValueError):
        accounts.remove_account("claude-default")


def test_removing_an_account_deletes_only_its_own_folder(monkeypatch):
    monkeypatch.setattr(accounts.shutil, "which", lambda name: None)  # no real logout
    extra = accounts.add_account("claude_code", "Temporary")
    accounts.account_env(extra)  # creates its folder
    default_folder = accounts.get("claude_code").folder
    accounts.account_env(accounts.get("claude_code"))
    assert extra.folder.is_dir()

    accounts.remove_account(extra.key)

    assert not extra.folder.exists()
    assert default_folder.is_dir()
    assert extra.key not in {a.key for a in accounts.list_accounts()}


def test_renaming_keeps_the_key_and_the_folder():
    extra = accounts.add_account("claude_code", "Old name")
    renamed = accounts.rename_account(extra.key, "New name")
    assert renamed.key == extra.key
    assert renamed.folder == extra.folder
    assert renamed.name == "New name"


def test_an_unreadable_registry_is_never_replaced_by_the_defaults():
    """Silently rewriting it would hide every account the person added."""
    accounts.add_account("claude_code", "Side")
    path = accounts.accounts_root() / "registry.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(RuntimeError):
        accounts.list_accounts()
    assert path.read_text(encoding="utf-8") == "{not json"


def test_work_accounts_live_under_the_work_folder(pegasus_home):
    assert config.tier_home("work") == pegasus_home / "work"
    assert accounts.accounts_root("work") == pegasus_home / "work" / "accounts"
    # No Work defaults: there is no Work-tier Gemini, and no Work account until 3.5b.
    assert accounts.list_accounts("work") == []


def test_a_second_account_signed_in_as_the_same_login_is_found():
    """The browser may already be signed in to another claude.ai account."""
    first = accounts.get("claude_code")
    accounts._remember_email(first, "me@example.com")
    second = accounts.add_account("claude_code", "Second")
    twin = accounts.same_login_as(second, "ME@example.com")
    assert twin is not None and twin.key == first.key
    assert accounts.same_login_as(second, "other@example.com") is None


def test_a_sign_in_as_an_existing_login_is_undone(monkeypatch):
    first = accounts.get("claude_code")
    accounts._remember_email(first, "me@example.com")
    second = accounts.add_account("claude_code", "Second")
    logged_out: list[str] = []
    monkeypatch.setattr(accounts, "_logout", lambda a: logged_out.append(a.key))
    monkeypatch.setattr(accounts, "LOGIN_POLL", 0.05)

    session = accounts.LoginSession(second, None, accepts_code=False, message="opened")
    session.cancel()  # stop its watcher; drive the outcome directly
    session.view.state = "waiting"
    session._succeeded(accounts.AccountStatus("claude_code", "Claude Code", True, True, "ok", account="me@example.com"))

    assert session.view.state == "failed"
    assert logged_out == [second.key]


def test_status_is_cached_per_account(monkeypatch):
    asked: list[str] = []

    def probe(account):
        asked.append(account.key)
        return accounts.AccountStatus("claude_code", "Claude Code", True, account.key == "claude-default", "x")

    monkeypatch.setattr(accounts, "PROBES", {**accounts.PROBES, "claude_code": probe})
    second = accounts.add_account("claude_code", "Second")

    assert accounts.status("claude-default").signed_in is True
    assert accounts.status(second.key).signed_in is False
    assert accounts.status("claude-default").signed_in is True
    assert asked == ["claude-default", second.key]


def test_doctor_passes_with_separate_folders_and_fails_on_a_shared_one():
    accounts.add_account("claude_code", "Second")
    check = doctor.check_accounts()[0]
    assert check.ok, check.detail

    rows = accounts.list_accounts()
    first, second = (a for a in rows if a.provider == "claude_code")
    accounts._remember_email(first, "me@example.com")
    accounts._remember_email(accounts.get(second.key), "me@example.com")
    check = doctor.check_accounts()[0]
    assert not check.ok
    assert "same login" in check.detail


def test_doctor_reports_an_ignored_override(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    check = doctor.check_accounts()[1]
    assert not check.ok and not check.required
    assert "ANTHROPIC_API_KEY" in check.detail
    assert "sk-test" not in check.detail
