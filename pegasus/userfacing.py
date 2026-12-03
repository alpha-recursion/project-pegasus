"""What a failure means to a person, and what they can do about it.

The errors PEGASUS meets are written for programmers: "[WinError 267] The
directory name is invalid", "success: Failed to authenticate: OAuth session
expired". Shown as-is, they told somebody trying the app that it was broken,
and nothing about the fix - which in both real cases was one click away.

`explain` turns a raw error into three things: a short title, a sentence in
plain language, and at most one action the UI can offer as a button. The raw
text is kept as `technical`, shown on demand, because it is still evidence and
whoever debugs the next one needs it.

The rules are ordered, specific first. An error matching none of them is still
shown - never hidden - with its own words, because a confident wrong
translation is worse than an honest unknown one.
"""

from __future__ import annotations

import re
from typing import Any

from .adapters.claude_code import is_auth_failure

#: The product a provider key belongs to, as a person knows it.
PROVIDER_NAMES = {
    "claude_code": "Claude Code",
    "gemini_cli": "Gemini (Antigravity CLI)",
    "anthropic": "Anthropic API",
    "google": "Google Gemini API",
    "openai": "OpenAI API",
}

#: Providers whose sign-in can be started from the app (accounts.py).
SIGN_IN_PROVIDERS = frozenset({"claude_code", "gemini_cli"})

_MISSING_FOLDER = re.compile(
    r"winerror 267|directory name is invalid|notadirectoryerror|"
    r"no such file or directory: '?[a-z]:\\|cannot change to .* no such file",
    re.I,
)
_NOT_INSTALLED = re.compile(
    r"winerror 2\b|the system cannot find the file specified|"
    r"not on path|command not found|is not recognized as an internal or external command|"
    r"filenotfounderror",
    re.I,
)
_LIMIT = re.compile(
    r"usage limit|spend.?limit|rate.?limit|quota|too many requests|\b429\b|"
    r"credit balance|resource.?exhausted",
    re.I,
)
_NETWORK = re.compile(
    r"getaddrinfo|name or service not known|nodename nor servname|connection (refused|reset|aborted)|"
    r"econnrefused|enotfound|network is unreachable|failed to establish a new connection|"
    r"temporary failure in name resolution|ssl.*(error|handshake)",
    re.I,
)
_STOPPED = re.compile(r"stopped at your request", re.I)
_GONE = re.compile(r"^no thread (with id \d+|\S+ in project \d+)$", re.I)
#: `tiers.SEAL_PREFIX`; repeated so this module stays free of imports.
_SEALED = re.compile(r"^Tier seal: (.*)", re.S)


def provider_name(provider: str | None) -> str:
    return PROVIDER_NAMES.get(provider or "", "the AI service")


def explain(
    raw: str | None,
    provider: str | None = None,
    repo_path: str | None = None,
    account: str | None = None,
) -> dict[str, Any]:
    """`{title, message, action, technical}` for one raw error.

    `action` is None or `{"kind": ..., ...}` with kind one of `sign_in`
    (+ provider), `locate_folder`, `install` (+ provider, url), `retry`,
    `switch_model`. The UI draws the button; it never re-derives the meaning.
    """
    text = (raw or "").strip()
    name = provider_name(provider)

    if _STOPPED.search(text):
        return _out("Stopped", "You stopped this reply. Send a message to continue.", None, text)

    if _GONE.search(text):
        # The raw text names internal ids ("no thread C-006 in project 6"); a
        # person needs only to know the chat is gone. Ids stay in `technical`.
        return _out(
            "That chat no longer exists",
            "It was deleted, possibly from another window. Start a new chat to carry on.",
            None,
            text,
        )

    sealed = _SEALED.match(text)
    if sealed:
        # Personal and Work never mix (docs/PLAN-ACCOUNTS-AND-TIERS.md). The one
        # thing that changes the answer is an account in this project's tier.
        reason = sealed.group(1).strip()
        return _out(
            "Not available in this project",
            reason[:1].upper() + reason[1:],
            {"kind": "settings"},
            text,
        )

    if is_auth_failure(text):
        if provider in SIGN_IN_PROVIDERS:
            return _out(
                f"Sign in to {name}",
                f"{name} isn't signed in on this computer, so it couldn't answer. "
                "Sign in, then send your message again.",
                {"kind": "sign_in", "provider": provider, **({"account": account} if account else {})},
                text,
            )
        return _out(
            f"{name} refused the credentials",
            f"The key or login for {name} was rejected. Check it in Settings, then try again.",
            {"kind": "settings"},
            text,
        )

    if _MISSING_FOLDER.search(text):
        where = f" ({repo_path})" if repo_path else ""
        return _out(
            "This project's folder is missing",
            f"Pegasus can't find the project's folder{where}. It may have been moved, renamed "
            "or deleted. Point Pegasus at its new location, or hide the project.",
            {"kind": "locate_folder"},
            text,
        )

    if _NOT_INSTALLED.search(text) and provider in PROVIDER_NAMES:
        return _out(
            f"{name} isn't installed",
            f"Pegasus uses the {name} app on this computer to answer, and couldn't find it. "
            "Install it, then restart Pegasus.",
            {"kind": "install", "provider": provider},
            text,
        )

    if _LIMIT.search(text):
        # Points to the account selector rather than offering a switch here:
        # changing account is an ordinary choice made in the chat header, never
        # a one-click way past a limit (owner's decision, 2026-11-15; plan §4.2).
        accounts_hint = (
            " If you use another Claude account, you can choose it in the chat header."
            if provider == "claude_code"
            else ""
        )
        return _out(
            "Usage limit reached",
            f"{name} says you've reached your usage limit for now. Wait for it to reset, "
            f"or switch to another model to keep going.{accounts_hint}",
            {"kind": "switch_model"},
            text,
        )

    if _NETWORK.search(text):
        return _out(
            "Couldn't reach the AI service",
            "Pegasus couldn't connect. Check your internet connection, then try again.",
            {"kind": "retry"},
            text,
        )

    first = text.splitlines()[0][:300] if text else "No details were given."
    return _out(
        "Something went wrong",
        f"{name} couldn't finish this reply: {first}",
        {"kind": "retry"},
        text,
    )


def _out(title: str, message: str, action: dict[str, Any] | None, technical: str) -> dict[str, Any]:
    return {"title": title, "message": message, "action": action, "technical": technical}
