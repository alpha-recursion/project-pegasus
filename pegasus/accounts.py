"""The AI accounts PEGASUS drives, and signing in to them from inside the app.

Claude Code and agy each hold their own login. PEGASUS never sees a password or
a token: it asks the CLI whether it is signed in, and when it is not, it starts
the CLI's *own* sign-in flow - which opens the person's browser at the vendor's
page - and watches until the CLI says it worked.

**Accounts, not providers** (docs/PLAN-ACCOUNTS-AND-TIERS.md, phase 3.5a). Claude
Code keeps one login per config folder, so holding several logins means
holding several folders. Each account is a row in a small registry
(`<tier home>/accounts/registry.json`) with a login folder of its own beside it,
handed to every `claude` process as `CLAUDE_CONFIG_DIR` by `account_env` - the
status probe, the sign-in, the sign-out, every chat turn and the usage report.
Verified against Claude Code 2.1.267 that all four read the folder and that
`~/.claude` is left untouched. The default Claude account therefore no longer
shares `~/.claude` with the Claude desktop app and terminals; whether that
sharing caused the observed sign-outs is a hypothesis, not established.

agy has no equivalent setting that has been verified, so the Gemini account
uses agy's own login (`own_folder` False). There is no Work-tier Gemini (owner's
decision, 2026-11-14).

An account belongs to one tier for its whole life. `account_for_turn` is the
one rule that decides which account a turn in a project of a given tier may
use, and refuses anything that would cross tiers; the engine, the chat socket's
preflight and the model picker all ask it, so they cannot disagree (3.5b).

**Status is free; a turn is not.** `claude auth status` and `agy models` ask the
CLI about its login without contacting a model, so they may be run to fill a
screen. Results are cached briefly per account; the model list reads only the
cache and never waits on a CLI.

Two sign-in flows, because the two CLIs offer different things:

- **Claude Code** has `claude auth login`: it opens the browser, prints a
  fallback link, and waits for a code the sign-in page shows when it cannot
  hand back automatically. All three are surfaced in the app.
- **agy** has no sign-in command - it signs in when started interactively. So
  PEGASUS opens agy in its own console window and watches for the login.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import config, obslog, proc
from . import tiers
from .tiers import TIER_LABEL, TierRefused

log = obslog.get_logger("accounts")

#: How long a status answer is trusted. Short, because a person who just signed
#: in from a terminal should see it within a moment.
STATUS_TTL = 30.0
STATUS_TIMEOUT = 30.0
#: How long a sign-in may stay open before it is given up on.
LOGIN_TIMEOUT = 15 * 60.0
LOGIN_POLL = 2.0

URL = re.compile(r"https://\S+")

PROVIDER_LABEL = {"claude_code": "Claude Code", "gemini_cli": "Gemini (Antigravity CLI)"}

#: Variables that would make a `claude` process use some login other than the
#: account's own folder. Dropped for every account, and reported, because an
#: account that silently answered as somebody else is the failure tiers exist
#: to prevent (guardrail 7). `without_parent_session` deliberately *keeps* these
#: for the frozen task adapter; accounts do not.
CLAUDE_OVERRIDES: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CONFIG_DIR",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
)


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    #: Stable id, also the login folder's name. Referenced by plain string
    #: (like `message.model_key`), so history outlives a removed account.
    key: str
    provider: str
    #: The person's name for it ("Personal", "Side project").
    name: str
    tier: str
    #: True: a login folder of its own under the tier's `accounts/`. False: the
    #: CLI's default login (agy, which has no verified per-folder setting).
    own_folder: bool
    created_at: str = ""
    #: Who was last seen signed in to it. Display only; never a credential.
    email: str | None = None

    @property
    def folder(self) -> Path | None:
        return accounts_root(self.tier) / self.key if self.own_folder else None

    @property
    def cache_key(self) -> str:
        return f"{self.tier}/{self.key}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key, "provider": self.provider, "name": self.name, "tier": self.tier,
            "own_folder": self.own_folder, "created_at": self.created_at, "email": self.email,
        }


#: The accounts that exist before anybody adds one, so today's behaviour holds.
DEFAULTS: tuple[dict[str, Any], ...] = (
    {"key": "claude-default", "provider": "claude_code", "name": "Claude", "own_folder": True},
    {"key": "gemini-default", "provider": "gemini_cli", "name": "Gemini", "own_folder": False},
)

_registry_lock = threading.RLock()


def accounts_root(tier: str = "personal") -> Path:
    return config.tier_home(tier) / "accounts"


def _registry_path(tier: str) -> Path:
    return accounts_root(tier) / "registry.json"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read(tier: str) -> list[Account]:
    path = _registry_path(tier)
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        rows = None
    except (OSError, ValueError) as exc:
        # A registry that cannot be read must not be silently replaced by the
        # defaults: that would hide every account the person added.
        raise RuntimeError(f"the account registry at {path} cannot be read: {exc}") from exc
    if rows is None:
        return []
    out = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("key") and r.get("provider"):
            out.append(Account(
                key=str(r["key"]), provider=str(r["provider"]), name=str(r.get("name") or r["key"]),
                tier=tier, own_folder=bool(r.get("own_folder", True)),
                created_at=str(r.get("created_at") or ""), email=r.get("email") or None,
            ))
    return out


def _write(tier: str, accounts: list[Account]) -> None:
    path = _registry_path(tier)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    rows = [{k: v for k, v in a.as_dict().items() if k != "tier"} for a in accounts]
    tmp.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def list_accounts(tier: str = "personal") -> list[Account]:
    """This tier's accounts, creating the defaults the first time (Personal only)."""
    with _registry_lock:
        accounts = _read(tier)
        if tier == "personal":
            have = {a.provider for a in accounts}
            missing = [d for d in DEFAULTS if d["provider"] not in have]
            if missing:
                accounts += [Account(tier=tier, created_at=_now(), **d) for d in missing]
                _write(tier, accounts)
        return accounts


def every_account() -> list[Account]:
    """Both tiers, for the checks that must look across them (a duplicate login)."""
    return [a for tier in config.TIERS for a in list_accounts(tier)]


def get(ref: str) -> Account:
    """An account by key, or a provider's default account by provider name.

    Accepting a provider name keeps every caller written before accounts (the
    sign-in card, `/api/accounts/claude_code/login`) meaning what it meant.
    """
    accounts = every_account()
    for a in accounts:
        if a.key == ref:
            return a
    # A provider name means that provider's default account *in the tier the
    # current request is about* (Personal outside the API) - never the other
    # tier's, so a Work screen's "Sign in to Claude Code" signs in to Work.
    default = default_for(ref, tiers.current.get())
    if default is not None:
        return default
    raise KeyError(ref)


def default_for(provider: str, tier: str = "personal") -> Account | None:
    """The account a provider's turns use when nothing chose another: the first
    one of that provider in the tier. Per-thread choice is phase 3.5c."""
    for a in list_accounts(tier):
        if a.provider == provider:
            return a
    return None


def add_account(provider: str, name: str, tier: str = "personal") -> Account:
    """A new account with a login folder of its own, in `tier` for good.

    Only Claude Code can hold more than one login (agy's folder setting is
    unverified), which is also why there is no Work-tier Gemini. A Work account
    lives in the Work home, beside Work's database."""
    if provider != "claude_code":
        raise ValueError("only Claude Code accounts can be added; Gemini uses agy's own login")
    if tier not in config.TIERS:
        raise ValueError(f"unknown tier {tier!r}")
    name = " ".join(name.split())[:60]
    if not name:
        raise ValueError("give the account a name")
    with _registry_lock:
        accounts = list_accounts(tier)
        if any(a.name.casefold() == name.casefold() for a in accounts):
            raise ValueError(f"an account called {name!r} already exists")
        taken = {a.key for a in every_account()}
        n = 2
        while f"claude-{n}" in taken or (accounts_root(tier) / f"claude-{n}").exists():
            n += 1
        account = Account(key=f"claude-{n}", provider=provider, name=name, tier=tier, own_folder=True, created_at=_now())
        _write(tier, accounts + [account])
        return account


def rename_account(ref: str, name: str) -> Account:
    name = " ".join(name.split())[:60]
    if not name:
        raise ValueError("give the account a name")
    account = get(ref)
    with _registry_lock:
        accounts = list_accounts(account.tier)
        if any(a.name.casefold() == name.casefold() and a.key != account.key for a in accounts):
            raise ValueError(f"an account called {name!r} already exists")
        updated = [Account(**{**asdict(a), "name": name}) if a.key == account.key else a for a in accounts]
        _write(account.tier, updated)
    return get(account.key)


def remove_account(ref: str) -> None:
    """Forget an account: sign it out, then delete its login folder.

    The default account of a provider cannot be removed - every chat that has
    not chosen one would have nowhere to go. Messages that name a removed
    account keep its key; history is not rewritten.
    """
    account = get(ref)
    if default_for(account.provider, account.tier) == account:
        raise ValueError("the first account of each kind is the default and cannot be removed")
    if account.provider == "claude_code" and account.folder and shutil.which("claude"):
        env, _ = account_env(account)
        proc.run([shutil.which("claude") or "claude", "auth", "logout"], timeout=STATUS_TIMEOUT, env=env)
    with _registry_lock:
        _write(account.tier, [a for a in list_accounts(account.tier) if a.key != account.key])
    folder = account.folder
    if folder is not None and folder.is_dir() and folder.parent == accounts_root(account.tier):
        shutil.rmtree(folder, ignore_errors=True)
    forget(account.key)


def _remember_email(account: Account, email: str | None) -> None:
    if not email or email == account.email:
        return
    with _registry_lock:
        accounts = list_accounts(account.tier)
        _write(account.tier, [Account(**{**asdict(a), "email": email}) if a.key == account.key else a for a in accounts])


def same_login_as(account: Account, email: str | None) -> Account | None:
    """Another account, in either tier, already signed in as this email."""
    if not email:
        return None
    for other in every_account():
        if other.key != account.key and other.email and other.email.casefold() == email.casefold():
            return other
    return None


# ---------------------------------------------------------------------------
# The seal: which account a turn may use
# ---------------------------------------------------------------------------


def account_for_turn(provider: str | None, tier: str, chosen: str | None = None) -> Account | None:
    """The account a turn in a `tier` project answers as, or a refusal.

    - A CLI provider (Claude Code, agy) answers as its default account *in the
      project's tier*. With none there, the turn is refused - never run on the
      machine's own login, which is what the engine did before accounts and
      would put a Work prompt on a personal login (or the reverse).
    - An API provider has no account: it answers with whatever key this
      machine's environment holds, which belongs to no tier. Allowed in
      Personal, as it always was; refused in Work.
    - Returns None only for an API provider in Personal (and for no provider).

    `chosen` is the account a chat picked (phase 3.5c). It is used only while
    the chat's provider is that account's; it must be in the project's tier or
    the turn is refused, exactly as a default would be. A chosen account that
    has since been removed is refused, never quietly replaced by the default:
    that would change who answers without anybody deciding it.

    No setting, flag or argument relaxes this (guardrail 3). It is asked before
    any prompt is built.
    """
    if provider is None:
        return None
    label = TIER_LABEL.get(tier, tier)
    if provider in PROBES and chosen:
        picked = next((a for a in every_account() if a.key == chosen), None)
        if picked is None:
            if provider in MULTI_ACCOUNT:
                raise TierRefused(
                    "the account this chat was using has been removed. "
                    "Pick an account in the chat header."
                )
        elif picked.provider == provider:
            if picked.tier != tier:
                raise TierRefused(f"{picked.name} is not a {label} account.")
            return picked
    if provider in PROBES:
        account = default_for(provider, tier)
        if account is None:
            if provider == "gemini_cli":
                raise TierRefused(f"Gemini is not available in {label} projects.")
            raise TierRefused(
                f"there is no {label} {PROVIDER_LABEL.get(provider, provider)} account. "
                f"Add one in Settings, under AI accounts."
            )
        if account.tier != tier:  # cannot happen through default_for; checked anyway
            raise TierRefused(f"{account.name} is not a {label} account.")
        return account
    if tier != "personal":
        raise TierRefused(f"only Claude Code accounts can answer in {label} projects.")
    return None


# ---------------------------------------------------------------------------
# The environment every CLI process for an account runs with
# ---------------------------------------------------------------------------


def account_env(account: Account, base: dict[str, str] | None = None) -> tuple[dict[str, str], list[str]]:
    """The environment for a CLI acting as `account`, and the overrides dropped.

    Starts from `without_parent_session` - never the enclosing Claude Code
    session's socket or host-refreshed login - then, for Claude, removes every
    variable that would answer as some other login and points
    `CLAUDE_CONFIG_DIR` at the account's own folder. The dropped names are
    returned so the UI can say an override was ignored rather than hide it.
    """
    from .adapters.claude_code import without_parent_session

    env = without_parent_session(dict(os.environ if base is None else base))
    dropped: list[str] = []
    if account.provider == "claude_code":
        for name in CLAUDE_OVERRIDES:
            if name in env:
                dropped.append(name)
                env.pop(name)
        if account.folder is not None:
            account.folder.mkdir(parents=True, exist_ok=True)
            env["CLAUDE_CONFIG_DIR"] = str(account.folder)
    return env, dropped


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


@dataclass
class AccountStatus:
    provider: str
    label: str
    installed: bool
    #: True / False, or None when the CLI's answer could not be read.
    signed_in: bool | None
    detail: str
    #: Who is signed in, when the CLI says (an email address or plan name).
    account: str | None = None
    #: "in_app" (the whole flow runs here) or "window" (the CLI's own window).
    sign_in: str = "in_app"
    can_sign_out: bool = False
    checked_at: float = field(default_factory=time.time)
    #: Which registry account this describes. Filled in by `status`.
    key: str = ""
    name: str = ""
    tier: str = "personal"
    own_folder: bool = False
    is_default: bool = False
    #: Environment variables that would have overridden this login and were ignored.
    overrides_ignored: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _probe_claude(account: Account) -> AccountStatus:
    label = PROVIDER_LABEL["claude_code"]
    path = shutil.which("claude")
    if not path:
        return AccountStatus("claude_code", label, False, False, "Claude Code is not installed on this computer.")
    env, _ = account_env(account)
    result = proc.run([path, "auth", "status", "--json"], timeout=STATUS_TIMEOUT, env=env)
    try:
        status = json.loads(result.stdout)
    except ValueError:
        status = None
    if not isinstance(status, dict) or "loggedIn" not in status:
        return AccountStatus("claude_code", label, True, None, "Could not read Claude Code's sign-in status.")
    if not status.get("loggedIn"):
        return AccountStatus("claude_code", label, True, False, "Not signed in.")
    email = status.get("email") or status.get("orgName") or None
    method = {"claude.ai": "Claude subscription", "console": "Anthropic Console"}.get(
        str(status.get("authMethod")), str(status.get("authMethod") or "signed in")
    )
    plan = status.get("subscriptionType")
    detail = f"Signed in with {method}" + (f" ({plan})" if plan else "") + "."
    return AccountStatus("claude_code", label, True, True, detail, account=email, can_sign_out=True)


def _probe_agy(account: Account) -> AccountStatus:
    label = PROVIDER_LABEL["gemini_cli"]
    path = shutil.which("agy")
    if not path:
        return AccountStatus("gemini_cli", label, False, False, "The Antigravity CLI (agy) is not installed.", sign_in="window")
    env, _ = account_env(account)
    result = proc.run([path, "models"], timeout=STATUS_TIMEOUT, env=env)
    listed = [line for line in result.stdout.splitlines() if "\t" in line]
    if result.ok and listed:
        return AccountStatus("gemini_cli", label, True, True, f"Signed in ({len(listed)} models available).", sign_in="window")
    from .adapters.claude_code import is_auth_failure  # the shared vocabulary of "not signed in"

    text = f"{result.stdout}\n{result.stderr}"
    if is_auth_failure(text) or re.search(r"sign.?in|log.?in|login", text, re.I):
        return AccountStatus("gemini_cli", label, True, False, "Not signed in.", sign_in="window")
    return AccountStatus("gemini_cli", label, True, None, "Could not tell whether agy is signed in.", sign_in="window")


#: Providers that can hold more than one account, so a chat can choose one.
MULTI_ACCOUNT: frozenset[str] = frozenset({"claude_code"})

#: One probe per provider, given the account to ask about.
PROBES: dict[str, Callable[[Account], AccountStatus]] = {
    "claude_code": _probe_claude,
    "gemini_cli": _probe_agy,
}

_cache: dict[str, AccountStatus] = {}
_cache_lock = threading.Lock()
_refreshing: set[str] = set()


def _decorate(account: Account, found: AccountStatus) -> AccountStatus:
    found.key = account.key
    found.name = account.name
    found.tier = account.tier
    found.own_folder = account.own_folder
    found.is_default = default_for(account.provider, account.tier) == account
    found.overrides_ignored = account_env(account)[1]
    return found


def status(ref: str, max_age: float = STATUS_TTL) -> AccountStatus:
    """An account's status (by key, or a provider's default), asking the CLI if
    the cached answer is too old."""
    account = get(ref)
    if account.provider not in PROBES:
        raise KeyError(ref)
    with _cache_lock:
        cached = _cache.get(account.cache_key)
    if cached and time.time() - cached.checked_at <= max_age:
        return cached
    fresh = _decorate(account, PROBES[account.provider](account))
    if fresh.signed_in and fresh.account:
        _remember_email(account, fresh.account)
    with _cache_lock:
        _cache[account.cache_key] = fresh
    return fresh


def all_statuses(max_age: float = STATUS_TTL, tier: str = "personal") -> list[AccountStatus]:
    # In parallel: agy takes seconds to answer, and a screen waiting on each in
    # series waits for the sum.
    accounts = [a for a in list_accounts(tier) if a.provider in PROBES]
    results: dict[str, AccountStatus] = {}
    threads = [
        threading.Thread(target=lambda a=a: results.__setitem__(a.key, status(a.key, max_age)))
        for a in accounts
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return [results[a.key] for a in accounts if a.key in results]


def peek(ref: str) -> bool | None:
    """Signed in, as last known - never waits on a CLI.

    For the model list, which must not block. A stale or missing answer starts a
    refresh in the background and returns what is known now (None if nothing).
    """
    try:
        account = get(ref)
    except (KeyError, RuntimeError):
        return None
    if account.provider not in PROBES:
        return None
    with _cache_lock:
        cached = _cache.get(account.cache_key)
        stale = cached is None or time.time() - cached.checked_at > STATUS_TTL
        if stale and account.cache_key not in _refreshing:
            _refreshing.add(account.cache_key)
            threading.Thread(target=_refresh_in_background, args=(account,), daemon=True).start()
    return cached.signed_in if cached else None


def _refresh_in_background(account: Account) -> None:
    try:
        status(account.key, max_age=0)
    except Exception as exc:  # a status probe failing must never break the model list
        log.warning("ACCOUNT_STATUS_FAILED", f"{account.key}: {exc}", error_type=type(exc).__name__)
    finally:
        with _cache_lock:
            _refreshing.discard(account.cache_key)


def forget(ref: str) -> None:
    try:
        key = get(ref).cache_key
    except (KeyError, RuntimeError):
        return
    with _cache_lock:
        _cache.pop(key, None)


# ---------------------------------------------------------------------------
# Sign-in sessions
# ---------------------------------------------------------------------------


@dataclass
class LoginView:
    id: str
    provider: str
    #: starting -> waiting -> succeeded | failed | cancelled
    state: str
    message: str
    #: The sign-in page, for when the browser did not open by itself.
    url: str | None = None
    #: Whether a pasted code is accepted (Claude Code's fallback).
    accepts_code: bool = False
    started_at: float = field(default_factory=time.time)
    #: The account being signed in to, and who it turned out to be.
    key: str = ""
    email: str | None = None


class LoginSession:
    """One sign-in attempt, watched until the CLI reports a login or gives up.

    The CLI does the signing in; this only starts it, relays what it prints that
    a person needs (the link), passes on a pasted code, and asks the CLI's own
    status command whether it worked. Nothing here reads or stores a credential,
    and the link and code are never logged.
    """

    def __init__(self, account: Account, process: subprocess.Popen | None, accepts_code: bool, message: str) -> None:
        self.account = account
        self.view = LoginView(uuid.uuid4().hex[:12], account.provider, "starting", message, accepts_code=accepts_code, key=account.key)
        self.process = process
        self._lock = threading.Lock()
        if process is not None and process.stdout is not None:
            threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()

    def _set(self, **changes: Any) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self.view, key, value)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return asdict(self.view)

    @property
    def done(self) -> bool:
        return self.view.state in ("succeeded", "failed", "cancelled")

    def _read(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        for raw in self.process.stdout:
            line = raw.strip()
            found = URL.search(line)
            if found and not self.view.url:
                self._set(
                    url=found.group(0),
                    state="waiting" if self.view.state == "starting" else self.view.state,
                )

    def _succeeded(self, current: AccountStatus) -> None:
        """A login appeared. Refuse it if it is a login another account already holds.

        `claude auth login` opens the default browser, which may be signed in
        to a claude.ai account other than the one meant - silently putting the
        same login in two folders, or the wrong one in this. The email is
        shown so a person can see who they became, and a duplicate is undone.
        """
        twin = same_login_as(self.account, current.account)
        if twin is not None:
            _logout(self.account)
            self._set(
                state="failed", email=current.account,
                message=(
                    f"That is the same login as your account “{twin.name}” ({current.account}). "
                    "Each account in Pegasus must be a different login. Switch accounts on claude.ai "
                    "in your browser, then try again."
                ),
            )
            log.info("ACCOUNT_DUPLICATE_REFUSED", f"{self.account.key} duplicates {twin.key}")
            return
        who = f" as {current.account}" if current.account else ""
        self._set(state="succeeded", email=current.account, message=f"Signed in{who}. {current.detail}")
        log.info("ACCOUNT_SIGNED_IN", f"{self.account.key} signed in from the app")

    def _watch(self) -> None:
        deadline = time.time() + LOGIN_TIMEOUT
        if self.view.state == "starting" and self.process is None:
            self._set(state="waiting")
        while time.time() < deadline and not self.done:
            time.sleep(LOGIN_POLL)
            if self.done:
                return
            current = status(self.account.key, max_age=0)
            if current.signed_in:
                self._stop_process()
                self._succeeded(current)
                return
            if self.process is not None and self.process.poll() is not None:
                # The CLI gave up (or finished) without a login. Ask once more:
                # it may have written the credential just before exiting.
                current = status(self.account.key, max_age=0)
                if current.signed_in:
                    self._succeeded(current)
                else:
                    self._set(state="failed", message="Sign-in did not finish. Try again.")
                return
        if not self.done:
            self._stop_process()
            self._set(state="failed", message="Sign-in timed out after 15 minutes. Try again.")

    def submit_code(self, code: str) -> None:
        if not self.view.accepts_code or self.process is None or self.process.stdin is None:
            raise ValueError("this sign-in does not take a code")
        code = code.strip()
        if not code or len(code) > 2000 or any(c in code for c in "\r\n"):
            raise ValueError("that does not look like a sign-in code")
        try:
            self.process.stdin.write(code + "\n")
            self.process.stdin.flush()
        except OSError as exc:
            raise ValueError("the sign-in has already ended; start it again") from exc
        self._set(message="Checking the code…")

    def cancel(self) -> None:
        if not self.done:
            self._set(state="cancelled", message="Sign-in cancelled.")
        self._stop_process()

    def _stop_process(self) -> None:
        if self.process is not None and self.process.poll() is None:
            proc.terminate_tree(self.process, grace=2.0)


_sessions: dict[str, LoginSession] = {}
_sessions_lock = threading.Lock()


def start_login(ref: str, method: str = "claudeai") -> dict[str, Any]:
    """Start signing in to an account, or return the sign-in already in progress."""
    account = get(ref)
    if account.provider not in PROBES:
        raise KeyError(ref)
    with _sessions_lock:
        existing = _sessions.get(account.cache_key)
        if existing and not existing.done:
            return existing.snapshot()
        forget(account.key)
        current = status(account.key, max_age=0)
        if not current.installed:
            raise ValueError(current.detail)
        if account.provider == "claude_code":
            flag = "--console" if method == "console" else "--claudeai"
            env, _ = account_env(account)
            process = proc.popen(
                [shutil.which("claude") or "claude", "auth", "login", flag],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", env=env,
            )
            session = LoginSession(
                account, process, accepts_code=True,
                message=(
                    "A sign-in page opened in your browser. Finish signing in there - "
                    "check it is the account you mean, since the browser may already be "
                    "signed in to another one."
                ),
            )
        else:
            session = _start_agy_window(account)
        _sessions[account.cache_key] = session
        return session.snapshot()


def _start_agy_window(account: Account) -> LoginSession:
    """agy signs in when started interactively, so open it in its own window."""
    path = shutil.which("agy") or "agy"
    env, _ = account_env(account)
    if proc.IS_WINDOWS:
        # A visible console of its own, outside our process tree's lifetime: the
        # person interacts with agy there, then closes it.
        process = subprocess.Popen(
            [path], creationflags=subprocess.CREATE_NEW_CONSOLE, env=env,
            cwd=os.path.expanduser("~"),
        )
        message = (
            "An Antigravity window opened. Sign in with Google there, then close "
            "that window. Pegasus will notice when you're signed in."
        )
    else:
        process = None
        message = "Open a terminal and run `agy` to sign in. Pegasus will notice when you're signed in."
    # The window is the person's, not a process this session may kill on success.
    session = LoginSession(account, None, accepts_code=False, message=message)
    session.window = process  # type: ignore[attr-defined]
    return session


def _session(ref: str) -> LoginSession | None:
    account = get(ref)
    with _sessions_lock:
        return _sessions.get(account.cache_key)


def login_state(ref: str) -> dict[str, Any] | None:
    session = _session(ref)
    return session.snapshot() if session else None


def submit_code(ref: str, code: str) -> dict[str, Any]:
    session = _session(ref)
    if session is None or session.done:
        raise ValueError("there is no sign-in waiting for a code; start it again")
    session.submit_code(code)
    return session.snapshot()


def cancel_login(ref: str) -> dict[str, Any] | None:
    session = _session(ref)
    if session is None:
        return None
    session.cancel()
    return session.snapshot()


def _logout(account: Account) -> None:
    env, _ = account_env(account)
    proc.run([shutil.which("claude") or "claude", "auth", "logout"], timeout=STATUS_TIMEOUT, env=env)
    forget(account.key)


def sign_out(ref: str) -> AccountStatus:
    """Sign one account out, running `claude auth logout` against its own folder.
    That this leaves `~/.claude` untouched is expected but NOT yet verified
    (docs/PLAN-ACCOUNTS-AND-TIERS.md §9 lists it as unverified)."""
    account = get(ref)
    if account.provider != "claude_code":
        raise ValueError("sign out of agy from inside agy itself")
    if not shutil.which("claude"):
        raise ValueError("Claude Code is not installed")
    _logout(account)
    return status(account.key, max_age=0)
