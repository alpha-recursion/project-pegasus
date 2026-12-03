"""Can this machine run PEGASUS? Asked on first run and on demand.

The desktop app ships its own Python, but not the things PEGASUS drives: git,
and the coding agents' own CLIs with their own credentials. A fresh machine
missing one of them opens to errors that look like PEGASUS bugs
(docs/DESKTOP-PLAN.md, finding 11). This answers the question up front, one
check per thing, each saying how to fix it.

One check is not about the machine at all: **the scope hook must launch**.
On the Claude Code path, a hook that cannot start produces no answer, and no
answer means "no opinion" - which under `bypassPermissions` means *allow*
(CLAUDE.md, "A hook that cannot run is not a safe failure"). Bundling Python is
exactly the change that could break how the hook launches, so the check runs
the hook the way a chat does - same interpreter, same `-m pegasus scope hook
--format claude-code` - with a request it must refuse, and passes only on a
real refusal in Claude Code's own format. Anything else, including silence, is
a failure.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
from dataclasses import asdict, dataclass

from . import config, proc

#: A tool call the hook must refuse: it names no task and no conversation.
HOOK_PROBE = {
    "hook_event_name": "PreToolUse",
    "tool_name": "Edit",
    "tool_input": {"file_path": "doctor-probe.txt"},
}

CHECK_TIMEOUT = 30.0


@dataclass
class Check:
    key: str
    label: str
    ok: bool
    #: A required check failing means PEGASUS cannot work (or is unsafe) here.
    required: bool
    detail: str
    fix: str = ""


def hook_launch_command() -> list[str]:
    """The same launch shape `ConversationEngine` hands Claude Code."""
    return [sys.executable, "-m", "pegasus", "scope", "hook", "--format", "claude-code"]


def check_hook() -> Check:
    result = proc.run(hook_launch_command(), timeout=CHECK_TIMEOUT, input=json.dumps(HOOK_PROBE))
    label = "Write-boundary hook"
    fix = (
        "Reinstall Pegasus. Until this passes, do not run Claude Code chats: their "
        "writes would not be checked."
    )
    if result.error or result.timed_out:
        why = result.error or f"did not answer within {CHECK_TIMEOUT:.0f}s"
        return Check("hook", label, False, True, f"the hook could not be started: {why}", fix)
    try:
        body = json.loads(result.stdout.strip().splitlines()[-1]) if result.stdout.strip() else None
    except ValueError:
        body = None
    decision = ((body or {}).get("hookSpecificOutput") or {}).get("permissionDecision")
    if decision == "deny":
        return Check("hook", label, True, True, "starts, and refuses a write it has no grant for")
    tail = (result.stderr or result.stdout).strip().splitlines()[-1:] or ["no output"]
    return Check(
        "hook", label, False, True,
        f"started but gave no refusal (exit {result.returncode}): {tail[0][:200]}", fix,
    )


def check_python() -> Check:
    version = ".".join(map(str, sys.version_info[:3]))
    ok = sys.version_info >= (3, 12)
    return Check(
        "python", "Python", ok, True, f"{version} at {sys.executable}",
        "" if ok else "Pegasus needs Python 3.12 or newer.",
    )


def _version(command: list[str]) -> tuple[bool, str]:
    result = proc.run(command, timeout=CHECK_TIMEOUT)
    if not result.ok:
        return False, (result.error or result.stderr.strip() or "did not run")[:200]
    return True, (result.stdout.strip().splitlines() or [""])[0][:200]


def check_git() -> Check:
    if not shutil.which("git"):
        return Check("git", "Git", False, True, "not found on PATH", "Install Git from git-scm.com, then restart Pegasus.")
    ok, detail = _version(["git", "--version"])
    return Check("git", "Git", ok, True, detail, "" if ok else "Git is installed but did not run.")


def check_cli(key: str, label: str, executable: str, fix: str) -> Check:
    """A coding agent's CLI. Optional on its own: either one is enough to work."""
    path = shutil.which(executable)
    if not path:
        return Check(key, label, False, False, "not found on PATH", fix)
    ok, detail = _version([path, "--version"])
    return Check(key, label, ok, False, detail if ok else f"found at {path} but did not run: {detail}", "" if ok else fix)


def check_claude() -> Check:
    """Installed is not enough: a signed-out CLI fails every chat turn.

    That shipped: the check said "ok" for `--version` while every Claude Code
    reply failed with "OAuth session expired". `claude auth status` asks the CLI
    itself, under the same environment a chat gives it (the enclosing session's
    variables removed), so the check and the chat cannot disagree.
    """
    from . import accounts
    # Not the adapter's SIGN_IN_HINT ("run `claude auth login` in a terminal"):
    # since accounts have their own login folders, a terminal sign-in lands in
    # ~/.claude, which Pegasus no longer reads - following it changed nothing.
    SIGN_IN_HINT = "Sign in from Pegasus: Settings > AI accounts > Sign in."

    label = "Claude Code CLI"
    installed = check_cli(
        "claude", label, "claude",
        "Install Claude Code, then run `claude auth login` in a terminal and restart Pegasus.",
    )
    if not installed.ok:
        return installed
    path = shutil.which("claude")
    # The default account's own login folder - what a chat uses - not ~/.claude.
    default = accounts.default_for("claude_code")
    env = accounts.account_env(default)[0] if default else dict(os.environ)
    result = proc.run([path, "auth", "status"], timeout=CHECK_TIMEOUT, env=env)
    try:
        status = json.loads(result.stdout)
    except ValueError:
        status = None
    if not isinstance(status, dict) or "loggedIn" not in status:
        # An older CLI without `auth status`: say what was and was not checked.
        return Check("claude", label, True, False, f"{installed.detail}; sign-in not checked (no `claude auth status`)")
    if not status.get("loggedIn"):
        return Check("claude", label, False, False, f"{installed.detail}, but not signed in", SIGN_IN_HINT)
    method = status.get("authMethod") or "signed in"
    return Check("claude", label, True, False, f"{installed.detail}; signed in ({method})")


def check_accounts() -> list[Check]:
    """Guardrail 6 (docs/PLAN-ACCOUNTS-AND-TIERS.md): every account has a login
    of its own, and nothing in the environment can answer in its place.

    Two accounts sharing a folder - or one using the CLI's default `~/.claude`,
    which the Claude desktop app and every terminal also use - would make two
    "different" accounts the same login, which is how a prompt reaches the wrong
    one. That is a required failure. An override variable in the environment is
    ignored for every account (`accounts.account_env` drops it), so it fails
    loudly but is not fatal: the person should know it is set and not used.
    """
    from . import accounts

    try:
        every = accounts.every_account()
    except RuntimeError as exc:
        return [Check("accounts", "AI account folders", False, True, str(exc), "Fix or remove the registry file named above.")]
    problems: list[str] = []
    seen: dict[Path, str] = {}
    cli_default = (Path.home() / ".claude").resolve()
    for a in every:
        if a.folder is None:
            continue
        folder = a.folder.resolve()
        if folder == cli_default:
            problems.append(f"{a.key} uses ~/.claude, the login shared with the Claude app and terminals")
        if folder.parent != accounts.accounts_root(a.tier).resolve():
            problems.append(f"{a.key}'s folder is outside its tier's accounts folder")
        if folder in seen:
            problems.append(f"{a.key} and {seen[folder]} share one login folder")
        seen[folder] = a.key
    emails: dict[str, str] = {}
    for a in every:
        if a.email:
            other = emails.get(a.email.casefold())
            if other:
                problems.append(f"{a.key} and {other} are signed in as the same login")
            emails[a.email.casefold()] = a.key
    checks = [
        Check(
            "accounts", "AI account folders", not problems, True,
            "; ".join(problems) if problems else f"{len(every)} accounts, each with a login of its own",
            "Sign one of the duplicated accounts out in Settings > AI accounts." if problems else "",
        )
    ]
    overrides = [n for n in accounts.CLAUDE_OVERRIDES if os.environ.get(n)]
    checks.append(Check(
        "account_env", "Login overrides", not overrides, False,
        (f"{', '.join(overrides)} set in this environment and ignored: every Claude account uses its own folder"
         if overrides else "none set"),
        "Remove these variables from your environment if you did not mean to set them." if overrides else "",
    ))
    return checks


def check_tier_projects(personal_db: Path | None = None) -> Check:
    """Guardrail 8: a repository belongs to one tier, and a project's name is
    unique across both - the API routes a request to a tier by the project it
    names, so a name in both could reach either. Registration refuses this; the
    check catches a database edited or restored behind its back."""
    from . import tiers
    from .db.store import Store

    label = "Personal and Work kept apart"
    paths = tiers.db_paths(personal_db or config.db_path())
    seen: dict[str, dict[str, str]] = {"name": {}, "folder": {}}
    clashes: list[str] = []
    for tier, db in paths.items():
        if not db.exists():
            continue
        store = Store.open(db, tier)
        try:
            projects = store.list_projects()
        finally:
            store.close()
        for p in projects:
            for kind, value in (("name", p.name), ("folder", str(Path(p.repo_path)).casefold())):
                other = seen[kind].get(value)
                if other is not None and other != tier:
                    clashes.append(f"{kind} {p.name if kind == 'name' else p.repo_path!r} is in both tiers")
                seen[kind][value] = tier
    if clashes:
        return Check("tiers", label, False, True, "; ".join(clashes),
                     "Hide the copy in the tier it does not belong to, then register it once.")
    return Check("tiers", label, True, True, "no project is registered in both tiers")


def run_checks(include_hook: bool = True) -> list[Check]:
    checks = [check_python()]
    if include_hook:
        checks.append(check_hook())
    checks += [
        check_git(),
        check_claude(),
        *check_accounts(),
        check_tier_projects(),
        check_cli(
            "agy", "Antigravity CLI (Gemini)", "agy",
            "Install the Antigravity CLI and sign in once, then restart Pegasus.",
        ),
    ]
    return checks


def report(checks: list[Check]) -> dict:
    agents = [c for c in checks if c.key in ("claude", "agy")]
    return {
        "checks": [asdict(c) for c in checks],
        "ready": all(c.ok for c in checks if c.required),
        # No agent CLI is not fatal (API providers and the dashboard still work),
        # but it is the most likely reason chat "does nothing", so it is named.
        "has_agent": any(c.ok for c in agents),
    }
