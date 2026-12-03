"""The Gemini prompt coach (plan phase 4): Gemini reads a draft before Claude does.

If the draft is clear it goes to Claude untouched. If it is vague, Gemini asks
one to four multiple-choice questions; the person answers, sees the refined
prompt, may edit it, and sends it. "Skip" sends the original at any point.

Rules this module keeps:

- **The coach never blocks a message.** Every failure - not installed, not
  signed in, a timeout, an unparsable answer, a crash - reads as "send it as
  written". A coach that could stop someone talking to Claude would be worse
  than no coach.
- **The coach gets no repository access.** It is given the tracked file *names*
  in its prompt and `agy` is started without `--add-dir`, so it can read nothing
  in the repository and its advisory write boundary has nothing to reach. It is
  never started with `--dangerously-skip-permissions`.
- **The tier seal decides which Gemini reads the draft.** `account_for_turn`
  answers for the coach exactly as for a chat turn. There is no Work Gemini, so
  in a Work project the coach is off - never run on a Personal login.
- **It only coaches prompts for Claude.** On a Gemini chat it would be reviewing
  itself.
- **The refined prompt is built deterministically** (`finalize`): the original
  plus a "Clarifications" block from the answers. No second model call, so the
  person sees exactly what was added.
- **Its exchange is not part of the conversation.** The questions and answers
  live in `prompt_review`; the transcript holds only the message that was sent.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from . import accounts as accounts_mod
from . import config, proc
from .db.store import Store
from .enums import MessageRole
from .models import Project, Thread
from .tiers import TierRefused

#: Answering providers the coach works for: Claude, through either route.
CLAUDE_PROVIDERS = frozenset({"claude_code", "anthropic"})

#: Manual reviews ("Improve prompt") wait this long; automatic ones use the setting.
MANUAL_TIMEOUT = 60.0
DEFAULT_AUTO_TIMEOUT = 20.0

MAX_QUESTIONS = 4
MIN_OPTIONS, MAX_OPTIONS = 2, 4

#: What the coach is shown of the conversation: the last few turns, clipped.
RECENT_MESSAGES = 6
MESSAGE_CHARS = 800
#: The file list is names only; past these it becomes a compact map.
FILE_LIST_MAX_FILES = 1500
FILE_LIST_MAX_CHARS = 24_000

OUTCOMES = frozenset({"sent_improved", "sent_original", "skipped", "timed_out"})
TRIGGERS = frozenset({"auto", "manual"})

SYSTEM = """You are a prompt coach. A developer is about to send the message below to Claude, an AI coding assistant that works inside their repository and can read every file in it.

Decide whether Claude could do what the developer wants from this message as written, given the recent conversation.
- "clear": Claude can act well on it, or any missing detail is easy for Claude to find in the code. Most messages are clear. Replies inside an ongoing conversation ("yes", "do it", "the second one") are clear.
- "needs_context": an answer from the developer would materially change what Claude does (which feature, which file or area, what the expected behaviour is, what "done" means, constraints), and Claude could not work it out from the repository.

For "needs_context", ask 1 to 4 questions. Each question has 2 to 4 short, concrete options that are plausible for THIS repository (use the file list). Use "multi": true only when several options can be true at once. Never ask what the conversation already answers. Never ask about style preferences that do not change the result.

Do not use any tools. Do not read files. Reply with one JSON object and nothing else:
{"verdict": "clear" | "needs_context", "score": <0-100, how well the message specifies the task>, "issues": [<short phrases naming what is missing>], "questions": [{"id": "q1", "text": "...", "options": ["...", "..."], "multi": false}]}"""


# ---------------------------------------------------------------------------
# Can the coach run here at all?
# ---------------------------------------------------------------------------


@dataclass
class Availability:
    available: bool
    #: Why not, in a sentence a person can act on. Empty when available.
    reason: str = ""
    #: The setting: "auto" | "manual" | "off".
    mode: str = "auto"
    #: Whether this message would be reviewed automatically (mode auto, chat not off).
    auto: bool = False
    account_key: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "reason": self.reason,
            "mode": self.mode,
            "auto": self.auto,
        }


def provider_of(store: Store, model_key: str | None) -> str | None:
    row = store.conn.execute(
        "SELECT p.name AS provider FROM model m JOIN provider p ON p.id = m.provider_id WHERE m.key = ?",
        (model_key or "",),
    ).fetchone()
    return str(row["provider"]) if row else None


def availability(store: Store, project: Project, thread: Thread) -> Availability:
    """Whether the coach may review a draft in this chat, and as which login."""
    mode = str(store.get_setting("prompt_coach", "auto") or "auto")
    if mode not in ("auto", "manual", "off"):
        mode = "auto"
    if mode == "off":
        return Availability(False, "The prompt coach is turned off in Settings.", mode)
    provider = provider_of(store, thread.model_key)
    if provider not in CLAUDE_PROVIDERS:
        return Availability(False, "The prompt coach reviews messages for Claude; this chat is on another model.", mode)
    try:
        account = accounts_mod.account_for_turn("gemini_cli", project.tier)
    except TierRefused:
        # No Work Gemini (owner's decision, 2026-11-14): off, never a Personal login.
        return Availability(False, "The prompt coach uses Gemini, which is off in Work projects.", mode)
    if account is None:
        return Availability(False, "No Gemini account is set up.", mode)
    if shutil.which("agy") is None:
        return Availability(False, "The prompt coach needs the Gemini CLI (agy), which isn't installed.", mode)
    if accounts_mod.peek(account.key) is False:
        return Availability(False, "Sign in to Gemini to use the prompt coach.", mode)
    return Availability(
        True, "", mode, auto=(mode == "auto" and thread.coach != "off"), account_key=account.key
    )


# ---------------------------------------------------------------------------
# The pre-filter: is an automatic review worth the wait?
# ---------------------------------------------------------------------------

#: Phrases that ask for work without saying which work.
VAGUE = re.compile(
    r"\b(fix (it|this|that|the bug|bugs|everything|the issue|issues)|make (it|this|that) work|"
    r"(it|this|that)( is|'s| does ?n[o']t| doesn't) (broken|work(ing)?)|doesn'?t work|not working|"
    r"improve( it| this| that)?|clean ?up|refactor( it| this| that)?|optimi[sz]e( it| this)?|"
    r"add (a |some )?(feature|tests?|stuff)|update (it|this|that)|do the thing|something|"
    r"make it better|polish( it)?|handle (it|this|that))\b",
    re.IGNORECASE,
)
#: Short replies inside a conversation: answers, not requests.
REPLY = re.compile(
    r"^(y(es|ep|eah)?|no|nope|ok(ay)?|sure|go( ahead)?|do it|continue|proceed|thanks?|thank you|"
    r"sounds good|lgtm|ship it|option \w+|the (first|second|third|last) one|both|neither|"
    r"\d+|[a-d])\b",
    re.IGNORECASE,
)
#: Something Claude can find: a path, a file name, a symbol, code.
_PATHLIKE = re.compile(r"[\w.-]+/[\w./-]+|\b[\w-]+\.(py|tsx?|jsx?|css|html|md|json|ya?ml|toml|sql|go|rs|java|kt|cs|cpp|c|h|rb|php|sh|ps1)\b")
_SYMBOL = re.compile(r"`[^`]+`|\b[a-z]+_[a-z0-9_]+\b|\b[a-z]+[A-Z]\w*\b|\b[A-Z][a-z]+[A-Z]\w*\b|\w+\(\)")


@dataclass
class Prefilter:
    weak: bool
    reasons: list[str] = field(default_factory=list)


def prefilter(draft: str, *, ongoing: bool, files: list[str] | None = None) -> Prefilter:
    """Whether a draft looks weak enough to review automatically.

    Errs towards *not* reviewing: an automatic review costs the person a wait,
    and the Improve prompt button is always there for the rest.
    """
    text = draft.strip()
    words = re.findall(r"\S+", text)
    if not words:
        return Prefilter(False, ["empty"])
    if len(words) >= 25:
        return Prefilter(False, ["long enough to be specific"])
    if ongoing and (len(words) <= 5 or REPLY.match(text)):
        return Prefilter(False, ["a reply in an ongoing conversation"])
    names = {PurePosixPath(f).name.lower() for f in files or ()}
    referenced = bool(
        _PATHLIKE.search(text)
        or _SYMBOL.search(text)
        or any(w.strip(".,:;!?()'\"").lower() in names for w in words)
    )
    if referenced:
        return Prefilter(False, ["names a file or symbol"])
    reasons: list[str] = []
    if VAGUE.search(text):
        reasons.append("vague request")
    if len(words) < 8:
        reasons.append("very short")
    return Prefilter(bool(reasons), reasons)


# ---------------------------------------------------------------------------
# The review
# ---------------------------------------------------------------------------


@dataclass
class ReviewJob:
    """Everything the call needs, built with the database and run without it."""

    argv: list[str]
    stdin: str
    env: dict[str, str]
    timeout: float
    model: str


@dataclass
class Verdict:
    verdict: str  # clear | needs_context | timed_out | error
    score: int | None = None
    issues: list[str] = field(default_factory=list)
    questions: list[dict[str, Any]] = field(default_factory=list)
    latency_ms: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    error: str | None = None


def coach_model() -> str:
    """The quickest Gemini the CLI offers: a Flash family at its lowest effort."""
    from .providers import gemini_cli

    try:
        families = gemini_cli._families()
    except Exception:
        families = list(gemini_cli.FALLBACK_FAMILIES)
    gemini = [f for f in families if f[0].startswith("gemini")] or families
    pick = next((f for f in gemini if "flash" in f[0]), gemini[0] if gemini else None)
    if pick is None:
        return ""
    family, _label, levels = pick
    if not levels:
        return family
    order = [lvl for lvl in gemini_cli.EFFORT_ORDER if lvl in levels] or list(levels)
    return f"{family}-{order[0]}"


def file_list(project: Project) -> list[str]:
    """Tracked files plus new ones not yet committed (ignored files stay out).

    Tracked alone was measured wrong against the real CLI: a prompt naming a
    file the person had just created was answered with "that file does not
    exist" - the coach then questions exactly the specific prompts it should
    pass.
    """
    from . import gitutil

    try:
        files = set(gitutil.tracked_files(project.repo_path))
    except Exception:
        return []
    try:
        files.update(gitutil._git_z(project.repo_path, "ls-files", "-z", "--others", "--exclude-standard"))
    except Exception:
        pass
    return sorted(f for f in files if f)


def build_prompt(store: Store, thread: Thread, draft: str, files: list[str]) -> str:
    """The coach's whole packet: rules, file names, recent turns, the draft."""
    from .prompt import _compact_file_map

    parts = [SYSTEM, ""]
    if files:
        listing = "\n".join(files)
        if len(files) <= FILE_LIST_MAX_FILES and len(listing) <= FILE_LIST_MAX_CHARS:
            parts += ["## Repository files (names only)", "", listing, ""]
        else:
            parts += _compact_file_map(files, FILE_LIST_MAX_CHARS)
            parts.append("")
    else:
        parts += ["## Repository files", "", "(not available)", ""]

    recent = [
        m for m in store.list_messages(thread.id) if m.role in (MessageRole.USER, MessageRole.ASSISTANT)
    ][-RECENT_MESSAGES:]
    if recent:
        parts += ["## Recent conversation", ""]
        for m in recent:
            who = "Developer" if m.role is MessageRole.USER else "Claude"
            text = (m.text or "").strip()
            if len(text) > MESSAGE_CHARS:
                text = text[:MESSAGE_CHARS] + " [...]"
            parts += [f"{who}: {text}", ""]
    else:
        parts += ["## Recent conversation", "", "(this is the first message of the chat)", ""]

    parts += ["## The message to review", "", "<<<", draft.strip(), ">>>"]
    return "\n".join(parts)


def plan(
    store: Store, project: Project, thread: Thread, draft: str, *, account_key: str, timeout: float
) -> ReviewJob:
    model = coach_model()
    account = accounts_mod.get(account_key)
    env, _ = accounts_mod.account_env(account)
    executable = shutil.which("agy") or "agy"
    # No --add-dir (nothing in the repository is readable) and never
    # --dangerously-skip-permissions. The prompt goes on stdin, not argv: the
    # file list alone can exceed what a Windows command line holds.
    argv = [executable, "--output-format", "stream-json", "--input-format", "stream-json"]
    if model:
        argv += ["--model", model]
    argv += ["--print", ""]
    message = {"event": "user", "message": {"role": "user", "content": build_prompt(store, thread, draft, file_list(project))}}
    return ReviewJob(argv=argv, stdin=json.dumps(message) + "\n", env=env, timeout=timeout, model=model)


def run(job: ReviewJob) -> Verdict:
    """Blocking: call from a worker thread. Never raises."""
    started = time.monotonic()
    try:
        # Started in PEGASUS_HOME: agy ignores its cwd for workspace access, but
        # nothing about the coach should even look like it runs in the repository.
        result = proc.run(job.argv, timeout=job.timeout, input=job.stdin, env=job.env, cwd=str(config.home()))
    except Exception as exc:  # pragma: no cover - proc.run reports rather than raises
        return Verdict("error", error=str(exc)[:500], latency_ms=_ms(started))
    latency = _ms(started)
    if result.timed_out:
        return Verdict("timed_out", latency_ms=latency, error=f"no answer within {job.timeout:g}s")
    if result.error:
        return Verdict("error", latency_ms=latency, error=result.error[:500])
    verdict = parse_stream(result.stdout)
    verdict.latency_ms = latency
    if verdict.verdict == "error" and not verdict.error:
        verdict.error = (result.stderr or result.stdout)[-500:] or f"exit {result.returncode}"
    return verdict


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def parse_stream(stdout: str) -> Verdict:
    """agy's stream-json output -> a verdict. Anything unreadable is an `error`,
    which every caller treats as "send it as written"."""
    response = ""
    status = ""
    usage: dict[str, Any] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("event") == "result":
            result = event.get("result") or {}
            response = str(result.get("response") or "")
            status = str(result.get("status") or "")
            usage = result.get("usage") or {}
    if not response:
        return Verdict("error", error="the coach returned no answer")
    verdict = parse_answer(response)
    if status and status != "SUCCESS" and verdict.verdict != "error":
        verdict.error = f"agy status {status}"
    verdict.input_tokens = _int(usage.get("input_tokens"))
    verdict.output_tokens = _int(usage.get("output_tokens"))
    return verdict


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_answer(text: str) -> Verdict:
    """The model's JSON -> a validated verdict. Lenient about fences and prose
    around the object, strict about shape: a question with fewer than two options
    is dropped, and "needs_context" with no usable question is "clear"."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return Verdict("error", error=f"not JSON: {text[:200]}")
    try:
        blob = json.loads(text[start : end + 1])
    except ValueError:
        return Verdict("error", error=f"not JSON: {text[:200]}")
    if not isinstance(blob, dict):
        return Verdict("error", error="not a JSON object")

    score = _int(blob.get("score"))
    if score is not None:
        score = max(0, min(100, score))
    issues = [str(i).strip()[:200] for i in (blob.get("issues") or []) if str(i).strip()][:8]

    questions: list[dict[str, Any]] = []
    for i, raw in enumerate(blob.get("questions") or []):
        if not isinstance(raw, dict):
            continue
        text_q = str(raw.get("text") or "").strip()
        options: list[str] = []
        for o in raw.get("options") or []:
            o = str(o).strip()
            if o and o not in options:
                options.append(o[:200])
        if not text_q or len(options) < MIN_OPTIONS:
            continue
        questions.append(
            {
                "id": f"q{len(questions) + 1}",
                "text": text_q[:400],
                "options": options[:MAX_OPTIONS],
                "multi": bool(raw.get("multi")),
            }
        )
        if len(questions) == MAX_QUESTIONS:
            break

    kind = str(blob.get("verdict") or "").strip().lower()
    if kind not in ("clear", "needs_context"):
        return Verdict("error", score=score, issues=issues, error=f"unknown verdict {kind!r}")
    if kind == "needs_context" and not questions:
        kind = "clear"
    return Verdict(kind, score=score, issues=issues, questions=questions if kind == "needs_context" else [])


# ---------------------------------------------------------------------------
# The refined prompt
# ---------------------------------------------------------------------------


def clean_answers(questions: list[dict[str, Any]], answers: Any) -> dict[str, dict[str, Any]]:
    """Keep only answers to questions that were asked, with options that exist."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(answers, dict):
        return out
    for q in questions:
        raw = answers.get(q["id"])
        if not isinstance(raw, dict):
            continue
        chosen = [str(c) for c in raw.get("choices") or [] if str(c) in q["options"]]
        if not q.get("multi"):
            chosen = chosen[:1]
        other = str(raw.get("other") or "").strip()[:1000]
        if chosen or other:
            out[q["id"]] = {"choices": chosen, "other": other}
    return out


def finalize(draft: str, questions: list[dict[str, Any]], answers: dict[str, dict[str, Any]]) -> str:
    """The original prompt plus what the person answered. Deterministic, so the
    person sees exactly what was added and nothing was reworded behind them."""
    lines: list[str] = []
    for q in questions:
        a = answers.get(q["id"])
        if not a:
            continue
        parts = list(a.get("choices") or [])
        if a.get("other"):
            parts.append(a["other"])
        if parts:
            lines.append(f"- {q['text'].rstrip()} {'; '.join(parts)}")
    if not lines:
        return draft.strip()
    return f"{draft.strip()}\n\nClarifications:\n" + "\n".join(lines)


def view(review: dict[str, Any]) -> dict[str, Any]:
    """What the UI is sent about a review."""
    keys = (
        "id", "trigger", "verdict", "score", "issues", "questions", "answers", "original",
        "final", "outcome", "latency_ms", "coach_model", "message_id", "error",
    )
    return {k: review.get(k) for k in keys}
