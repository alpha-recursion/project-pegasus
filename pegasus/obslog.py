"""Structured diagnostic logging: why the system behaved the way it did.

There are two record types in this system and they are not interchangeable.
`pegasus/events.py` records **what happened to a task** - a durable product
history, folded into checkpoints, shown to a person as Activity, and read by the
next agent. This module records **why the system behaved as it did** - process
launches, permission decisions, retries, reconciliation, adapter classification -
which is an operator's concern and nobody else's.

Keeping them apart is not tidiness. Merging them breaks both:

  * a checkpoint that folded retry noise would spend the next agent's context on
    the orchestrator's internal affairs;
  * an operator chasing a run that died before it recorded anything would be
    limited to the events a *successful* run happens to produce. A launch failure
    has no run events at all, and that is exactly the case worth diagnosing.

So: `event` is the task's story, `log` is the system's. They correlate through
`run_id` and `task_ref`, and the Logs view exists to walk that correlation.

Three properties this module has to hold, in order of how badly each fails:

**Secrets never reach a log.** An orchestrator handles provider credentials, and
adapters deliberately pass them back through into agent environments. A logger
that renders an environment dict, a settings blob or an exception's arguments
would spill them into a file, a database and a dashboard at once. `redact` is
applied to every field of every record, and it is applied by *value* pattern as
well as by key name - a token does not stop being a token because it was put in a
field called `detail`.

**Logging never fails a run.** Every sink swallows its own errors. An
orchestrator that dies because its log database is locked has turned
observability into an outage.

**Logging is never the bottleneck.** Records are small and bounded, string
building happens once, and the database sink is a single indexed insert. Nothing
here reads a file, formats a traceback by default, or serializes an agent's
output.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Any, Iterator

from . import config

#: Field names whose value is a secret whatever it looks like. Matched as a
#: substring of the lowercased key, so `ANTHROPIC_API_KEY`, `api_key` and
#: `x-api-key` are all caught by `api_key`... and by `key`, deliberately: the
#: cost of over-redacting a field called `sort_key` is a `***` in a log, and the
#: cost of under-redacting is a leaked credential.
SECRET_KEY_PARTS: tuple[str, ...] = (
    "key", "token", "secret", "password", "passwd", "credential", "auth",
    "authorization", "cookie", "session", "signature", "private", "bearer",
    "access", "refresh", "salt", "hash", "env",
)

#: Values that are secrets whatever field they arrive in. A credential pasted
#: into a message, a URL or an exception string is still a credential.
SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Anthropic, OpenAI and the general `sk-`/`pk-` prefixed family.
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{16,}"),
    # AWS access key ids and GitHub's token families.
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    # Google API keys.
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    # Bearer headers and `Authorization:` lines, however they were assembled.
    re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._\-+/=]{12,}"),
    # A JWT.
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    # `FOO_TOKEN=value` / `api_key: value` inside an otherwise free-form string.
    re.compile(
        r"(?i)\b[a-z0-9_\-]*(?:key|token|secret|password|credential)[a-z0-9_\-]*"
        r"\s*[=:]\s*['\"]?([^\s'\",;]{8,})"
    ),
)

REDACTED = "***redacted***"

#: How long any single logged string may be. A log line is a diagnostic, not a
#: transcript; an agent's stdout belongs in `run.result_tail`, bounded there.
MAX_VALUE_CHARS = 2000

#: How many entries a logged collection keeps.
MAX_ITEMS = 20

LOGGER_NAME = "pegasus"

#: Field names that are correlation rather than detail, and therefore belong in
#: the record's own indexed columns wherever they are supplied - bound to the
#: logger or passed at the call site.
CORRELATION_FIELDS: frozenset[str] = frozenset(
    {"project_id", "task_id", "task_ref", "thread_ref", "run_id", "agent"}
)

_configured = False


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def _redact_text(text: str) -> str:
    for pattern in SECRET_VALUE_PATTERNS:
        if pattern.groups:
            # Replace only the captured value, so `ANTHROPIC_API_KEY=***` still
            # says *which* variable was set - that is the diagnostic half.
            text = pattern.sub(
                lambda m: m.group(0).replace(m.group(1), REDACTED), text
            )
        else:
            text = pattern.sub(REDACTED, text)
    return text


def _is_secret_key(key: str) -> bool:
    lowered = str(key).lower()
    return any(part in lowered for part in SECRET_KEY_PARTS)


def redact(value: Any, key: str = "", _depth: int = 0) -> Any:
    """Return `value` with anything secret-looking removed, and bounded.

    Applied to every field of every record rather than at call sites, because a
    rule that each caller has to remember is a rule that will be forgotten once
    and then leak forever.
    """
    if _depth > 4:
        return "..."
    if key and _is_secret_key(key):
        return REDACTED
    if isinstance(value, str):
        return _redact_text(value)[:MAX_VALUE_CHARS]
    if isinstance(value, dict):
        return {
            str(k): redact(v, str(k), _depth + 1)
            for k, v in list(value.items())[:MAX_ITEMS]
        }
    if isinstance(value, (list, tuple, set)):
        return [redact(v, key, _depth + 1) for v in list(value)[:MAX_ITEMS]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _redact_text(str(value))[:MAX_VALUE_CHARS]


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


@dataclass
class Context:
    """The correlation a record carries so a run can be reconstructed end to end.

    These are the fields the Logs view filters on, and they are attached to a
    logger once rather than repeated at every call - a correlation id that has to
    be passed by hand is one that goes missing exactly where it is needed.
    """

    component: str
    project_id: int | None = None
    task_id: int | None = None
    task_ref: str | None = None
    thread_ref: str | None = None
    run_id: int | None = None
    agent: str | None = None

    def merged(self, **overrides: Any) -> Context:
        data = {**self.__dict__, **{k: v for k, v in overrides.items() if v is not None}}
        return Context(**data)


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for the file sink."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "event": getattr(record, "event", record.name),
            "component": getattr(record, "component", ""),
            "message": record.getMessage(),
        }
        for name in (
            "project_id", "task_id", "task_ref", "thread_ref", "run_id", "agent", "duration_ms",
        ):
            value = getattr(record, name, None)
            if value is not None:
                payload[name] = value
        fields = getattr(record, "fields", None)
        if fields:
            payload["fields"] = fields
        if record.exc_info:
            payload["error_type"] = record.exc_info[0].__name__ if record.exc_info[0] else ""
        return json.dumps(payload, default=str)


class ConsoleFormatter(logging.Formatter):
    """A line a person reads while watching a run, with the correlation in it."""

    def format(self, record: logging.LogRecord) -> str:
        stamp = self.formatTime(record, "%H:%M:%S")
        event = getattr(record, "event", "")
        component = getattr(record, "component", "")
        ref = getattr(record, "task_ref", None)
        run = getattr(record, "run_id", None)
        where = " ".join(p for p in (ref or "", f"R-{run}" if run else "") if p)
        return (
            f"{stamp} {record.levelname:<7} {event:<22} "
            f"{component:<10} {where:<12} {record.getMessage()}"
        )


class StoreHandler(logging.Handler):
    """Writes records to the `log` table so the Logs API can query them.

    Holds a `Store` rather than opening one per record: SQLite in WAL mode is
    happy with a long-lived connection per process, and opening one per log line
    would make logging genuinely expensive.

    Every failure is swallowed. A locked database, a closed connection or a
    schema that predates this table must not take a run down with it.
    """

    def __init__(self, store: Any, level: int = logging.INFO) -> None:
        super().__init__(level)
        self.store = store

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.store.append_log(
                level=record.levelname,
                event=str(getattr(record, "event", record.name)),
                component=str(getattr(record, "component", "")),
                message=record.getMessage()[:MAX_VALUE_CHARS],
                project_id=getattr(record, "project_id", None),
                task_id=getattr(record, "task_id", None),
                task_ref=getattr(record, "task_ref", None),
                thread_ref=getattr(record, "thread_ref", None),
                run_id=getattr(record, "run_id", None),
                agent=getattr(record, "agent", None),
                duration_ms=getattr(record, "duration_ms", None),
                fields=getattr(record, "fields", None),
            )
        except Exception:
            # Never re-raise out of a handler; see the module docstring.
            pass


# ---------------------------------------------------------------------------
# The API callers use
# ---------------------------------------------------------------------------


class Logger:
    """A logger bound to one component and one unit of work.

    Deliberately not `logging.Logger`: every call takes a stable `event` name as
    its first argument. An operator filters on `event`, so it has to be a value
    rather than a sentence - `RUN_STARTED`, not "starting run 4 for T-001". The
    sentence goes in `message`, where nobody filters on it.
    """

    def __init__(self, context: Context) -> None:
        self.context = context
        self._logger = logging.getLogger(f"{LOGGER_NAME}.{context.component}")

    def bind(self, **overrides: Any) -> Logger:
        """A logger with more correlation attached. Used as soon as a run exists."""
        return Logger(self.context.merged(**overrides))

    def _emit(
        self,
        level: int,
        event: str,
        message: str = "",
        duration_ms: int | None = None,
        exc_info: bool = False,
        **fields: Any,
    ) -> None:
        try:
            # Correlation passed at the call site is promoted into the record's
            # own columns rather than left in `fields`.
            #
            # This is not a convenience. Those columns are what the Logs view
            # filters and indexes on, so a `task_ref=` handed to `.warning()` -
            # which is the natural way to write it, and how a one-off record
            # from a component with no bound context arrives - would otherwise
            # end up as unindexed JSON, and filtering by that task would not
            # find it. The bug was real: shell denials recorded `task_ref` in
            # `fields` and reported `task_ref: null`.
            promoted = {
                name: fields.pop(name)
                for name in CORRELATION_FIELDS
                if name in fields
            }
            extra = {
                "event": event,
                "component": self.context.component,
                # An explicit argument wins over the bound context: it is the
                # more specific statement about this particular record.
                "project_id": promoted.get("project_id", self.context.project_id),
                "task_id": promoted.get("task_id", self.context.task_id),
                "task_ref": promoted.get("task_ref", self.context.task_ref),
                "thread_ref": promoted.get("thread_ref", self.context.thread_ref),
                "run_id": promoted.get("run_id", self.context.run_id),
                "agent": promoted.get("agent", self.context.agent),
                "duration_ms": duration_ms,
                # Redacted here, once, before any sink sees it.
                "fields": redact(fields) if fields else {},
            }
            self._logger.log(level, redact(message), extra=extra, exc_info=exc_info)
        except Exception:
            pass

    def debug(self, event: str, message: str = "", **fields: Any) -> None:
        self._emit(logging.DEBUG, event, message, **fields)

    def info(self, event: str, message: str = "", **fields: Any) -> None:
        self._emit(logging.INFO, event, message, **fields)

    def warning(self, event: str, message: str = "", **fields: Any) -> None:
        self._emit(logging.WARNING, event, message, **fields)

    def error(self, event: str, message: str = "", exc_info: bool = False, **fields: Any) -> None:
        self._emit(logging.ERROR, event, message, exc_info=exc_info, **fields)

    @contextmanager
    def timed(self, event: str, message: str = "", **fields: Any) -> Iterator[dict[str, Any]]:
        """Log how long something took, and whether it raised.

        Both endings are logged, because "it started" without "it finished" is
        the shape of every hang, and an operator has to be able to see it.
        """
        started = perf_counter()
        extra: dict[str, Any] = {}
        try:
            yield extra
        except Exception as exc:
            self._emit(
                logging.ERROR,
                f"{event}_FAILED",
                message or str(exc),
                duration_ms=int((perf_counter() - started) * 1000),
                error_type=type(exc).__name__,
                **{**fields, **extra},
            )
            raise
        else:
            self._emit(
                logging.INFO,
                event,
                message,
                duration_ms=int((perf_counter() - started) * 1000),
                **{**fields, **extra},
            )


def get_logger(component: str, **context: Any) -> Logger:
    """The entry point. `component` is what the Logs view filters on."""
    return Logger(Context(component=component, **context))


def log_path() -> Path:
    """Where the JSON-lines file lives: beside the database, never in the repo."""
    return config.home() / "logs" / "pegasus.jsonl"


def configure(
    level: str | int = "INFO",
    store: Any = None,
    console: bool = False,
    to_file: bool = True,
) -> None:
    """Set up sinks once per process. Safe to call again; it will not stack them.

    Three sinks, because they answer to three different readers:

        file      a durable JSON-lines record, survives a database that is gone
        store     what the Logs API and dashboard query
        console   what a person watching `pegasus run` sees

    The console sink is off by default: the CLI's own Rich output is the user
    interface, and a second stream interleaved with it would be noise.
    """
    global _configured

    root = logging.getLogger(LOGGER_NAME)
    resolved = logging.getLevelName(level) if isinstance(level, str) else level
    root.setLevel(resolved if isinstance(resolved, int) else logging.INFO)
    # Diagnostics are ours; letting them reach the root logger would print them
    # through whatever handler the embedding application happens to have.
    root.propagate = False

    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    if to_file:
        try:
            path = log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.FileHandler(path, encoding="utf-8")
            file_handler.setFormatter(JsonFormatter())
            root.addHandler(file_handler)
        except OSError:
            # An unwritable home is not a reason to refuse to run.
            pass

    if store is not None:
        root.addHandler(StoreHandler(store))

    if console:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(ConsoleFormatter())
        root.addHandler(stream)

    if not root.handlers:
        root.addHandler(logging.NullHandler())

    _configured = True


def configure_from_env(store: Any = None) -> None:
    """Configure from `PEGASUS_LOG_LEVEL` / `PEGASUS_LOG_CONSOLE`.

    Called by every entry point - the CLI, the API, a spawned `pegasus run` - so a
    subprocess an operator did not start by hand still logs the same way.
    """
    configure(
        level=os.environ.get("PEGASUS_LOG_LEVEL", "INFO"),
        store=store,
        console=os.environ.get("PEGASUS_LOG_CONSOLE", "").lower() in ("1", "true", "yes"),
    )
