from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from pegasus.db.store import Store
from pegasus.enums import CheckKind, CommandSource

#: A check the tests can steer, in two ways.
#:
#: The marker file makes a single task red on its own. The *pair* makes two tasks
#: that are each green in isolation red once merged, which is the only way to
#: exercise the integration gate honestly: the case README section 11.4 exists for
#: cannot be built out of changes that fail their own worktree's checks.
CHECK_SCRIPT = '''import pathlib, sys
if pathlib.Path("src/BROKEN.txt").exists():
    print("FAILED tests/test_reports.py::test_totals - boom")
    sys.exit(1)
if pathlib.Path("src/half_a.py").exists() and pathlib.Path("src/half_b.py").exists():
    print("FAILED tests/test_reports.py::test_halves_agree - only broken together")
    sys.exit(1)
print("1 passed")
'''


def check_command() -> str:
    """Quoted: the interpreter path routinely contains a space."""
    return f'"{sys.executable}" check.py'


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _no_real_accounts(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory):
    """Tests never ask this machine's real Claude Code or agy about their login.

    `accounts` probes the installed CLIs, and the chat socket refuses a turn for
    a signed-out account - so without this, a test's outcome would depend on
    whether whoever runs it happens to be signed in. Every probe reports
    "unknown" (which refuses nothing) unless a test installs its own.
    """
    from pegasus import accounts

    # The account registry and every account's login folder live under
    # PEGASUS_HOME. A test that never asked for `pegasus_home` must still not
    # create them in this machine's real ~/.pegasus.
    if not os.environ.get("PEGASUS_HOME"):
        monkeypatch.setenv("PEGASUS_HOME", str(tmp_path_factory.mktemp("home")))

    def unknown(provider: str):
        return lambda account: accounts.AccountStatus(provider, provider, True, None, "test: not probed")

    monkeypatch.setattr(accounts, "PROBES", {p: unknown(p) for p in accounts.PROBES})
    accounts._cache.clear()
    yield
    accounts._cache.clear()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store.open(tmp_path / "pegasus.db")
    yield s
    s.close()


@pytest.fixture
def pegasus_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("PEGASUS_HOME", str(home))
    return home


# ---------------------------------------------------------------------------
# Repositories
#
# The tests drive real `git`, which is deliberate - the bugs worth catching here
# are in how git actually behaves. What is *not* worth paying for is building the
# same one-commit repository from scratch several hundred times: that is five
# subprocesses and about a second on Windows, and it was the largest single cost
# in the suite.
#
# So each shape is built once per session and copied per test. A git repository is
# self-contained and relocatable - `git init` writes no absolute paths into
# `.git/config` - so a copy is a real repository, and every test still gets its own
# to commit to, branch, and hang worktrees off. Nothing about coverage changes;
# only the setup cost does.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def _plain_repo_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = tmp_path_factory.mktemp("template-plain") / "target"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("target repo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo


@pytest.fixture(scope="session")
def _checked_repo_template(tmp_path_factory: pytest.TempPathFactory, _plain_repo_template: Path) -> Path:
    """The plain repo plus a runnable check, committed."""
    repo = tmp_path_factory.mktemp("template-checked") / "target"
    shutil.copytree(_plain_repo_template, repo)
    (repo / "check.py").write_text(CHECK_SCRIPT, encoding="utf-8")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "keep.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add checks")
    return repo


@pytest.fixture
def git_repo(tmp_path: Path, _plain_repo_template: Path) -> Path:
    """A real repository with one commit - detection and init both need a HEAD."""
    repo = tmp_path / "target"
    shutil.copytree(_plain_repo_template, repo)
    return repo


@pytest.fixture
def checked_repo(tmp_path: Path, _checked_repo_template: Path) -> Path:
    """A repository whose checks are real commands with a steerable result."""
    repo = tmp_path / "target"
    shutil.copytree(_checked_repo_template, repo)
    return repo


@pytest.fixture
def project(store: Store, git_repo: Path):
    return store.create_project(name="target", repo_path=git_repo, default_branch="main")


@pytest.fixture
def checked_project(store: Store, checked_repo: Path):
    """A project whose verification contract is one command that really runs."""
    project = store.create_project(name="target", repo_path=checked_repo, default_branch="main")
    store.set_verification_command(
        project.id, CheckKind.TEST, check_command(), source=CommandSource.CONFIGURED
    )
    return project


@pytest.fixture
def agent(store: Store):
    provider = store.upsert_provider("anthropic", max_concurrent=2)
    return store.register_agent("claude", "claude_code", provider.id)


@pytest.fixture
def other_agent(store: Store):
    provider = store.upsert_provider("google", max_concurrent=1)
    return store.register_agent("antigravity", "antigravity", provider.id)
