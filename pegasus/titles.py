"""A short title for a chat, written by the chat's own model after its first answer.

Until then a chat is named after an excerpt of its first message (`title_source`
"first"). This replaces that with something a person would write, once.

Rules:

- **Only where it costs nothing new.** It runs through Claude Code, as the same
  *account* the chat answers as (`account_for_turn`, the tier seal), so a Work
  chat's text is only ever sent to a Work login and never to a different one.
  Gemini and API-key chats keep the first-message excerpt: a title is not worth
  a second provider, a key's bill, or a Gemini call the person did not make.
- **A name a person typed is never replaced.** Only "" and "first" titles are
  eligible, and the write re-checks that.
- **Best effort.** Any failure leaves the excerpt in place. A title must never
  fail, delay or be mistaken for part of a turn: it runs after `turn_end`.
- **No tools, no session, no history.** The CLI is started with no tools, no
  slash commands and no stored session, and is given two excerpts - not the
  transcript - on stdin, never on the command line.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import accounts as accounts_mod
from . import proc
from .db.store import Store
from .enums import MessageRole, TurnState
from .models import Project, Thread

#: A title is a label in a sidebar, not a summary.
MAX_TITLE_CHARS = 60
#: Excerpt sizes sent to the model.
EXCERPT_CHARS = 600
TIMEOUT_SECONDS = 45.0

SYSTEM = (
    "You name chat conversations. Reply with a title of at most six words that "
    "says what the conversation is about. No quotes, no trailing punctuation, "
    "no preamble: the title and nothing else."
)


@dataclass
class TitleJob:
    """Everything needed to run the call off the event loop, with no database."""

    argv: list[str]
    prompt: str
    env: dict[str, str]
    cwd: str | None


def plan(store: Store, project: Project, thread: Thread) -> TitleJob | None:
    """A job, or None when this chat should keep the title it has."""
    if thread.title_source not in ("", "first"):
        return None
    messages = store.list_messages(thread.id)
    assistants = [m for m in messages if m.role is MessageRole.ASSISTANT]
    # Once, after the first completed answer; never for a failed or stopped one.
    if len(assistants) != 1 or assistants[0].state is not TurnState.COMPLETED:
        return None
    first_user = next((m for m in messages if m.role is MessageRole.USER), None)
    answer = assistants[0].text.strip()
    asked = first_user.text.strip() if first_user else ""
    if not asked or not answer:
        return None

    row = store.conn.execute(
        "SELECT p.name AS provider FROM model m JOIN provider p ON p.id = m.provider_id WHERE m.key = ?",
        (thread.model_key or "",),
    ).fetchone()
    provider = str(row["provider"]) if row else None
    if provider != "claude_code":
        return None
    try:
        account = accounts_mod.account_for_turn(provider, project.tier, thread.account_key)
    except Exception:  # the seal refused: no title call is better than a wrong-login one
        return None
    if account is None:
        return None
    env, _ = accounts_mod.account_env(account)

    prompt = (
        "Conversation so far.\n\nPerson:\n"
        f"{asked[:EXCERPT_CHARS]}\n\nAssistant:\n{answer[:EXCERPT_CHARS]}\n\nTitle:"
    )
    argv = [
        "claude",
        "--print",
        "--model",
        "claude-haiku-5-5",
        "--output-format",
        "text",
        "--no-session-persistence",
        "--tools",
        "",
        "--disable-slash-commands",
        "--system-prompt",
        SYSTEM,
    ]
    cwd = project.repo_path if project.repo_path and Path(project.repo_path).is_dir() else None
    return TitleJob(argv=argv, prompt=prompt, env=env, cwd=cwd)


def run(job: TitleJob) -> str | None:
    """Blocking: call from a worker thread. None on any failure."""
    result = proc.run(job.argv, timeout=TIMEOUT_SECONDS, input=job.prompt, env=job.env, cwd=job.cwd)
    if result.returncode != 0 or result.timed_out:
        return None
    return clean(result.stdout)


def clean(raw: str) -> str | None:
    """The first non-empty line, unquoted, without a trailing full stop."""
    for line in raw.splitlines():
        text = line.strip().strip("\"'`*# ").rstrip(".。").strip()
        if text:
            if len(text) > MAX_TITLE_CHARS:
                text = text[: MAX_TITLE_CHARS - 1].rstrip() + "…"
            return text
    return None


def apply(store: Store, thread_id: int, title: str) -> bool:
    """Write the title unless a person named the chat while the model was thinking."""
    current = store.thread(thread_id)
    if current.title_source not in ("", "first"):
        return False
    store.update_thread(thread_id, title=title, title_source="model")
    return True


def describe(job: TitleJob) -> dict[str, Any]:
    """For logs: the shape of the call, never its prompt (it carries the chat)."""
    return {"argv_len": len(job.argv), "prompt_chars": len(job.prompt)}
