"""SQLite state store.

Source of truth for *work*, never for code. Anything Git can answer is referenced
by sha rather than copied, so the two stores cannot drift into disagreeing about
the same fact - only about liveness, which startup reconciliation repairs.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Self

from ..tiers import TierRefused

from ..enums import (
    LIVE_TASK_STATES,
    NO_CHECKS_REASON,
    NOT_SYSTEMIC_EXITS,
    CheckKind,
    CommandSource,
    ContextKind,
    EdgeKind,
    EventKind,
    ExitClass,
    MemoryKind,
    MessageRole,
    ModelSource,
    RiskTier,
    RunState,
    ScopeMode,
    StopIntent,
    TaskState,
    TurnState,
    VerificationKind,
    WorkspaceState,
    EXIT_TO_TASK_STATE,
)
from ..lifecycle import check_transition
from ..models import (
    Agent,
    Baseline,
    Checkpoint,
    ContentBlock,
    Decision,
    Event,
    Memory,
    MemoryEdge,
    Message,
    Model,
    Project,
    Provider,
    ProviderSession,
    Review,
    Run,
    ScopeDenial,
    Task,
    TaskContext,
    TaskEdge,
    TaskFile,
    Thread,
    ThreadContext,
    ThreadFile,
    Verification,
    VerificationCommand,
    Workspace,
    utcnow,
)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA_VERSION = 19

#: How a chat's edits are decided (v19, plan phase 6). See pegasus/permissions.py.
PERMISSION_MODES: tuple[str, ...] = ("ask", "auto", "plan")


def _review_dict(row: sqlite3.Row) -> dict[str, Any]:
    """A `prompt_review` row with its JSON columns decoded."""
    out = dict(row)
    for key, empty in (("issues", []), ("questions", []), ("answers", {})):
        try:
            out[key] = json.loads(out.get(key) or "null") or empty
        except ValueError:
            out[key] = empty
    return out

#: A migration statement that adds one column, which `migrate` may find already
#: applied (see there).
_ADDS_COLUMN = re.compile(r"^\s*ALTER\s+TABLE\s+\w+\s+ADD\s+COLUMN\s", re.IGNORECASE)

#: Severity order, so a level filter can mean "this and worse" rather than
#: "exactly this" - which is what an operator asking for WARNING actually wants.
LOG_LEVELS: dict[str, int] = {
    "DEBUG": 10,
    "INFO": 20,
    "WARNING": 30,
    "ERROR": 40,
    "CRITICAL": 50,
}

#: The largest page any log query can return, however large a limit is asked
#: for. A cap the caller cannot raise is the only kind that bounds a response.
MAX_LOG_PAGE = 500

#: How many diagnostic records the database keeps. Retention is a row count
#: rather than an age: what has to stay bounded is the file.
MAX_LOG_ROWS = 50_000


class StoreError(Exception):
    pass


class NotFound(StoreError):
    pass


class AgentHasRunHistory(StoreError):
    """Raised by delete_agent: at least one run row names this agent, so hard
    deletion would orphan it. Disable is the supported alternative."""


class Store:
    """Thin, explicit data access. No ORM: the schema is the contract, and every
    query here should be readable next to schema.sql."""

    def __init__(self, path: Path | str, tier: str = "personal") -> None:
        self.path = Path(path)
        #: Which tier this database holds (docs/PLAN-ACCOUNTS-AND-TIERS.md). Work
        #: is a separate database file, so the tier is a property of the store,
        #: stamped on every project read from it - never a column a query could
        #: forget to filter on.
        self.tier = tier
        self._conn: sqlite3.Connection | None = None

    # ---- connection -------------------------------------------------------

    @classmethod
    def open(cls, path: Path | str, tier: str = "personal") -> Self:
        store = cls(path, tier)
        store.connect()
        store.migrate()
        return store

    def connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            # Agents write events concurrently while the CLI and dashboard read.
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA busy_timeout = 5000")
            self._conn = conn
        return self._conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self.connect()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Self:
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    #: Applied in order to bring an existing database up to SCHEMA_VERSION. Each
    #: entry moves from the version that is its key to that version plus one, and
    #: must be safe to run exactly once. A fresh database skips all of them: it
    #: gets schema.sql, which already describes the current shape.
    MIGRATIONS: dict[int, tuple[str, ...]] = {
        # v1 -> v2: durable deliberate-stop intent (pause / cancel) on the task.
        1: (
            "ALTER TABLE task ADD COLUMN stop_requested TEXT",
            "ALTER TABLE task ADD COLUMN stop_requested_by TEXT",
            "ALTER TABLE task ADD COLUMN stop_requested_at TEXT",
        ),
        # v2 -> v3: the diagnostic log, and a bounded raw tail on the run so a
        # misclassified ending can be checked against what the agent said.
        2: (
            "ALTER TABLE run ADD COLUMN result_tail TEXT",
            """CREATE TABLE log (
                id          INTEGER PRIMARY KEY,
                ts          TEXT NOT NULL,
                level       TEXT NOT NULL,
                event       TEXT NOT NULL,
                component   TEXT NOT NULL,
                message     TEXT NOT NULL DEFAULT '',
                project_id  INTEGER,
                task_id     INTEGER,
                task_ref    TEXT,
                run_id      INTEGER,
                agent       TEXT,
                duration_ms INTEGER,
                fields      TEXT NOT NULL DEFAULT '{}'
            )""",
            "CREATE INDEX idx_log_recent ON log(id DESC)",
            "CREATE INDEX idx_log_run ON log(run_id, id)",
            "CREATE INDEX idx_log_task ON log(task_id, id)",
        ),
        # v3 -> v4: the context a person attached when they asked for the work.
        # Kept apart from `task_file` because it records a different fact: what
        # the requester pointed at, not what the task is predicted to touch.
        3: (
            """CREATE TABLE task_context (
                id         INTEGER PRIMARY KEY,
                task_id    INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
                kind       TEXT NOT NULL,
                path       TEXT NOT NULL,
                label      TEXT NOT NULL DEFAULT '',
                note       TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (task_id, path)
            )""",
            "CREATE INDEX idx_task_context ON task_context(task_id)",
        ),
        # v4 -> v5: conversation. Threads and messages are the interactive
        # counterpart to task and run, and the model registry finally separates
        # "which CLI binary" (agent) from "which model" (model), which the schema
        # had conflated since v1.
        4: (
            "ALTER TABLE project ADD COLUMN thread_seq INTEGER NOT NULL DEFAULT 0",
            """CREATE TABLE model (
                id             INTEGER PRIMARY KEY,
                key            TEXT NOT NULL UNIQUE,
                provider_id    INTEGER NOT NULL REFERENCES provider(id) ON DELETE CASCADE,
                display_name   TEXT NOT NULL,
                context_window INTEGER,
                max_output     INTEGER,
                input_price    REAL,
                output_price   REAL,
                capabilities   TEXT NOT NULL DEFAULT '{}',
                source         TEXT NOT NULL DEFAULT 'BUILTIN',
                enabled        INTEGER NOT NULL DEFAULT 1,
                sort_order     INTEGER NOT NULL DEFAULT 0,
                created_at     TEXT NOT NULL,
                updated_at     TEXT NOT NULL
            )""",
            "CREATE INDEX idx_model_provider ON model(provider_id, enabled)",
            """CREATE TABLE thread (
                id           INTEGER PRIMARY KEY,
                project_id   INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
                ref          TEXT NOT NULL,
                title        TEXT NOT NULL DEFAULT '',
                model_key    TEXT,
                workspace_id INTEGER REFERENCES workspace(id) ON DELETE SET NULL,
                msg_seq      INTEGER NOT NULL DEFAULT 0,
                archived_at  TEXT,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL,
                UNIQUE (project_id, ref)
            )""",
            "CREATE INDEX idx_thread_live ON thread(project_id, archived_at, updated_at)",
            """CREATE TABLE message (
                id                INTEGER PRIMARY KEY,
                thread_id         INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
                seq               INTEGER NOT NULL,
                role              TEXT NOT NULL,
                content           TEXT NOT NULL DEFAULT '[]',
                model_key         TEXT,
                provider          TEXT,
                state             TEXT NOT NULL DEFAULT 'COMPLETED',
                stop_reason       TEXT,
                error             TEXT,
                input_tokens      INTEGER NOT NULL DEFAULT 0,
                output_tokens     INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cost              REAL NOT NULL DEFAULT 0.0,
                created_at        TEXT NOT NULL,
                UNIQUE (thread_id, seq)
            )""",
            "CREATE INDEX idx_message_thread ON message(thread_id, seq)",
            """CREATE TABLE thread_context (
                id         INTEGER PRIMARY KEY,
                thread_id  INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
                kind       TEXT NOT NULL,
                path       TEXT NOT NULL,
                label      TEXT NOT NULL DEFAULT '',
                note       TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (thread_id, path)
            )""",
            "CREATE INDEX idx_thread_context ON thread_context(thread_id)",
        ),
        # v5 -> v6: what a conversation may write, and the correlation column a
        # conversation denial needs in the diagnostic log.
        5: (
            """CREATE TABLE thread_file (
                id         INTEGER PRIMARY KEY,
                thread_id  INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
                path_glob  TEXT NOT NULL,
                mode       TEXT NOT NULL,
                granted_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (thread_id, path_glob, mode)
            )""",
            "CREATE INDEX idx_thread_file ON thread_file(thread_id)",
            "ALTER TABLE log ADD COLUMN thread_ref TEXT",
        ),
        # v6 -> v7: a runtime provider's own session id, so a turn continuing
        # on the same runtime need not re-send the conversation.
        6: ("ALTER TABLE thread ADD COLUMN provider_session TEXT",),
        # v7 -> v8: proposed memory. A conversation may suggest a durable fact;
        # only a person (or a verified task) makes it real. Existing rows are
        # backfilled as confirmed - they were written by harvest or by hand, both
        # of which already carried the authority this column now records.
        7: (
            "ALTER TABLE memory ADD COLUMN confirmed_at TEXT",
            "ALTER TABLE memory ADD COLUMN confirmed_by TEXT",
            "ALTER TABLE memory ADD COLUMN proposed_by TEXT",
            "UPDATE memory SET confirmed_at = created_at, confirmed_by = 'migrated'",
        ),
        # v8 -> v9: the agent's final answer, kept as the run's deliverable.
        8: ("ALTER TABLE run ADD COLUMN output TEXT",),
        # v9 -> v10: before NO_CHECKS existed, "the project configures no checks"
        # was stored as TEST_FAILURE. Only the task state is corrected; the
        # verification row that says why stays exactly as it was written. Matches
        # only TEST_FAILURE, so running it again changes nothing.
        9: (
            f"""UPDATE task SET state = 'NO_CHECKS'
                WHERE state = 'TEST_FAILURE'
                  AND (SELECT json_extract(v.detail, '$.reason') FROM verification v
                       WHERE v.task_id = task.id ORDER BY v.id DESC LIMIT 1)
                      = '{NO_CHECKS_REASON.replace("'", "''")}'""",
        ),
        # v10 -> v11: one native session per (thread, provider). The old single
        # column is carried to the provider that last answered, marked as having
        # seen through that answer - exactly what it described before.
        10: (
            """CREATE TABLE IF NOT EXISTS thread_provider_session (
                id                      INTEGER PRIMARY KEY,
                thread_id               INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
                provider                TEXT NOT NULL,
                provider_session_id     TEXT,
                last_seen_message_seq   INTEGER NOT NULL DEFAULT 0,
                context_digest          TEXT,
                last_used_at            TEXT,
                created_at              TEXT NOT NULL,
                updated_at              TEXT NOT NULL,
                UNIQUE (thread_id, provider)
            )""",
            """INSERT OR IGNORE INTO thread_provider_session
                   (thread_id, provider, provider_session_id, last_seen_message_seq,
                    last_used_at, created_at, updated_at)
               SELECT t.id, m.provider, t.provider_session, m.seq,
                      t.updated_at, t.updated_at, t.updated_at
                 FROM thread t
                 JOIN message m ON m.id = (
                      SELECT id FROM message
                       WHERE thread_id = t.id AND role = 'ASSISTANT'
                         AND provider IS NOT NULL
                       ORDER BY seq DESC LIMIT 1)
                WHERE t.provider_session IS NOT NULL AND t.provider_session != ''""",
        ),
        # v11 -> v12: which conversation a task came out of. Nullable with no
        # backfill: no earlier task recorded its origin, and guessing one from a
        # log line would be provenance that is not true.
        11: (
            "ALTER TABLE task ADD COLUMN origin_thread_id INTEGER "
            "REFERENCES thread(id) ON DELETE SET NULL",
        ),
        # v12 -> v13: a project a person put out of sight - usually because its
        # folder was moved or deleted. Hidden, never deleted: its tasks and chats
        # are history, and the folder may come back.
        12: ("ALTER TABLE project ADD COLUMN hidden_at TEXT",),
        # v13 -> v14: which AI account answered. No backfill: every earlier
        # turn ran on the CLI's shared login, which no account key names.
        13: ("ALTER TABLE message ADD COLUMN account_key TEXT",),
        # v14 -> v15: a chat chooses its account, and a native session belongs
        # to the login it was made in (phase 3.5c). SQLite cannot change a
        # UNIQUE constraint in place, so the session table is rebuilt.
        # Existing Claude sessions were made under the shared ~/.claude login,
        # which no account uses since 3.5a: resuming one in an account's folder
        # finds nothing. They are marked so no account matches them, and the
        # next turn starts a fresh session with the whole conversation as its
        # catch-up. agy's login did not move, so its sessions stay resumable.
        14: (
            "ALTER TABLE thread ADD COLUMN account_key TEXT",
            """CREATE TABLE thread_provider_session_v15 (
                id                      INTEGER PRIMARY KEY,
                thread_id               INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
                provider                TEXT NOT NULL,
                account_key             TEXT NOT NULL DEFAULT '',
                provider_session_id     TEXT,
                last_seen_message_seq   INTEGER NOT NULL DEFAULT 0,
                context_digest          TEXT,
                last_used_at            TEXT,
                created_at              TEXT NOT NULL,
                updated_at              TEXT NOT NULL,
                UNIQUE (thread_id, provider, account_key)
            )""",
            """INSERT INTO thread_provider_session_v15
                   (id, thread_id, provider, account_key, provider_session_id,
                    last_seen_message_seq, context_digest, last_used_at, created_at, updated_at)
               SELECT id, thread_id, provider,
                      CASE provider WHEN 'claude_code' THEN 'legacy-shared-login'
                                    WHEN 'gemini_cli' THEN 'gemini-default'
                                    ELSE '' END,
                      provider_session_id, last_seen_message_seq, context_digest,
                      last_used_at, created_at, updated_at
                 FROM thread_provider_session""",
            "DROP TABLE thread_provider_session",
            "ALTER TABLE thread_provider_session_v15 RENAME TO thread_provider_session",
        ),
        # v15 -> v16: a chat can be pinned, and says who named it. `title_source`
        # is '' (untitled), 'first' (excerpt of the first message), 'model' or
        # 'user'. A name a person typed is never overwritten by an automatic one.
        15: (
            "ALTER TABLE thread ADD COLUMN pinned_at TEXT",
            "ALTER TABLE thread ADD COLUMN title_source TEXT NOT NULL DEFAULT ''",
            "UPDATE thread SET title_source = 'first' WHERE title <> ''",
        ),
        # v16 -> v17: the Gemini prompt coach (plan phase 4). One row per review,
        # and a per-chat switch for the automatic coach.
        16: (
            "ALTER TABLE thread ADD COLUMN coach TEXT NOT NULL DEFAULT ''",
            """CREATE TABLE IF NOT EXISTS prompt_review (
                id                  INTEGER PRIMARY KEY,
                thread_id           INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
                message_id          INTEGER REFERENCES message(id) ON DELETE SET NULL,
                account_key         TEXT,
                tier                TEXT NOT NULL,
                trigger             TEXT NOT NULL,
                original            TEXT NOT NULL,
                final               TEXT,
                verdict             TEXT NOT NULL DEFAULT 'pending',
                score               INTEGER,
                issues              TEXT NOT NULL DEFAULT '[]',
                questions           TEXT NOT NULL DEFAULT '[]',
                answers             TEXT NOT NULL DEFAULT '{}',
                coach_model         TEXT,
                latency_ms          INTEGER,
                input_tokens        INTEGER,
                output_tokens       INTEGER,
                cost_usd            REAL,
                outcome             TEXT,
                error               TEXT,
                created_at          TEXT NOT NULL,
                updated_at          TEXT NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_prompt_review_thread ON prompt_review(thread_id, id)",
        ),
        # v17 -> v18: automatic fallback on a usage limit (plan phase 7). Off
        # per chat by default; `fallback_model` overrides the setting's choice.
        17: (
            "ALTER TABLE thread ADD COLUMN fallback TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE thread ADD COLUMN fallback_model TEXT",
        ),
        # v18 -> v19: permission modes and held tool calls (plan phase 6).
        # Existing chats keep 'auto', which is exactly how they behaved.
        18: (
            "ALTER TABLE thread ADD COLUMN permission_mode TEXT NOT NULL DEFAULT 'auto'",
            """CREATE TABLE IF NOT EXISTS permission_request (
                id                  INTEGER PRIMARY KEY,
                thread_id           INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
                tool                TEXT NOT NULL DEFAULT '',
                kind                TEXT NOT NULL,
                target              TEXT NOT NULL,
                reason              TEXT NOT NULL DEFAULT '',
                suggested_glob      TEXT,
                status              TEXT NOT NULL DEFAULT 'pending',
                decision            TEXT,
                decided_by          TEXT,
                created_at          TEXT NOT NULL,
                decided_at          TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_permission_request_thread "
            "ON permission_request(thread_id, status, id)",
        ),
    }

    def migrate(self) -> int:
        """Bring the database to SCHEMA_VERSION, creating it if it is empty.

        A database that predates a column is not a broken database, so this
        upgrades rather than refusing. Downgrades are still refused: a build that
        does not know a newer schema cannot reason about what it would be writing.
        """
        current = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if current == 0:
            self.conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return SCHEMA_VERSION
        if current > SCHEMA_VERSION:
            raise StoreError(
                f"database schema v{current} is newer than this build (v{SCHEMA_VERSION})"
            )
        while current < SCHEMA_VERSION:
            steps = self.MIGRATIONS.get(current)
            if steps is None:
                raise StoreError(
                    f"no migration from schema v{current} to v{current + 1}"
                )
            for statement in steps:
                try:
                    self.conn.execute(statement)
                except sqlite3.OperationalError as exc:
                    # SQLite has no ADD COLUMN IF NOT EXISTS. A column that is
                    # already there is exactly what the statement asked for, and
                    # a database whose version marker lags its shape (restored
                    # from a copy, or rewound by hand) must still open.
                    if not (_ADDS_COLUMN.match(statement) and "duplicate column" in str(exc)):
                        raise
            current += 1
            self.conn.execute(f"PRAGMA user_version = {current}")
        return current

    # ---- projects ---------------------------------------------------------

    def _project(self, row: sqlite3.Row) -> Project:
        project = Project.from_row(row)
        project.tier = self.tier
        return project

    def create_project(
        self,
        name: str,
        repo_path: str | Path,
        default_branch: str,
        stack: dict[str, Any] | None = None,
        provision_profile: dict[str, Any] | None = None,
    ) -> Project:
        now = utcnow()
        cur = self.conn.execute(
            """INSERT INTO project
               (name, repo_path, default_branch, stack, provision_profile, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                str(Path(repo_path).resolve()),
                default_branch,
                json.dumps(stack or {}),
                json.dumps(provision_profile or {}),
                now,
                now,
            ),
        )
        return self.get_project_by_id(int(cur.lastrowid))

    def get_project_by_id(self, project_id: int) -> Project:
        row = self.conn.execute("SELECT * FROM project WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise NotFound(f"no project with id {project_id}")
        return self._project(row)

    def get_project(self, name_or_path: str | None = None) -> Project:
        """Resolve a project by name, by repo path, or - when there is exactly one
        registered - implicitly."""
        if name_or_path is None:
            rows = self.conn.execute("SELECT * FROM project ORDER BY id").fetchall()
            if not rows:
                raise NotFound("no project registered; run `pegasus init <repo>` first")
            if len(rows) > 1:
                names = ", ".join(r["name"] for r in rows)
                raise StoreError(f"several projects registered ({names}); pass --project")
            return self._project(rows[0])
        row = self.conn.execute(
            "SELECT * FROM project WHERE name = ? OR repo_path = ?",
            (name_or_path, str(Path(name_or_path).resolve())),
        ).fetchone()
        if row is None:
            raise NotFound(f"no project named or rooted at {name_or_path!r}")
        return self._project(row)

    def list_projects(self) -> list[Project]:
        """Every project, hidden ones included: hiding is how a person tidies a
        list, not something reconciliation or the CLI should stop seeing."""
        rows = self.conn.execute("SELECT * FROM project ORDER BY name").fetchall()
        return [self._project(r) for r in rows]

    def set_project_hidden(self, project_id: int, hidden: bool) -> Project:
        now = utcnow()
        self.conn.execute(
            "UPDATE project SET hidden_at = ?, updated_at = ? WHERE id = ?",
            (now if hidden else None, now, project_id),
        )
        return self.get_project_by_id(project_id)

    def relocate_project(self, project_id: int, repo_path: str | Path) -> Project:
        """Point a project at the folder its repository now lives in.

        Only the path changes. Whether the new folder is the *same* repository is
        the caller's question (see `api.relocate_project`); the store records.
        """
        resolved = str(Path(repo_path).resolve())
        self.conn.execute(
            "UPDATE project SET repo_path = ?, updated_at = ? WHERE id = ?",
            (resolved, utcnow(), project_id),
        )
        return self.get_project_by_id(project_id)

    # ---- verification contract -------------------------------------------

    def set_verification_command(
        self,
        project_id: int,
        kind: CheckKind,
        command: str,
        source: CommandSource,
        working_dir: str | None = None,
        timeout_seconds: int = 1800,
    ) -> VerificationCommand:
        """A configured command replaces a detected one of the same kind: the
        developer always outranks detection."""
        if source is CommandSource.CONFIGURED:
            self.conn.execute(
                "DELETE FROM verification_command WHERE project_id = ? AND kind = ? AND source = ?",
                (project_id, kind.value, CommandSource.DETECTED.value),
            )
        cur = self.conn.execute(
            """INSERT OR REPLACE INTO verification_command
               (project_id, kind, command, working_dir, timeout_seconds, source, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (project_id, kind.value, command, working_dir, timeout_seconds, source.value, utcnow()),
        )
        row = self.conn.execute(
            "SELECT * FROM verification_command WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
        return VerificationCommand.from_row(row)

    def list_verification_commands(self, project_id: int) -> list[VerificationCommand]:
        rows = self.conn.execute(
            "SELECT * FROM verification_command WHERE project_id = ? AND enabled = 1 ORDER BY kind",
            (project_id,),
        ).fetchall()
        return [VerificationCommand.from_row(r) for r in rows]

    # ---- providers and agents --------------------------------------------

    def upsert_provider(
        self,
        name: str,
        account_label: str = "default",
        max_concurrent: int = 1,
        daily_token_budget: int | None = None,
        daily_cost_budget: float | None = None,
        reports_usage: bool = False,
    ) -> Provider:
        existing = self.conn.execute(
            "SELECT * FROM provider WHERE name = ? AND account_label = ?", (name, account_label)
        ).fetchone()
        if existing is not None:
            self.conn.execute(
                """UPDATE provider SET max_concurrent = ?, daily_token_budget = ?,
                   daily_cost_budget = ?, reports_usage = ? WHERE id = ?""",
                (
                    max_concurrent,
                    daily_token_budget,
                    daily_cost_budget,
                    int(reports_usage),
                    existing["id"],
                ),
            )
            row = self.conn.execute(
                "SELECT * FROM provider WHERE id = ?", (existing["id"],)
            ).fetchone()
            return Provider.from_row(row)
        cur = self.conn.execute(
            """INSERT INTO provider
               (name, account_label, max_concurrent, daily_token_budget, daily_cost_budget,
                reports_usage, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                name,
                account_label,
                max_concurrent,
                daily_token_budget,
                daily_cost_budget,
                int(reports_usage),
                utcnow(),
            ),
        )
        row = self.conn.execute("SELECT * FROM provider WHERE id = ?", (int(cur.lastrowid),)).fetchone()
        return Provider.from_row(row)

    def register_agent(
        self,
        name: str,
        adapter: str,
        provider_id: int,
        version: str | None = None,
        capabilities: dict[str, Any] | None = None,
    ) -> Agent:
        now = utcnow()
        self.conn.execute(
            """INSERT INTO agent (name, adapter, provider_id, version, capabilities, created_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET
                   adapter = excluded.adapter,
                   provider_id = excluded.provider_id,
                   version = excluded.version,
                   capabilities = excluded.capabilities""",
            (name, adapter, provider_id, version, json.dumps(capabilities or {}), now),
        )
        return self.get_agent(name)

    def set_agent_enabled(self, name: str, enabled: bool) -> Agent:
        """Take an agent out of rotation without forgetting what it is.

        Disabling rather than deleting keeps the capability probe, the version and
        the runs that referenced it - a deleted agent would orphan every run row
        that names it, and would lose the record of what that CLI could actually
        do on this machine.
        """
        cur = self.conn.execute(
            "UPDATE agent SET enabled = ? WHERE name = ?", (int(enabled), name)
        )
        if cur.rowcount == 0:
            raise NotFound(f"no agent named {name!r}")
        self.conn.commit()
        return self.get_agent(name)

    def get_agent(self, name: str) -> Agent:
        row = self.conn.execute("SELECT * FROM agent WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise NotFound(f"no agent named {name!r}")
        return Agent.from_row(row)

    def delete_agent(self, name: str) -> None:
        """Remove a registration that never ran anything.

        Same rule as discard_proposal (the only other hard delete in this layer):
        a row nobody has ever believed - here, an agent that never held a run -
        has no provenance to preserve. One with run history stays; Disable
        (set_agent_enabled) is the supported way to take it out of rotation.

        Deletability is governed purely by run history, not by `enabled` - a
        disabled agent with runs is exactly as undeletable as an enabled one,
        and an enabled agent with zero runs is exactly as deletable as a
        disabled one.
        """
        with self._tx():
            agent = self.get_agent(name)  # raises NotFound
            cur = self.conn.execute(
                "DELETE FROM agent WHERE id = ? AND NOT EXISTS "
                "(SELECT 1 FROM run WHERE run.agent_id = agent.id)",
                (agent.id,),
            )
            if cur.rowcount == 0:
                raise AgentHasRunHistory(
                    f"agent {name!r} has run history and cannot be deleted; disable it instead"
                )

    def run_counts_by_agent(self) -> dict[int, int]:
        """How many runs each agent has ever held, keyed by agent id.

        Lifetime and deliberately *not* project-scoped: an agent with runs in
        another project is just as undeletable, so a per-project count would
        answer a different question than the one delete_agent asks.

        This is not `live_runs`. An agent that finished everything it was ever
        given is idle and holds nothing, which is a different fact from having
        never run at all - and only the second one can be deleted.
        """
        rows = self.conn.execute(
            "SELECT agent_id, COUNT(*) AS n FROM run GROUP BY agent_id"
        ).fetchall()
        return {int(r["agent_id"]): int(r["n"]) for r in rows}

    def list_agents(self) -> list[Agent]:
        rows = self.conn.execute("SELECT * FROM agent ORDER BY name").fetchall()
        return [Agent.from_row(r) for r in rows]

    def list_providers(self) -> list[Provider]:
        rows = self.conn.execute("SELECT * FROM provider ORDER BY name, account_label").fetchall()
        return [Provider.from_row(r) for r in rows]

    def get_provider(self, provider_id: int) -> Provider:
        row = self.conn.execute(
            "SELECT * FROM provider WHERE id = ?", (provider_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no provider with id {provider_id}")
        return Provider.from_row(row)

    def provider_usage_today(self, provider_id: int) -> dict[str, float]:
        """Tokens and cost spent on one provider account since local midnight.

        The day boundary is computed here rather than in SQL: timestamps are stored
        as local ISO strings with an offset, and SQLite's `date()` would normalize
        them to UTC and silently move the boundary.
        """
        start = (
            datetime.now()
            .astimezone()
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .isoformat(timespec="seconds")
        )
        row = self.conn.execute(
            """SELECT COALESCE(SUM(r.input_tokens + r.output_tokens), 0) AS tokens,
                      COALESCE(SUM(r.cost), 0.0) AS cost
               FROM run r JOIN agent a ON a.id = r.agent_id
               WHERE a.provider_id = ? AND r.started_at >= ?""",
            (provider_id, start),
        ).fetchone()
        return {"tokens": int(row["tokens"]), "cost": float(row["cost"])}

    def max_run_id(self, project_id: int) -> int:
        """The highest run id recorded for this project, or 0 if there are none.

        Used as a watermark rather than a timestamp: run ids are monotonic and
        unambiguous, where `ended_at` has second granularity and would silently
        skip a failure that landed in the same second as an operator's reset.
        """
        row = self.conn.execute(
            """SELECT MAX(r.id) AS m FROM run r JOIN task t ON t.id = r.task_id
               WHERE t.project_id = ?""",
            (project_id,),
        ).fetchone()
        return int(row["m"] or 0)

    def consecutive_failures(self, project_id: int, after_run_id: int | None = None) -> int:
        """How many finished runs in a row ended in something other than success.

        Counted across the project, not per task: a broken credential or a wedged
        machine fails every task once, which no per-task cap can see.

        `after_run_id` is an operator's breaker reset watermark: runs at or below
        it are not counted. Nothing is deleted and no run is relabelled - the
        failures stay in the history exactly as they happened, and only the streak
        the breaker watches starts again from the moment a person looked.
        """
        rows = self.conn.execute(
            """SELECT r.exit_class FROM run r JOIN task t ON t.id = r.task_id
               WHERE t.project_id = ? AND r.ended_at IS NOT NULL
                 AND (? IS NULL OR r.id > ?)
               ORDER BY r.ended_at DESC, r.id DESC""",
            (project_id, after_run_id, after_run_id),
        ).fetchall()
        # A stop somebody chose, and an account that ran dry, are both endings
        # that say nothing about a systemic fault. They neither count toward the
        # breaker nor clear a streak it is watching: skipping is not the same as
        # succeeding, so a real fault three runs back is still counted behind
        # them. Without this, pausing three tasks - or one provider hitting its
        # wall - would halt all scheduling, the breaker reporting a systemic
        # fault that is really somebody using the product, or one account
        # needing an hour.
        not_systemic = {e.value for e in NOT_SYSTEMIC_EXITS}
        streak = 0
        for row in rows:
            if row["exit_class"] == ExitClass.SUCCESS.value:
                break
            if row["exit_class"] in not_systemic:
                continue
            streak += 1
        return streak

    # ---- tasks ------------------------------------------------------------

    def create_task(
        self,
        project_id: int,
        title: str,
        objective: str = "",
        state: TaskState = TaskState.DISCOVERED,
        risk_tier: RiskTier = RiskTier.LOW,
        max_wall_seconds: int | None = None,
        max_retries: int = 2,
        max_tokens: int | None = None,
        max_cost: float | None = None,
        scope: Iterable[tuple[str, ScopeMode]] = (),
        origin_thread_id: int | None = None,
    ) -> Task:
        # The orchestration layer is Personal-only (owner's decision, 2026-11-14).
        # Refused here, the one place every task is born - the API, `spawn_task`,
        # adoption and the planner all come through it - so no caller can forget.
        if self.tier != "personal":
            raise TierRefused(
                "tasks and agents are Personal-only; a Work project can only chat."
            )
        now = utcnow()
        with self._tx():
            seq = self.conn.execute(
                "UPDATE project SET task_seq = task_seq + 1, updated_at = ? WHERE id = ? "
                "RETURNING task_seq",
                (now, project_id),
            ).fetchone()
            if seq is None:
                raise NotFound(f"no project with id {project_id}")
            ref = f"T-{seq[0]:03d}"
            cur = self.conn.execute(
                """INSERT INTO task
                   (project_id, ref, title, objective, state, risk_tier, max_wall_seconds,
                    max_retries, max_tokens, max_cost, origin_thread_id, created_at,
                    updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    project_id,
                    ref,
                    title,
                    objective,
                    state.value,
                    risk_tier.value,
                    max_wall_seconds,
                    max_retries,
                    max_tokens,
                    max_cost,
                    origin_thread_id,
                    now,
                    now,
                ),
            )
            task_id = int(cur.lastrowid)
            for path_glob, mode in scope:
                self.conn.execute(
                    """INSERT OR IGNORE INTO task_file (task_id, path_glob, mode, created_at)
                       VALUES (?, ?, ?, ?)""",
                    (task_id, path_glob, mode.value, now),
                )
        return self.get_task_by_id(task_id)

    def get_task_by_id(self, task_id: int) -> Task:
        row = self.conn.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFound(f"no task with id {task_id}")
        return Task.from_row(row)

    def get_task(self, project_id: int, ref: str) -> Task:
        row = self.conn.execute(
            "SELECT * FROM task WHERE project_id = ? AND ref = ?", (project_id, ref.upper())
        ).fetchone()
        if row is None:
            raise NotFound(f"no task {ref!r} in project {project_id}")
        return Task.from_row(row)

    def tasks_for_thread(self, thread_id: int) -> list[Task]:
        """Every task that came out of one conversation, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM task WHERE origin_thread_id = ? ORDER BY id", (thread_id,)
        ).fetchall()
        return [Task.from_row(r) for r in rows]

    def list_tasks(
        self, project_id: int, states: Iterable[TaskState] | None = None
    ) -> list[Task]:
        if states:
            values = [s.value for s in states]
            placeholders = ",".join("?" * len(values))
            rows = self.conn.execute(
                f"SELECT * FROM task WHERE project_id = ? AND state IN ({placeholders}) "
                "ORDER BY id",
                (project_id, *values),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM task WHERE project_id = ? ORDER BY id", (project_id,)
            ).fetchall()
        return [Task.from_row(r) for r in rows]

    def set_task_state(self, task_id: int, target: TaskState, force: bool = False) -> Task:
        """Move a task through its lifecycle. Illegal transitions raise rather than
        writing a state the scheduler cannot interpret."""
        task = self.get_task_by_id(task_id)
        if task.state == target:
            return task
        if not force:
            check_transition(task.state, target)
        self.conn.execute(
            "UPDATE task SET state = ?, updated_at = ? WHERE id = ?",
            (target.value, utcnow(), task_id),
        )
        return self.get_task_by_id(task_id)

    def update_task_git(
        self, task_id: int, branch: str | None = None, base_commit: str | None = None
    ) -> Task:
        self.conn.execute(
            """UPDATE task SET branch = COALESCE(?, branch),
               base_commit = COALESCE(?, base_commit), updated_at = ? WHERE id = ?""",
            (branch, base_commit, utcnow(), task_id),
        )
        return self.get_task_by_id(task_id)

    # ---- graph and scope --------------------------------------------------

    def add_edge(
        self, from_task_id: int, to_task_id: int, kind: EdgeKind, reason: str | None = None
    ) -> TaskEdge:
        self.conn.execute(
            """INSERT OR IGNORE INTO task_edge (from_task_id, to_task_id, kind, reason, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (from_task_id, to_task_id, kind.value, reason, utcnow()),
        )
        row = self.conn.execute(
            "SELECT * FROM task_edge WHERE from_task_id = ? AND to_task_id = ? AND kind = ?",
            (from_task_id, to_task_id, kind.value),
        ).fetchone()
        return TaskEdge.from_row(row)

    def edges_from(self, task_id: int, kind: EdgeKind | None = None) -> list[TaskEdge]:
        if kind is None:
            rows = self.conn.execute(
                "SELECT * FROM task_edge WHERE from_task_id = ?", (task_id,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM task_edge WHERE from_task_id = ? AND kind = ?",
                (task_id, kind.value),
            ).fetchall()
        return [TaskEdge.from_row(r) for r in rows]

    def edges_to(self, task_id: int, kind: EdgeKind | None = None) -> list[TaskEdge]:
        """Edges pointing *at* this task. Reverse of `edges_from`, and needed
        because a conflict is symmetric while the row that records it is not."""
        if kind is None:
            rows = self.conn.execute(
                "SELECT * FROM task_edge WHERE to_task_id = ?", (task_id,)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM task_edge WHERE to_task_id = ? AND kind = ?",
                (task_id, kind.value),
            ).fetchall()
        return [TaskEdge.from_row(r) for r in rows]

    def list_edges(self, project_id: int, kind: EdgeKind | None = None) -> list[TaskEdge]:
        """Every edge in one project's graph. Joined through `task` because an
        edge row carries no project of its own - both its ends do."""
        sql = """SELECT e.* FROM task_edge e
                 JOIN task t ON t.id = e.from_task_id
                 WHERE t.project_id = ?"""
        params: list[Any] = [project_id]
        if kind is not None:
            sql += " AND e.kind = ?"
            params.append(kind.value)
        sql += " ORDER BY e.id"
        return [TaskEdge.from_row(r) for r in self.conn.execute(sql, params).fetchall()]

    def delete_edge(self, from_task_id: int, to_task_id: int, kind: EdgeKind) -> bool:
        """Remove one edge. Returns whether there was one to remove.

        The graph is mutable in both directions (README section 9.1): a conflict
        that a human resolves, or a scope change that dissolves an overlap, has to
        be able to take its edge away again.
        """
        cur = self.conn.execute(
            "DELETE FROM task_edge WHERE from_task_id = ? AND to_task_id = ? AND kind = ?",
            (from_task_id, to_task_id, kind.value),
        )
        return cur.rowcount > 0

    def unmet_dependencies(self, task_id: int) -> list[Task]:
        """Dependencies that are not COMPLETED. A task with any of these is not READY."""
        rows = self.conn.execute(
            """SELECT t.* FROM task_edge e
               JOIN task t ON t.id = e.to_task_id
               WHERE e.from_task_id = ? AND e.kind = ? AND t.state != ?""",
            (task_id, EdgeKind.DEPENDS_ON.value, TaskState.COMPLETED.value),
        ).fetchall()
        return [Task.from_row(r) for r in rows]

    # ---- attached context -------------------------------------------------
    #
    # Plain rows. Everything that decides *what may be attached* - whether a path
    # exists, whether it is inside the repository, whether it is a document -
    # lives in `pegasus/context.py`, because that judgement needs the project and
    # the filesystem, and the store has neither.

    def add_context(
        self,
        task_id: int,
        kind: ContextKind,
        path: str,
        label: str = "",
        note: str = "",
    ) -> TaskContext:
        """Attach one item. Re-attaching the same path updates its label rather
        than adding a second row - a person adding the same file twice means one
        attachment, not two."""
        self.conn.execute(
            """INSERT INTO task_context (task_id, kind, path, label, note, created_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT (task_id, path)
               DO UPDATE SET kind = excluded.kind, label = excluded.label,
                             note = excluded.note""",
            (task_id, kind.value, path, label, note, utcnow()),
        )
        row = self.conn.execute(
            "SELECT * FROM task_context WHERE task_id = ? AND path = ?", (task_id, path)
        ).fetchone()
        self.conn.commit()
        return TaskContext.from_row(row)

    def list_context(self, task_id: int) -> list[TaskContext]:
        rows = self.conn.execute(
            "SELECT * FROM task_context WHERE task_id = ? ORDER BY kind, path", (task_id,)
        ).fetchall()
        return [TaskContext.from_row(r) for r in rows]

    def remove_context(self, task_id: int, path: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM task_context WHERE task_id = ? AND path = ?", (task_id, path)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def remove_scope(self, task_id: int, path_glob: str, mode: ScopeMode) -> bool:
        cur = self.conn.execute(
            "DELETE FROM task_file WHERE task_id = ? AND path_glob = ? AND mode = ?",
            (task_id, path_glob, mode.value),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def add_scope(
        self, task_id: int, path_glob: str, mode: ScopeMode = ScopeMode.WRITE
    ) -> TaskFile:
        self.conn.execute(
            """INSERT OR IGNORE INTO task_file (task_id, path_glob, mode, created_at)
               VALUES (?, ?, ?, ?)""",
            (task_id, path_glob, mode.value, utcnow()),
        )
        row = self.conn.execute(
            "SELECT * FROM task_file WHERE task_id = ? AND path_glob = ? AND mode = ?",
            (task_id, path_glob, mode.value),
        ).fetchone()
        return TaskFile.from_row(row)

    def list_scope(self, task_id: int) -> list[TaskFile]:
        rows = self.conn.execute(
            "SELECT * FROM task_file WHERE task_id = ? ORDER BY path_glob", (task_id,)
        ).fetchall()
        return [TaskFile.from_row(r) for r in rows]

    # ---- workspaces -------------------------------------------------------

    def create_workspace(
        self,
        project_id: int,
        path: str | Path,
        task_id: int | None = None,
        branch: str | None = None,
        state: WorkspaceState = WorkspaceState.PROVISIONING,
    ) -> Workspace:
        now = utcnow()
        cur = self.conn.execute(
            """INSERT INTO workspace (project_id, task_id, path, branch, state, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (project_id, task_id, str(path), branch, state.value, now),
        )
        return self.get_workspace(int(cur.lastrowid))

    def get_workspace(self, workspace_id: int) -> Workspace:
        row = self.conn.execute(
            "SELECT * FROM workspace WHERE id = ?", (workspace_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no workspace with id {workspace_id}")
        return Workspace.from_row(row)

    def find_workspace_by_path(self, path: str | Path) -> Workspace | None:
        row = self.conn.execute(
            "SELECT * FROM workspace WHERE path = ?", (str(path),)
        ).fetchone()
        return Workspace.from_row(row) if row else None

    def workspace_for_task(self, task_id: int) -> Workspace | None:
        """The workspace a task currently occupies, if any."""
        row = self.conn.execute(
            "SELECT * FROM workspace WHERE task_id = ? AND state IN (?, ?, ?) "
            "ORDER BY id DESC LIMIT 1",
            (
                task_id,
                WorkspaceState.PROVISIONING.value,
                WorkspaceState.READY.value,
                WorkspaceState.IN_USE.value,
            ),
        ).fetchone()
        return Workspace.from_row(row) if row else None

    def list_workspaces(
        self, project_id: int, states: Iterable[WorkspaceState] | None = None
    ) -> list[Workspace]:
        if states:
            values = [s.value for s in states]
            placeholders = ",".join("?" * len(values))
            rows = self.conn.execute(
                f"SELECT * FROM workspace WHERE project_id = ? AND state IN ({placeholders}) "
                "ORDER BY id",
                (project_id, *values),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM workspace WHERE project_id = ? ORDER BY id", (project_id,)
            ).fetchall()
        return [Workspace.from_row(r) for r in rows]

    def reusable_workspaces(self, project_id: int) -> list[Workspace]:
        """Released workspaces, most recently used first.

        Reuse is what makes concurrency affordable: the artifact dirs are already
        populated, so a reused workspace skips the install that dominates
        provisioning cost.
        """
        rows = self.conn.execute(
            "SELECT * FROM workspace WHERE project_id = ? AND state = ? "
            "ORDER BY COALESCE(last_used_at, created_at) DESC",
            (project_id, WorkspaceState.RELEASED.value),
        ).fetchall()
        return [Workspace.from_row(r) for r in rows]

    def update_workspace(
        self,
        workspace_id: int,
        state: WorkspaceState | None = None,
        task_id: int | None = None,
        branch: str | None = None,
        provision_seconds: float | None = None,
        disk_bytes: int | None = None,
        touch: bool = False,
        clear_task: bool = False,
    ) -> Workspace:
        now = utcnow()
        self.conn.execute(
            """UPDATE workspace SET
                   state = COALESCE(?, state),
                   task_id = CASE WHEN ? THEN NULL ELSE COALESCE(?, task_id) END,
                   branch = COALESCE(?, branch),
                   provisioned_at = CASE WHEN ? IS NOT NULL THEN ? ELSE provisioned_at END,
                   provision_seconds = COALESCE(?, provision_seconds),
                   disk_bytes = COALESCE(?, disk_bytes),
                   last_used_at = CASE WHEN ? THEN ? ELSE last_used_at END
               WHERE id = ?""",
            (
                state.value if state else None,
                int(clear_task),
                task_id,
                branch,
                provision_seconds,
                now,
                provision_seconds,
                disk_bytes,
                int(touch),
                now,
                workspace_id,
            ),
        )
        return self.get_workspace(workspace_id)

    def delete_workspace(self, workspace_id: int) -> None:
        self.conn.execute("DELETE FROM workspace WHERE id = ?", (workspace_id,))

    def workspace_has_live_run(self, workspace_id: int) -> bool:
        """A workspace backing a run that has not finished must not be reclaimed."""
        row = self.conn.execute(
            "SELECT 1 FROM run WHERE workspace_id = ? AND state IN (?, ?, ?) LIMIT 1",
            (
                workspace_id,
                RunState.STARTING.value,
                RunState.RUNNING.value,
                RunState.TERMINATING.value,
            ),
        ).fetchone()
        return row is not None

    # ---- runs -------------------------------------------------------------

    def start_run(
        self,
        task_id: int,
        agent_id: int,
        workspace_id: int | None = None,
        pid: int | None = None,
        resumed_from: int | None = None,
    ) -> Run:
        """Begin attempt N+1 on a task. Handoff and retry are the same call - only
        the agent differs."""
        now = utcnow()
        with self._tx():
            row = self.conn.execute(
                "UPDATE task SET attempt_count = attempt_count + 1, updated_at = ? WHERE id = ? "
                "RETURNING attempt_count",
                (now, task_id),
            ).fetchone()
            if row is None:
                raise NotFound(f"no task with id {task_id}")
            attempt = int(row[0])
            cur = self.conn.execute(
                """INSERT INTO run
                   (task_id, agent_id, workspace_id, attempt, resumed_from, state, pid,
                    heartbeat_at, started_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    agent_id,
                    workspace_id,
                    attempt,
                    resumed_from,
                    RunState.STARTING.value,
                    pid,
                    now,
                    now,
                ),
            )
            run_id = int(cur.lastrowid)
        self.append_event(run_id, EventKind.RUN_STARTED, {"attempt": attempt, "pid": pid})
        return self.get_run(run_id)

    def get_run(self, run_id: int) -> Run:
        row = self.conn.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(f"no run with id {run_id}")
        return Run.from_row(row)

    def list_runs(self, task_id: int) -> list[Run]:
        rows = self.conn.execute(
            "SELECT * FROM run WHERE task_id = ? ORDER BY attempt", (task_id,)
        ).fetchall()
        return [Run.from_row(r) for r in rows]

    def latest_run(self, task_id: int) -> Run | None:
        row = self.conn.execute(
            "SELECT * FROM run WHERE task_id = ? ORDER BY attempt DESC LIMIT 1", (task_id,)
        ).fetchone()
        return Run.from_row(row) if row else None

    def mark_run_running(self, run_id: int, pid: int | None = None) -> Run:
        self.conn.execute(
            "UPDATE run SET state = ?, pid = COALESCE(?, pid), heartbeat_at = ? WHERE id = ?",
            (RunState.RUNNING.value, pid, utcnow(), run_id),
        )
        return self.get_run(run_id)

    def heartbeat(self, run_id: int) -> None:
        """Liveness for startup reconciliation. Without a heartbeat plus a pid,
        recovery is guesswork (README section 18.2)."""
        self.conn.execute("UPDATE run SET heartbeat_at = ? WHERE id = ?", (utcnow(), run_id))

    def record_usage(
        self, run_id: int, input_tokens: int = 0, output_tokens: int = 0, cost: float = 0.0
    ) -> Run:
        self.conn.execute(
            """UPDATE run SET input_tokens = input_tokens + ?, output_tokens = output_tokens + ?,
               cost = cost + ? WHERE id = ?""",
            (input_tokens, output_tokens, cost, run_id),
        )
        return self.get_run(run_id)

    #: How much of the agent's own output a run keeps for diagnosis. Bounded on
    #: purpose: this row is read by the dashboard, and an unbounded transcript
    #: here would be the whole-repository problem wearing a different hat.
    RESULT_TAIL_LIMIT = 4000

    def record_result_tail(self, run_id: int, tail: str) -> None:
        """Keep the tail of what the agent actually said.

        `exit_detail` is the adapter's *classification*; this is the evidence it
        classified from. When a classification turns out to be wrong there was
        previously nothing left to check it against.
        """
        self.conn.execute(
            "UPDATE run SET result_tail = ? WHERE id = ?",
            (tail[-self.RESULT_TAIL_LIMIT :], run_id),
        )

    OUTPUT_LIMIT = 200_000

    def record_run_output(self, run_id: int, markdown: str) -> bool:
        """Keep the agent's final answer, bounded. Returns whether it was cut.

        Truncation is stated inside the text itself, so nobody reads a cut report
        believing it is the whole one.
        """
        truncated = len(markdown) > self.OUTPUT_LIMIT
        if truncated:
            markdown = (
                markdown[: self.OUTPUT_LIMIT]
                + f"\n\n---\n*Output truncated: the first {self.OUTPUT_LIMIT:,} of "
                f"{len(markdown):,} characters were kept.*"
            )
        self.conn.execute("UPDATE run SET output = ? WHERE id = ?", (markdown, run_id))
        return truncated

    def latest_output(self, task_id: int) -> dict[str, Any] | None:
        """The most recent attempt that produced a final answer, if any did."""
        row = self.conn.execute(
            """SELECT r.id AS run_id, r.attempt, r.ended_at, r.output, a.name AS agent
               FROM run r LEFT JOIN agent a ON a.id = r.agent_id
               WHERE r.task_id = ? AND r.output IS NOT NULL AND r.output != ''
               ORDER BY r.attempt DESC LIMIT 1""",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "run_id": row["run_id"],
            "attempt": row["attempt"],
            "agent": row["agent"],
            "ended_at": row["ended_at"],
            "markdown": row["output"],
        }

    def finish_run(
        self,
        run_id: int,
        exit_class: ExitClass,
        exit_detail: str | None = None,
        advance_task: bool = True,
    ) -> Run:
        """Close a run with a normalized exit and route the task accordingly.

        The task state is derived from the exit class rather than chosen by the
        caller, so every adapter routes identically.
        """
        now = utcnow()
        self.conn.execute(
            """UPDATE run SET state = ?, ended_at = ?, exit_class = ?, exit_detail = ?
               WHERE id = ?""",
            (RunState.FINISHED.value, now, exit_class.value, exit_detail, run_id),
        )
        self.append_event(
            run_id, EventKind.RUN_ENDED, {"exit_class": exit_class.value, "detail": exit_detail}
        )
        run = self.get_run(run_id)
        if advance_task:
            target = EXIT_TO_TASK_STATE[exit_class]
            task = self.get_task_by_id(run.task_id)
            # force: the run is already over, so refusing the write would leave the
            # task claiming RUNNING with nothing behind it.
            self.set_task_state(task.id, target, force=True)
        return run

    # ---- deliberate stops -------------------------------------------------

    def request_stop(
        self, task_id: int, intent: StopIntent, requested_by: str = ""
    ) -> Task:
        """Record that a person asked this task to stop, and return the task.

        Durable on purpose: the thing that has to act on this is a supervision
        loop in another process, and the request has to survive the orchestrator
        restarting between the ask and the stop. It is also why a pause is not
        lost when the backend dies mid-wind-down - reconciliation reads the same
        field and finishes the job.

        Compare-and-set on the intent being unset, so two requests racing produce
        one outcome. The winner is reported by `stop_requested` on the returned
        task; a caller that wanted the other intent can see it did not win.
        """
        self.conn.execute(
            """UPDATE task
                  SET stop_requested = ?, stop_requested_by = ?,
                      stop_requested_at = ?, updated_at = ?
                WHERE id = ? AND stop_requested IS NULL""",
            (intent.value, requested_by or None, utcnow(), utcnow(), task_id),
        )
        return self.get_task_by_id(task_id)

    def stop_request(self, task_id: int) -> StopIntent | None:
        """The pending deliberate stop for this task, if any."""
        row = self.conn.execute(
            "SELECT stop_requested FROM task WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None or row["stop_requested"] is None:
            return None
        try:
            return StopIntent(row["stop_requested"])
        except ValueError:
            # An unrecognised value is not a reason to keep stopping forever.
            return None

    def clear_stop_request(self, task_id: int) -> None:
        """Forget a request that has been carried out, or that resume supersedes.

        Called when the stop completes and when a person resumes. Leaving it set
        would stop the very next run the moment it started.
        """
        self.conn.execute(
            """UPDATE task
                  SET stop_requested = NULL, stop_requested_by = NULL,
                      stop_requested_at = NULL, updated_at = ?
                WHERE id = ?""",
            (utcnow(), task_id),
        )

    def live_runs(self, project_id: int | None = None) -> list[Run]:
        """Runs the database still believes are open.

        Either genuinely live, or the wreckage of a process that died without
        closing itself - telling those apart is reconciliation's whole job.
        """
        states = (RunState.STARTING.value, RunState.RUNNING.value, RunState.TERMINATING.value)
        if project_id is None:
            rows = self.conn.execute(
                "SELECT * FROM run WHERE state IN (?, ?, ?) ORDER BY id", states
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT r.* FROM run r JOIN task t ON t.id = r.task_id
                   WHERE t.project_id = ? AND r.state IN (?, ?, ?) ORDER BY r.id""",
                (project_id, *states),
            ).fetchall()
        return [Run.from_row(r) for r in rows]

    def tasks_needing_reconciliation(self, project_id: int) -> list[Task]:
        """Tasks the database claims are in flight. At startup each must be checked
        against reality: live pid? worktree present? branch at which commit?"""
        values = [s.value for s in LIVE_TASK_STATES]
        placeholders = ",".join("?" * len(values))
        rows = self.conn.execute(
            f"SELECT * FROM task WHERE project_id = ? AND state IN ({placeholders}) ORDER BY id",
            (project_id, *values),
        ).fetchall()
        return [Task.from_row(r) for r in rows]

    # ---- event log --------------------------------------------------------

    def append_event(
        self, run_id: int, kind: EventKind, payload: dict[str, Any] | None = None
    ) -> Event:
        """Append to the log a checkpoint later folds over. Called as things happen,
        never reconstructed afterwards."""
        with self._tx():
            row = self.conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM event WHERE run_id = ?", (run_id,)
            ).fetchone()
            seq = int(row[0])
            cur = self.conn.execute(
                "INSERT INTO event (run_id, seq, ts, kind, payload) VALUES (?, ?, ?, ?, ?)",
                (run_id, seq, utcnow(), kind.value, json.dumps(payload or {})),
            )
        event_row = self.conn.execute(
            "SELECT * FROM event WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
        return Event.from_row(event_row)

    # ---- diagnostic log ---------------------------------------------------
    #
    # Separate from `event` on purpose; the schema comment says why. These are
    # the only two queries the Logs surface needs, and both are bounded.

    def append_log(
        self,
        level: str,
        event: str,
        component: str,
        message: str = "",
        project_id: int | None = None,
        task_id: int | None = None,
        task_ref: str | None = None,
        thread_ref: str | None = None,
        run_id: int | None = None,
        agent: str | None = None,
        duration_ms: int | None = None,
        fields: dict[str, Any] | None = None,
    ) -> int:
        """Write one diagnostic record. Never raises.

        Logging must not be the reason a run fails - an orchestrator that dies
        because its log sink is unavailable has made observability into an
        outage. Every failure here is swallowed and the caller carries on.
        """
        try:
            cur = self.conn.execute(
                """INSERT INTO log (ts, level, event, component, message, project_id,
                                    task_id, task_ref, thread_ref, run_id, agent,
                                    duration_ms, fields)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    utcnow(),
                    level,
                    event,
                    component,
                    message,
                    project_id,
                    task_id,
                    task_ref,
                    thread_ref,
                    run_id,
                    agent,
                    duration_ms,
                    json.dumps(fields or {}),
                ),
            )
            return int(cur.lastrowid or 0)
        except sqlite3.Error:
            return 0

    def query_logs(
        self,
        project_id: int | None = None,
        task_id: int | None = None,
        task_ref: str | None = None,
        run_id: int | None = None,
        level: str | None = None,
        component: str | None = None,
        event: str | None = None,
        agent: str | None = None,
        since: str | None = None,
        until: str | None = None,
        search: str | None = None,
        limit: int = 100,
        cursor: int | None = None,
    ) -> list[dict[str, Any]]:
        """Read the log, newest first, one bounded page at a time.

        Ordering is by `id` rather than by `ts`: timestamps here have second
        granularity, and several records inside one second are the normal case
        for a run, so a timestamp cursor would either skip or repeat them. The
        id is monotonic and unique, which is what a cursor has to be.

        `limit` is clamped rather than trusted, so no caller - including a URL a
        person typed - can ask for an unbounded response.
        """
        where: list[str] = []
        args: list[Any] = []

        for column, value in (
            ("project_id", project_id),
            ("run_id", run_id),
            ("component", component),
            ("event", event),
            ("agent", agent),
        ):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(value)

        # A task matches on either column. `task_id` is the precise one, but a
        # record written before the task row was resolved - or by a component
        # that only had the ref - carries only `task_ref`, and filtering on the
        # id alone would silently hide exactly those. The denormalized column
        # exists for this, so both are consulted.
        if task_id is not None or task_ref is not None:
            clauses: list[str] = []
            if task_id is not None:
                clauses.append("task_id = ?")
                args.append(task_id)
            if task_ref is not None:
                clauses.append("task_ref = ?")
                args.append(task_ref)
            where.append(f"({' OR '.join(clauses)})")

        if level:
            # A level filter means "this severity and worse", which is what an
            # operator means by it; matching it exactly would hide the errors.
            wanted = LOG_LEVELS.get(level.upper())
            if wanted is not None:
                names = [n for n, rank in LOG_LEVELS.items() if rank >= wanted]
                where.append(f"level IN ({', '.join('?' * len(names))})")
                args.extend(names)
        if since:
            where.append("ts >= ?")
            args.append(since)
        if until:
            where.append("ts <= ?")
            args.append(until)
        if search:
            where.append("(message LIKE ? OR event LIKE ? OR fields LIKE ?)")
            args.extend([f"%{search}%"] * 3)
        if cursor:
            where.append("id < ?")
            args.append(cursor)

        clause = f"WHERE {' AND '.join(where)}" if where else ""
        capped = max(1, min(int(limit), MAX_LOG_PAGE))
        rows = self.conn.execute(
            f"SELECT * FROM log {clause} ORDER BY id DESC LIMIT ?", (*args, capped)
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            record = dict(row)
            try:
                record["fields"] = json.loads(record.get("fields") or "{}")
            except ValueError:
                record["fields"] = {}
            out.append(record)
        return out

    def prune_logs(self, keep: int = MAX_LOG_ROWS) -> int:
        """Drop the oldest records beyond `keep`, and report how many went.

        Retention by row count rather than by age: the thing that actually has to
        be bounded is the database file, and one busy day produces more rows than
        a quiet month. Age-based retention bounds neither.
        """
        row = self.conn.execute("SELECT COUNT(*) FROM log").fetchone()
        excess = int(row[0]) - keep
        if excess <= 0:
            return 0
        self.conn.execute(
            "DELETE FROM log WHERE id IN (SELECT id FROM log ORDER BY id LIMIT ?)",
            (excess,),
        )
        return excess

    def list_events(
        self, run_id: int, from_seq: int = 1, to_seq: int | None = None
    ) -> list[Event]:
        rows = self.conn.execute(
            "SELECT * FROM event WHERE run_id = ? AND seq >= ? AND seq <= ? ORDER BY seq",
            (run_id, from_seq, to_seq if to_seq is not None else 2**63 - 1),
        ).fetchall()
        return [Event.from_row(r) for r in rows]

    def events_since(
        self, project_id: int, after_id: int = 0, limit: int = 200
    ) -> list[tuple[Event, str, int]]:
        """Events across a project's runs, newest last, after a given row id.

        Row id rather than `seq`, because `seq` restarts per run: a live view needs
        one monotonic cursor over the whole project, and the primary key is the only
        thing that is one.
        """
        rows = self.conn.execute(
            """SELECT e.*, t.ref AS task_ref, r.attempt AS attempt
               FROM event e
               JOIN run r ON r.id = e.run_id
               JOIN task t ON t.id = r.task_id
               WHERE t.project_id = ? AND e.id > ?
               ORDER BY e.id LIMIT ?""",
            (project_id, after_id, limit),
        ).fetchall()
        return [(Event.from_row(r), r["task_ref"], int(r["attempt"])) for r in rows]

    def recent_events(
        self, project_id: int, limit: int = 50
    ) -> list[tuple[Event, str, int]]:
        """The tail of a project's log, oldest first within the window."""
        rows = self.conn.execute(
            """SELECT e.*, t.ref AS task_ref, r.attempt AS attempt
               FROM event e
               JOIN run r ON r.id = e.run_id
               JOIN task t ON t.id = r.task_id
               WHERE t.project_id = ?
               ORDER BY e.id DESC LIMIT ?""",
            (project_id, limit),
        ).fetchall()
        return [(Event.from_row(r), r["task_ref"], int(r["attempt"])) for r in reversed(rows)]

    def max_event_seq(self, run_id: int) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM event WHERE run_id = ?", (run_id,)
        ).fetchone()
        return int(row[0])

    def scope_denials(
        self, project_id: int, task_id: int | None = None, run_id: int | None = None
    ) -> list[ScopeDenial]:
        """Denied tool calls across the project, newest first.

        Read from the event log rather than a table of their own: a denial is
        something that happened during a run, and the run is what owns it.

        `run_id` narrows to a single attempt, which is what a review gate needs:
        the event log is immutable, so a denial from run N is still there during
        run N+1, and counting it again would make one denial escalate every future
        run of that task forever. Reporting surfaces (`pegasus scope denials`) want
        the task-wide history and leave it unset.
        """
        sql = """SELECT e.run_id, e.ts, e.payload, t.id AS task_id, t.ref
                 FROM event e
                 JOIN run r ON r.id = e.run_id
                 JOIN task t ON t.id = r.task_id
                 WHERE e.kind = ? AND t.project_id = ?"""
        params: list[Any] = [EventKind.SCOPE_DENIED.value, project_id]
        if task_id is not None:
            sql += " AND t.id = ?"
            params.append(task_id)
        if run_id is not None:
            sql += " AND e.run_id = ?"
            params.append(run_id)
        sql += " ORDER BY e.ts DESC, e.id DESC"
        return [ScopeDenial.from_row(r) for r in self.conn.execute(sql, params).fetchall()]

    # ---- checkpoints ------------------------------------------------------

    def write_checkpoint(
        self,
        task_id: int,
        run_id: int,
        from_seq: int,
        to_seq: int,
        phase: str | None = None,
        summary: str = "",
        done: list[str] | None = None,
        undone: list[str] | None = None,
        files_changed: list[str] | None = None,
        blockers: list[str] | None = None,
        git_state: dict[str, Any] | None = None,
        test_state: dict[str, Any] | None = None,
        memory_refs: list[int] | None = None,
    ) -> Checkpoint:
        cur = self.conn.execute(
            """INSERT INTO checkpoint
               (task_id, run_id, from_seq, to_seq, phase, summary, done, undone, files_changed,
                blockers, git_state, test_state, memory_refs, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id,
                run_id,
                from_seq,
                to_seq,
                phase,
                summary,
                json.dumps(done or []),
                json.dumps(undone or []),
                json.dumps(files_changed or []),
                json.dumps(blockers or []),
                json.dumps(git_state or {}),
                json.dumps(test_state or {}),
                json.dumps(memory_refs or []),
                utcnow(),
            ),
        )
        checkpoint_id = int(cur.lastrowid)
        self.append_event(run_id, EventKind.CHECKPOINT_WRITTEN, {"checkpoint_id": checkpoint_id})
        row = self.conn.execute(
            "SELECT * FROM checkpoint WHERE id = ?", (checkpoint_id,)
        ).fetchone()
        return Checkpoint.from_row(row)

    def latest_checkpoint(self, task_id: int) -> Checkpoint | None:
        row = self.conn.execute(
            "SELECT * FROM checkpoint WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
        ).fetchone()
        return Checkpoint.from_row(row) if row else None

    def list_decisions(self, task_id: int) -> list[Decision]:
        """Return the durable reasoning for a task, in the order it was made.

        Decisions deliberately live outside a run's event window: handoff must
        preserve a settled choice even when a later checkpoint belongs to a new
        run.
        """
        rows = self.conn.execute(
            "SELECT * FROM decision WHERE task_id = ? ORDER BY id", (task_id,)
        ).fetchall()
        return [Decision.from_row(row) for row in rows]

    # ---- baselines --------------------------------------------------------

    def record_baseline(
        self,
        project_id: int,
        commit_sha: str,
        failing: list[str] | None = None,
        totals: dict[str, Any] | None = None,
        duration_seconds: float | None = None,
    ) -> Baseline:
        """Record what the checks did at one commit, before any agent touched it.

        The integration point for automatic capture (build step 12): the
        verification runner will call this at `init` and again at each task's
        branch point. Re-recording the same commit replaces the row, because a
        baseline is a fact about a commit and the newer measurement is the better
        one.
        """
        self.conn.execute(
            """INSERT INTO baseline
               (project_id, commit_sha, captured_at, duration_seconds, failing, totals)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(project_id, commit_sha) DO UPDATE SET
                   captured_at = excluded.captured_at,
                   duration_seconds = excluded.duration_seconds,
                   failing = excluded.failing,
                   totals = excluded.totals""",
            (
                project_id,
                commit_sha,
                utcnow(),
                duration_seconds,
                json.dumps(failing or []),
                json.dumps(totals or {}),
            ),
        )
        return self.baseline_for_commit(project_id, commit_sha)

    def baseline_for_commit(self, project_id: int, commit_sha: str) -> Baseline:
        row = self.conn.execute(
            "SELECT * FROM baseline WHERE project_id = ? AND commit_sha = ?",
            (project_id, commit_sha),
        ).fetchone()
        if row is None:
            raise NotFound(f"no baseline for commit {commit_sha[:8]}")
        return Baseline.from_row(row)

    def latest_baseline(self, project_id: int) -> Baseline | None:
        row = self.conn.execute(
            "SELECT * FROM baseline WHERE project_id = ? ORDER BY captured_at DESC, id DESC LIMIT 1",
            (project_id,),
        ).fetchone()
        return Baseline.from_row(row) if row else None

    def has_baseline(self, project_id: int, commit_sha: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM baseline WHERE project_id = ? AND commit_sha = ?",
            (project_id, commit_sha),
        ).fetchone()
        return row is not None

    # ---- verification and review ------------------------------------------

    def record_verification(
        self,
        task_id: int,
        kind: VerificationKind,
        run_id: int | None = None,
        baseline_id: int | None = None,
        commit_sha: str | None = None,
        passed: bool | None = None,
        newly_failing: list[str] | None = None,
        still_failing: list[str] | None = None,
        newly_passing: list[str] | None = None,
        flaky: list[str] | None = None,
        duration_seconds: float | None = None,
        detail: dict[str, Any] | None = None,
    ) -> Verification:
        """Record one judgement. Every verification is kept, never overwritten:
        a task verified, reopened and re-verified has a history worth reading."""
        cur = self.conn.execute(
            """INSERT INTO verification
               (task_id, run_id, baseline_id, kind, commit_sha, passed, newly_failing,
                still_failing, newly_passing, flaky, duration_seconds, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id,
                run_id,
                baseline_id,
                kind.value,
                commit_sha,
                None if passed is None else int(passed),
                json.dumps(newly_failing or []),
                json.dumps(still_failing or []),
                json.dumps(newly_passing or []),
                json.dumps(flaky or []),
                duration_seconds,
                json.dumps(detail or {}),
                utcnow(),
            ),
        )
        row = self.conn.execute(
            "SELECT * FROM verification WHERE id = ?", (int(cur.lastrowid),)
        ).fetchone()
        return Verification.from_row(row)

    def list_verifications(
        self, task_id: int, kind: VerificationKind | None = None
    ) -> list[Verification]:
        sql = "SELECT * FROM verification WHERE task_id = ?"
        params: list[Any] = [task_id]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind.value)
        rows = self.conn.execute(sql + " ORDER BY id", params).fetchall()
        return [Verification.from_row(r) for r in rows]

    def latest_verification(
        self, task_id: int, kind: VerificationKind | None = None
    ) -> Verification | None:
        results = self.list_verifications(task_id, kind)
        return results[-1] if results else None

    def open_review(
        self,
        task_id: int,
        risk_tier: RiskTier,
        required_human: bool,
        notes: str = "",
    ) -> Review:
        """Open the merge gate for a task. Not an approval - only a record that the
        gate was reached and what it decided was needed."""
        cur = self.conn.execute(
            """INSERT INTO review (task_id, risk_tier, required_human, notes, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (task_id, risk_tier.value, int(required_human), notes, utcnow()),
        )
        return self.get_review(int(cur.lastrowid))

    def get_review(self, review_id: int) -> Review:
        row = self.conn.execute("SELECT * FROM review WHERE id = ?", (review_id,)).fetchone()
        if row is None:
            raise NotFound(f"no review with id {review_id}")
        return Review.from_row(row)

    def latest_review(self, task_id: int) -> Review | None:
        row = self.conn.execute(
            "SELECT * FROM review WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,)
        ).fetchone()
        return Review.from_row(row) if row else None

    def approve_review(self, review_id: int, approved_by: str, notes: str = "") -> Review:
        """Record who approved, and when.

        `approved_by` is required rather than defaulted: an approval with no name
        on it is not an approval, and the automatic path names itself too.
        """
        self.conn.execute(
            """UPDATE review SET approved_by = ?, approved_at = ?,
               notes = CASE WHEN ? = '' THEN notes ELSE ? END WHERE id = ?""",
            (approved_by, utcnow(), notes, notes, review_id),
        )
        return self.get_review(review_id)

    # ---- memory -----------------------------------------------------------
    #
    # A separate store from task state by design (Decision 3). These are plain
    # rows plus an FTS index; the graph and search backends the spec allows for
    # later can replace the queries without changing what is stored.

    def add_memory(
        self,
        project_id: int,
        kind: MemoryKind,
        statement: str,
        detail: str = "",
        confidence: float = 0.5,
        source_task_id: int | None = None,
        source_run_id: int | None = None,
        source_commit: str | None = None,
        source_paths: Iterable[str] = (),
        confirmed_by: str | None = "system",
        proposed_by: str | None = None,
    ) -> Memory:
        """Write one memory row.

        `confirmed_by` defaults to set, because both existing writers carry the
        authority the column records: `harvest` writes from a task whose checks
        passed, and `pegasus memory add` is a person. Pass `confirmed_by=None`
        with a `proposed_by` to store a *proposal* - suggested by a conversation,
        stored and visible, and never retrieved into a context packet until
        somebody agrees.
        """
        now = utcnow()
        cur = self.conn.execute(
            """INSERT INTO memory (project_id, kind, statement, detail, confidence,
                                   source_task_id, source_run_id, source_commit,
                                   source_paths, confirmed_at, confirmed_by,
                                   proposed_by, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                project_id,
                kind.value,
                statement,
                detail,
                confidence,
                source_task_id,
                source_run_id,
                source_commit,
                json.dumps(list(source_paths)),
                now if confirmed_by else None,
                confirmed_by,
                proposed_by,
                now,
                now,
            ),
        )
        return self.get_memory(int(cur.lastrowid))

    def confirm_memory(self, memory_id: int, by: str) -> Memory:
        """A person agrees a proposal is true, and it becomes retrievable.

        Attributable on purpose: a fact that shapes every future context packet
        should carry the name of whoever vouched for it, the same way a scope
        grant carries `granted_by`.
        """
        self.conn.execute(
            "UPDATE memory SET confirmed_at = ?, confirmed_by = ?, updated_at = ? "
            "WHERE id = ? AND confirmed_at IS NULL",
            (utcnow(), by, utcnow(), memory_id),
        )
        self.conn.commit()
        return self.get_memory(memory_id)

    def discard_proposal(self, memory_id: int) -> bool:
        """Delete a proposal nobody agreed with.

        The only deletion in this layer, and it is not an exception to "nothing
        is ever deleted" - that rule protects things the project *believed*. A
        proposal was never believed by anybody, so there is no provenance to
        preserve and keeping it would clutter the screen that exists to triage it.
        A *confirmed* memory is still only ever invalidated, never removed.
        """
        cur = self.conn.execute(
            "DELETE FROM memory WHERE id = ? AND confirmed_at IS NULL", (memory_id,)
        )
        self.conn.commit()
        return cur.rowcount > 0

    def list_proposals(self, project_id: int, limit: int = 50) -> list[Memory]:
        rows = self.conn.execute(
            "SELECT * FROM memory WHERE project_id = ? AND confirmed_at IS NULL "
            "AND invalidated_at IS NULL ORDER BY id DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
        return [Memory.from_row(r) for r in rows]

    def get_memory(self, memory_id: int) -> Memory:
        row = self.conn.execute("SELECT * FROM memory WHERE id = ?", (memory_id,)).fetchone()
        if row is None:
            raise NotFound(f"no memory with id {memory_id}")
        return Memory.from_row(row)

    def list_memory(
        self,
        project_id: int,
        kind: MemoryKind | None = None,
        include_invalidated: bool = False,
        include_proposals: bool = False,
        limit: int = 200,
    ) -> list[Memory]:
        """Confirmed, live memory by default.

        Proposals are excluded unless asked for, and that default is the whole
        safety property: every retrieval path - `relevant`, `relevant_to_thread`,
        the context packets - goes through here, so a suggestion a model made
        cannot reach a prompt by anybody forgetting to filter it.
        """
        sql = "SELECT * FROM memory WHERE project_id = ?"
        params: list[Any] = [project_id]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind.value)
        if not include_invalidated:
            sql += " AND invalidated_at IS NULL"
        if not include_proposals:
            sql += " AND confirmed_at IS NOT NULL"
        sql += " ORDER BY confidence DESC, id DESC LIMIT ?"
        params.append(limit)
        return [Memory.from_row(r) for r in self.conn.execute(sql, params).fetchall()]

    def search_memory(
        self,
        project_id: int,
        match: str,
        limit: int = 20,
        include_invalidated: bool = False,
        include_proposals: bool = False,
    ) -> list[Memory]:
        """Full-text search over statements and details.

        `match` is FTS5 syntax and is built by the caller, which is the only place
        that knows whether the words came from a person or from a task's objective.

        Proposals are excluded by default, like `list_memory`: this is the other
        retrieval path into a context packet, and a suggestion must not reach a
        prompt through it either.
        """
        sql = """SELECT m.* FROM memory_fts f JOIN memory m ON m.id = f.rowid
                 WHERE memory_fts MATCH ? AND m.project_id = ?"""
        params: list[Any] = [match, project_id]
        if not include_invalidated:
            sql += " AND m.invalidated_at IS NULL"
        if not include_proposals:
            sql += " AND m.confirmed_at IS NOT NULL"
        sql += " ORDER BY rank LIMIT ?"
        params.append(limit)
        try:
            rows = self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            # A malformed MATCH expression is a bad question, not a broken store.
            return []
        return [Memory.from_row(r) for r in rows]

    def memory_from_task(self, task_id: int, include_invalidated: bool = True) -> list[Memory]:
        """What one task taught the project. Read when that task is revoked."""
        sql = "SELECT * FROM memory WHERE source_task_id = ?"
        if not include_invalidated:
            sql += " AND invalidated_at IS NULL"
        return [Memory.from_row(r) for r in self.conn.execute(sql + " ORDER BY id", (task_id,)).fetchall()]

    def invalidate_memory(self, memory_id: int, reason: str) -> Memory:
        """Revoke rather than delete. A memory that turned out to be wrong is
        itself a fact worth keeping - and deleting it would silently change the
        provenance of every context packet that ever carried it."""
        self.conn.execute(
            "UPDATE memory SET invalidated_at = ?, invalidated_reason = ?, updated_at = ? WHERE id = ?",
            (utcnow(), reason, utcnow(), memory_id),
        )
        return self.get_memory(memory_id)

    def set_memory_confidence(self, memory_id: int, confidence: float) -> Memory:
        self.conn.execute(
            "UPDATE memory SET confidence = ?, updated_at = ? WHERE id = ?",
            (confidence, utcnow(), memory_id),
        )
        return self.get_memory(memory_id)

    def add_memory_edge(self, from_memory_id: int, to_memory_id: int, relation: str) -> MemoryEdge:
        self.conn.execute(
            """INSERT OR IGNORE INTO memory_edge (from_memory_id, to_memory_id, relation, created_at)
               VALUES (?, ?, ?, ?)""",
            (from_memory_id, to_memory_id, relation, utcnow()),
        )
        row = self.conn.execute(
            "SELECT * FROM memory_edge WHERE from_memory_id = ? AND to_memory_id = ? AND relation = ?",
            (from_memory_id, to_memory_id, relation),
        ).fetchone()
        return MemoryEdge.from_row(row)

    def memory_edges(self, memory_id: int, relation: str | None = None) -> list[MemoryEdge]:
        """Edges in both directions: a relation between two facts belongs to both."""
        sql = """SELECT * FROM memory_edge
                 WHERE (from_memory_id = ? OR to_memory_id = ?)"""
        params: list[Any] = [memory_id, memory_id]
        if relation is not None:
            sql += " AND relation = ?"
            params.append(relation)
        return [MemoryEdge.from_row(r) for r in self.conn.execute(sql + " ORDER BY id", params).fetchall()]

    # ---- model registry ---------------------------------------------------

    def prune_builtin_models(self, provider_id: int, keep: Iterable[str]) -> int:
        """Drop BUILTIN rows a provider no longer offers. Returns how many went.

        A BUILTIN row is a cache of what the provider said last time, rebuilt on
        every startup - so one the provider has stopped naming is stale, not
        history, and leaving it makes the picker offer a model that no longer
        exists. That happened when the Gemini catalogue moved from one entry per
        model-and-effort to one per model: the retired ids stayed and the list
        showed both shapes at once.

        **Only BUILTIN.** A CONFIGURED row is an operator's decision and is
        never removed here, the same rule `upsert_model` follows in the other
        direction. Transcripts are unaffected either way: `message.model_key` is
        a plain string with no foreign key, precisely so history outlives the
        registry row that described it.
        """
        keys = list(keep)
        if not keys:
            # An empty catalogue means the provider could not answer - a CLI
            # temporarily off PATH, a query that timed out. Pruning to match it
            # would empty the registry for a condition that fixes itself.
            return 0
        placeholders = ",".join("?" for _ in keys)
        cur = self.conn.execute(
            f"DELETE FROM model WHERE provider_id = ? AND source = ? "
            f"AND key NOT IN ({placeholders})",
            (provider_id, ModelSource.BUILTIN.value, *keys),
        )
        self.conn.commit()
        return int(cur.rowcount or 0)

    def upsert_model(
        self,
        key: str,
        provider_id: int,
        display_name: str,
        context_window: int | None = None,
        max_output: int | None = None,
        input_price: float | None = None,
        output_price: float | None = None,
        capabilities: dict[str, Any] | None = None,
        source: ModelSource = ModelSource.BUILTIN,
        sort_order: int = 0,
    ) -> Model:
        """Add or refresh a registry entry.

        A CONFIGURED row is never overwritten by a BUILTIN or DISCOVERED one -
        detection suggests and configuration decides, the same rule the stack and
        verification contract already follow. `enabled` is likewise left alone on
        update: it is an operator's choice, not a property of the model.
        """
        now = utcnow()
        self.conn.execute(
            """INSERT INTO model
               (key, provider_id, display_name, context_window, max_output,
                input_price, output_price, capabilities, source, sort_order,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (key) DO UPDATE SET
                   provider_id    = excluded.provider_id,
                   display_name   = excluded.display_name,
                   context_window = excluded.context_window,
                   max_output     = excluded.max_output,
                   input_price    = excluded.input_price,
                   output_price   = excluded.output_price,
                   capabilities   = excluded.capabilities,
                   source         = excluded.source,
                   sort_order     = excluded.sort_order,
                   updated_at     = excluded.updated_at
               WHERE model.source != 'CONFIGURED' OR excluded.source = 'CONFIGURED'""",
            (
                key,
                provider_id,
                display_name,
                context_window,
                max_output,
                input_price,
                output_price,
                json.dumps(capabilities or {}),
                source.value,
                sort_order,
                now,
                now,
            ),
        )
        self.conn.commit()
        return self.model_by_key(key)

    def model_by_key(self, key: str) -> Model:
        row = self.conn.execute("SELECT * FROM model WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise NotFound(f"no model with key {key!r}")
        return Model.from_row(row)

    def find_model(self, key: str) -> Model | None:
        row = self.conn.execute("SELECT * FROM model WHERE key = ?", (key,)).fetchone()
        return Model.from_row(row) if row else None

    def list_models(self, enabled_only: bool = False) -> list[Model]:
        sql = "SELECT * FROM model"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY sort_order, display_name"
        return [Model.from_row(r) for r in self.conn.execute(sql).fetchall()]

    def set_model_enabled(self, key: str, enabled: bool) -> Model:
        self.conn.execute(
            "UPDATE model SET enabled = ?, updated_at = ? WHERE key = ?",
            (1 if enabled else 0, utcnow(), key),
        )
        self.conn.commit()
        return self.model_by_key(key)

    # ---- threads ----------------------------------------------------------

    def create_thread(
        self,
        project_id: int,
        title: str = "",
        model_key: str | None = None,
    ) -> Thread:
        now = utcnow()
        with self._tx():
            seq = self.conn.execute(
                "UPDATE project SET thread_seq = thread_seq + 1, updated_at = ? "
                "WHERE id = ? RETURNING thread_seq",
                (now, project_id),
            ).fetchone()
            if seq is None:
                raise NotFound(f"no project with id {project_id}")
            ref = f"C-{seq[0]:03d}"
            # A new chat starts on Ask, Claude Code's own default: an edit the
            # grants do not cover pauses for the person instead of failing.
            cur = self.conn.execute(
                """INSERT INTO thread
                   (project_id, ref, title, model_key, permission_mode, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'ask', ?, ?)""",
                (project_id, ref, title, model_key, now, now),
            )
            thread_id = int(cur.lastrowid)
        return self.thread(thread_id)

    def thread(self, thread_id: int) -> Thread:
        row = self.conn.execute("SELECT * FROM thread WHERE id = ?", (thread_id,)).fetchone()
        if row is None:
            raise NotFound(f"no thread with id {thread_id}")
        return Thread.from_row(row)

    def thread_by_ref(self, project_id: int, ref: str) -> Thread:
        row = self.conn.execute(
            "SELECT * FROM thread WHERE project_id = ? AND ref = ?", (project_id, ref)
        ).fetchone()
        if row is None:
            raise NotFound(f"no thread {ref} in project {project_id}")
        return Thread.from_row(row)

    def list_threads(
        self, project_id: int, include_archived: bool = False, limit: int = 100
    ) -> list[Thread]:
        sql = "SELECT * FROM thread WHERE project_id = ?"
        if not include_archived:
            sql += " AND archived_at IS NULL"
        sql += " ORDER BY updated_at DESC LIMIT ?"
        rows = self.conn.execute(sql, (project_id, limit)).fetchall()
        return [Thread.from_row(r) for r in rows]

    def update_thread(
        self,
        thread_id: int,
        title: str | None = None,
        model_key: str | None = None,
        workspace_id: int | None = None,
        archived: bool | None = None,
        pinned: bool | None = None,
        title_source: str | None = None,
        provider_session: str | None = None,
        account_key: str | None = None,
        clear_account: bool = False,
    ) -> Thread:
        """Patch a thread. Only the fields passed are written, so selecting a
        model does not clear a title somebody just set in another tab."""
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [utcnow()]
        if title is not None:
            sets.append("title = ?")
            params.append(title)
        if model_key is not None:
            sets.append("model_key = ?")
            params.append(model_key)
        if provider_session is not None:
            sets.append("provider_session = ?")
            params.append(provider_session)
        if account_key is not None or clear_account:
            sets.append("account_key = ?")
            params.append(None if clear_account else account_key)
        if workspace_id is not None:
            sets.append("workspace_id = ?")
            params.append(workspace_id)
        if archived is not None:
            sets.append("archived_at = ?")
            params.append(utcnow() if archived else None)
        if pinned is not None:
            sets.append("pinned_at = ?")
            params.append(utcnow() if pinned else None)
        if title_source is not None:
            sets.append("title_source = ?")
            params.append(title_source)
        params.append(thread_id)
        cur = self.conn.execute(
            f"UPDATE thread SET {', '.join(sets)} WHERE id = ?", params
        )
        if cur.rowcount == 0:
            raise NotFound(f"no thread with id {thread_id}")
        self.conn.commit()
        return self.thread(thread_id)

    def set_thread_coach(self, thread_id: int, coach: str) -> Thread:
        """'' (follow the global setting) or 'off'. Leaves `updated_at` alone:
        flipping a switch is not activity and must not reorder the chat list."""
        if coach not in ("", "off"):
            raise ValueError(f"unknown coach mode {coach!r}")
        cur = self.conn.execute("UPDATE thread SET coach = ? WHERE id = ?", (coach, thread_id))
        if cur.rowcount == 0:
            raise NotFound(f"no thread with id {thread_id}")
        self.conn.commit()
        return self.thread(thread_id)

    def set_thread_fallback(
        self, thread_id: int, fallback: str, fallback_model: str | None = None
    ) -> Thread:
        """'' (off) or 'on', and the chat's own fallback model (None follows the
        setting). Like the coach switch, leaves `updated_at` alone."""
        if fallback not in ("", "on"):
            raise ValueError(f"unknown fallback mode {fallback!r}")
        cur = self.conn.execute(
            "UPDATE thread SET fallback = ?, fallback_model = ? WHERE id = ?",
            (fallback, fallback_model, thread_id),
        )
        if cur.rowcount == 0:
            raise NotFound(f"no thread with id {thread_id}")
        self.conn.commit()
        return self.thread(thread_id)

    def set_thread_permission_mode(self, thread_id: int, mode: str) -> Thread:
        """'ask', 'auto' or 'plan' (v19). Leaves `updated_at` alone, like the
        other switches: changing a mode is not activity."""
        if mode not in PERMISSION_MODES:
            raise ValueError(f"unknown permission mode {mode!r}")
        cur = self.conn.execute(
            "UPDATE thread SET permission_mode = ? WHERE id = ?", (mode, thread_id)
        )
        if cur.rowcount == 0:
            raise NotFound(f"no thread with id {thread_id}")
        self.conn.commit()
        return self.thread(thread_id)

    # ---- held tool calls (v19) -----------------------------------------------

    def create_permission_request(
        self,
        thread_id: int,
        *,
        tool: str,
        kind: str,
        target: str,
        reason: str,
        suggested_glob: str | None,
    ) -> dict[str, Any]:
        cur = self.conn.execute(
            """INSERT INTO permission_request
               (thread_id, tool, kind, target, reason, suggested_glob, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (thread_id, tool, kind, target, reason, suggested_glob, utcnow()),
        )
        self.conn.commit()
        return self.permission_request(int(cur.lastrowid))

    def permission_request(self, request_id: int) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM permission_request WHERE id = ?", (request_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"no permission request {request_id}")
        return dict(row)

    def list_permission_requests(
        self, thread_id: int, pending_only: bool = True, after_id: int = 0
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM permission_request WHERE thread_id = ? AND id > ?"
        if pending_only:
            sql += " AND status = 'pending'"
        sql += " ORDER BY id"
        return [dict(r) for r in self.conn.execute(sql, (thread_id, after_id)).fetchall()]

    def decide_permission_request(
        self, request_id: int, *, allowed: bool, decision: str, decided_by: str
    ) -> bool:
        """Settle a pending request. False when it was already settled - the
        first answer wins, so a second tab or a late click changes nothing."""
        cur = self.conn.execute(
            """UPDATE permission_request
               SET status = ?, decision = ?, decided_by = ?, decided_at = ?
               WHERE id = ? AND status = 'pending'""",
            ("allowed" if allowed else "denied", decision, decided_by, utcnow(), request_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def deny_pending_permissions(self, thread_id: int, decision: str, decided_by: str) -> int:
        cur = self.conn.execute(
            """UPDATE permission_request
               SET status = 'denied', decision = ?, decided_by = ?, decided_at = ?
               WHERE thread_id = ? AND status = 'pending'""",
            (decision, decided_by, utcnow(), thread_id),
        )
        self.conn.commit()
        return cur.rowcount

    # ---- prompt coach reviews (v17) ------------------------------------------

    def create_prompt_review(
        self,
        thread_id: int,
        *,
        tier: str,
        trigger: str,
        original: str,
        account_key: str | None,
        coach_model: str | None,
    ) -> dict[str, Any]:
        """A pending review. Earlier undecided reviews in the chat are abandoned:
        a new draft was reviewed, so the old one was never going to be sent."""
        now = utcnow()
        with self.conn:
            self.conn.execute(
                "UPDATE prompt_review SET outcome = 'abandoned', updated_at = ? "
                "WHERE thread_id = ? AND outcome IS NULL",
                (now, thread_id),
            )
            cur = self.conn.execute(
                """INSERT INTO prompt_review
                   (thread_id, account_key, tier, trigger, original, coach_model, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (thread_id, account_key, tier, trigger, original, coach_model, now, now),
            )
        return self.prompt_review(int(cur.lastrowid))

    def prompt_review(self, review_id: int) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM prompt_review WHERE id = ?", (review_id,)).fetchone()
        if row is None:
            raise NotFound(f"no prompt review {review_id}")
        return _review_dict(row)

    def update_prompt_review(self, review_id: int, **fields: Any) -> dict[str, Any]:
        """Write the given columns. JSON columns take Python values."""
        allowed = {
            "verdict", "score", "issues", "questions", "answers", "final", "latency_ms",
            "input_tokens", "output_tokens", "cost_usd", "outcome", "error", "message_id",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"not prompt_review columns: {sorted(unknown)}")
        sets = ["updated_at = ?"]
        params: list[Any] = [utcnow()]
        for key, value in fields.items():
            sets.append(f"{key} = ?")
            params.append(json.dumps(value) if key in ("issues", "questions", "answers") else value)
        params.append(review_id)
        cur = self.conn.execute(f"UPDATE prompt_review SET {', '.join(sets)} WHERE id = ?", params)
        if cur.rowcount == 0:
            raise NotFound(f"no prompt review {review_id}")
        self.conn.commit()
        return self.prompt_review(review_id)

    def prompt_reviews_for_thread(self, thread_id: int) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM prompt_review WHERE thread_id = ? ORDER BY id", (thread_id,)
        ).fetchall()
        return [_review_dict(r) for r in rows]

    # ---- provider sessions --------------------------------------------------

    def provider_session(
        self, thread_id: int, provider: str, account_key: str | None = None
    ) -> ProviderSession | None:
        """The native session `account_key`'s login holds for this thread. A
        session made under another login is never returned: its id means
        nothing in this account's folder."""
        row = self.conn.execute(
            "SELECT * FROM thread_provider_session "
            "WHERE thread_id = ? AND provider = ? AND account_key = ?",
            (thread_id, provider, account_key or ""),
        ).fetchone()
        return ProviderSession.from_row(row) if row else None

    def list_provider_sessions(self, thread_id: int) -> list[ProviderSession]:
        rows = self.conn.execute(
            "SELECT * FROM thread_provider_session WHERE thread_id = ? ORDER BY provider",
            (thread_id,),
        ).fetchall()
        return [ProviderSession.from_row(r) for r in rows]

    def record_provider_session(
        self,
        thread_id: int,
        provider: str,
        provider_session_id: str | None = None,
        last_seen_message_seq: int | None = None,
        context_digest: str | None = None,
        account_key: str | None = None,
    ) -> ProviderSession:
        """Create or patch a thread's session for one provider. Only fields passed
        are written, so recording a session id never rewinds how much it has seen.

        A *different* native id is a different session that has seen nothing, so
        it resets `last_seen_message_seq` and `context_digest` unless the caller
        states them in the same call.
        """
        now = utcnow()
        existing = self.provider_session(thread_id, provider, account_key)
        if existing is None:
            self.conn.execute(
                """INSERT INTO thread_provider_session
                       (thread_id, provider, account_key, provider_session_id, last_seen_message_seq,
                        context_digest, last_used_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    thread_id,
                    provider,
                    account_key or "",
                    provider_session_id,
                    last_seen_message_seq or 0,
                    context_digest,
                    now,
                    now,
                    now,
                ),
            )
        else:
            sets = ["updated_at = ?", "last_used_at = ?"]
            params: list[Any] = [now, now]
            replaced = (
                provider_session_id is not None
                and existing.provider_session_id is not None
                and provider_session_id != existing.provider_session_id
            )
            if provider_session_id is not None:
                sets.append("provider_session_id = ?")
                params.append(provider_session_id)
            if last_seen_message_seq is not None:
                sets.append("last_seen_message_seq = ?")
                params.append(last_seen_message_seq)
            elif replaced:
                sets.append("last_seen_message_seq = 0")
            if context_digest is not None:
                sets.append("context_digest = ?")
                params.append(context_digest)
            elif replaced:
                sets.append("context_digest = NULL")
            params.append(existing.id)
            self.conn.execute(
                f"UPDATE thread_provider_session SET {', '.join(sets)} WHERE id = ?", params
            )
        self.conn.commit()
        record = self.provider_session(thread_id, provider, account_key)
        assert record is not None
        return record

    def delete_thread(self, thread_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM thread WHERE id = ?", (thread_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def fork_thread(self, thread_id: int, before_seq: int) -> Thread:
        """A new chat holding this chat's messages before `before_seq`.

        Edit-and-resend: the person rewrites a message, and the conversation
        continues from just before it in a chat of its own, so the original
        stays as it was. What is copied:

        - messages (content, role, model, provider, account, state), but **no
          tokens or cost** - those were spent once, by the original, and a copy
          that carried them would bill the same turn twice in every total;
        - attachments (`thread_context`): showing a file is not a decision.

        Not copied: write grants (`thread_file`), because a grant records that a
        person allowed *that* chat to write - the fork starts read-only like any
        new chat - and native CLI sessions, because the fork's history differs
        from theirs; its first turn starts a fresh session and is sent the
        copied history as a catch-up.
        """
        source = self.thread(thread_id)
        rows = self.conn.execute(
            "SELECT * FROM message WHERE thread_id = ? AND seq < ? ORDER BY seq",
            (thread_id, before_seq),
        ).fetchall()
        base = source.title or "Untitled chat"
        fork = self.create_thread(source.project_id, title=f"{base} (edited)", model_key=source.model_key)
        now = utcnow()
        with self._tx():
            self.conn.execute(
                "UPDATE thread SET account_key = ?, title_source = 'fork' WHERE id = ?",
                (source.account_key, fork.id),
            )
            for i, r in enumerate(rows, start=1):
                self.conn.execute(
                    """INSERT INTO message
                       (thread_id, seq, role, content, model_key, provider, account_key,
                        state, stop_reason, error, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        fork.id, i, r["role"], r["content"], r["model_key"], r["provider"],
                        r["account_key"], r["state"], r["stop_reason"], r["error"], r["created_at"],
                    ),
                )
            self.conn.execute(
                "UPDATE thread SET msg_seq = ?, updated_at = ? WHERE id = ?", (len(rows), now, fork.id)
            )
            ctx_cols = [
                c[1] for c in self.conn.execute("PRAGMA table_info(thread_context)").fetchall()
                if c[1] not in ("id", "thread_id")
            ]
            cols = ", ".join(ctx_cols)
            self.conn.execute(
                f"INSERT INTO thread_context (thread_id, {cols}) "
                f"SELECT ?, {cols} FROM thread_context WHERE thread_id = ?",
                (fork.id, thread_id),
            )
        return self.thread(fork.id)

    def empty_threads(self, older_than_seconds: float = 60.0) -> list[dict[str, Any]]:
        """Chats with no messages at all, created more than `older_than_seconds` ago.

        Left behind by the old New chat button, which stored a chat on every
        click. The age guard keeps a chat that is about to receive its first
        message (Home creates it, then sends) out of reach.
        """
        rows = self.conn.execute(
            """SELECT t.id, t.ref, t.title, t.created_at, p.name AS project
               FROM thread t JOIN project p ON p.id = t.project_id
               WHERE NOT EXISTS (SELECT 1 FROM message m WHERE m.thread_id = t.id)
               ORDER BY t.id"""
        ).fetchall()
        cutoff = datetime.now().astimezone().timestamp() - older_than_seconds
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                created = datetime.fromisoformat(r["created_at"]).timestamp()
            except (TypeError, ValueError):
                continue  # an unreadable date is not evidence of age
            if created <= cutoff:
                out.append(dict(r))
        return out

    def delete_empty_threads(self, thread_ids: Iterable[int]) -> int:
        """Delete these chats, each only if it still has no messages."""
        removed = 0
        with self.conn:
            for tid in thread_ids:
                cur = self.conn.execute(
                    "DELETE FROM thread WHERE id = ? "
                    "AND NOT EXISTS (SELECT 1 FROM message m WHERE m.thread_id = thread.id)",
                    (int(tid),),
                )
                removed += cur.rowcount
        return removed

    # ---- messages ---------------------------------------------------------

    def append_message(
        self,
        thread_id: int,
        role: MessageRole,
        content: Iterable[ContentBlock] | None = None,
        model_key: str | None = None,
        provider: str | None = None,
        state: TurnState = TurnState.COMPLETED,
        account_key: str | None = None,
        stop_reason: str | None = None,
    ) -> Message:
        """Append a turn and allocate its sequence number.

        The allocator lives on the thread row and is bumped in the same
        transaction as the insert, so two turns racing - a user sending while a
        tool result lands - cannot take the same seq.
        """
        now = utcnow()
        blocks = [b.model_dump(mode="json") for b in (content or [])]
        with self._tx():
            seq = self.conn.execute(
                "UPDATE thread SET msg_seq = msg_seq + 1, updated_at = ? "
                "WHERE id = ? RETURNING msg_seq",
                (now, thread_id),
            ).fetchone()
            if seq is None:
                raise NotFound(f"no thread with id {thread_id}")
            cur = self.conn.execute(
                """INSERT INTO message
                   (thread_id, seq, role, content, model_key, provider, account_key, state,
                    stop_reason, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    thread_id,
                    seq[0],
                    role.value,
                    json.dumps(blocks),
                    model_key,
                    provider,
                    account_key,
                    state.value,
                    stop_reason,
                    now,
                ),
            )
            message_id = int(cur.lastrowid)
        return self.message(message_id)

    def message(self, message_id: int) -> Message:
        row = self.conn.execute("SELECT * FROM message WHERE id = ?", (message_id,)).fetchone()
        if row is None:
            raise NotFound(f"no message with id {message_id}")
        return Message.from_row(row)

    def list_messages(
        self, thread_id: int, after_seq: int = 0, limit: int | None = None
    ) -> list[Message]:
        sql = "SELECT * FROM message WHERE thread_id = ? AND seq > ? ORDER BY seq"
        params: list[Any] = [thread_id, after_seq]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return [Message.from_row(r) for r in self.conn.execute(sql, params).fetchall()]

    def finish_message(
        self,
        message_id: int,
        content: Iterable[ContentBlock],
        state: TurnState = TurnState.COMPLETED,
        stop_reason: str | None = None,
        error: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cost: float = 0.0,
    ) -> Message:
        """Close a streaming turn with what it produced.

        Called on *every* ending, including a failure: a turn that vanishes
        without a row is the one nobody can diagnose. Content is replaced rather
        than merged - the caller accumulated the blocks and holds the whole
        answer, and a partial stream that errored should still keep what arrived.
        """
        blocks = [b.model_dump(mode="json") for b in content]
        cur = self.conn.execute(
            """UPDATE message SET content = ?, state = ?, stop_reason = ?, error = ?,
                   input_tokens = ?, output_tokens = ?, cache_read_tokens = ?, cost = ?
               WHERE id = ?""",
            (
                json.dumps(blocks),
                state.value,
                stop_reason,
                error,
                input_tokens,
                output_tokens,
                cache_read_tokens,
                cost,
                message_id,
            ),
        )
        if cur.rowcount == 0:
            raise NotFound(f"no message with id {message_id}")
        self.conn.commit()
        return self.message(message_id)

    def thread_usage(self, thread_id: int) -> dict[str, Any]:
        """What this conversation has spent. Read by the UI and by the budget
        check before a turn starts."""
        row = self.conn.execute(
            """SELECT COUNT(*) AS turns,
                      COALESCE(SUM(input_tokens), 0)      AS input_tokens,
                      COALESCE(SUM(output_tokens), 0)     AS output_tokens,
                      COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                      COALESCE(SUM(cost), 0.0)            AS cost
               FROM message WHERE thread_id = ?""",
            (thread_id,),
        ).fetchone()
        return dict(row)

    def conversation_insights(self, project_ids: Iterable[int], days: int = 30) -> dict[str, Any]:
        """Aggregate chat and prompt-coach usage without returning prompt text."""
        ids = sorted(set(project_ids))
        end = datetime.now(timezone.utc).date()
        start = end - timedelta(days=days - 1)
        daily = {
            (start + timedelta(days=offset)).isoformat(): {
                "date": (start + timedelta(days=offset)).isoformat(),
                "prompts": 0,
                "coached": 0,
                "flagged": 0,
                "average_score": None,
            }
            for offset in range(days)
        }
        daily_scores: dict[str, list[int]] = {}
        outcomes = {
            "sent_improved": 0,
            "sent_original": 0,
            "skipped": 0,
            "timed_out": 0,
        }
        if not ids:
            return {
                "days": days,
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "summary": {
                    "prompts": 0,
                    "reviewed_prompts": 0,
                    "flagged_prompts": 0,
                    "flagged_share": None,
                    "average_score": None,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost": 0.0,
                    "model_switches": 0,
                    "fallbacks": 0,
                },
                "daily": list(daily.values()),
                "outcomes": outcomes,
                "issues": [],
                "models": [],
                "threads": [],
            }

        placeholders = ",".join("?" for _ in ids)
        scope = tuple(ids)
        date_range = (start.isoformat(), end.isoformat())
        prompts = self.conn.execute(
            f"""SELECT date(m.created_at) AS day, COUNT(*) AS prompts
                FROM message m JOIN thread t ON t.id = m.thread_id
                WHERE t.project_id IN ({placeholders}) AND m.role = 'USER'
                  AND date(m.created_at) BETWEEN ? AND ?
                GROUP BY date(m.created_at)""",
            (*scope, *date_range),
        ).fetchall()
        for row in prompts:
            if row["day"] in daily:
                daily[row["day"]]["prompts"] = int(row["prompts"])

        reviews = self.conn.execute(
            f"""SELECT date(r.created_at) AS day, r.message_id, r.verdict, r.score,
                       r.issues, r.outcome
                FROM prompt_review r JOIN thread t ON t.id = r.thread_id
                WHERE t.project_id IN ({placeholders}) AND date(r.created_at) BETWEEN ? AND ?""",
            (*scope, *date_range),
        ).fetchall()
        issue_counts: dict[str, int] = {}
        reviewed = flagged = 0
        scores: list[int] = []
        for row in reviews:
            outcome = row["outcome"]
            if outcome in outcomes:
                outcomes[outcome] += 1
            linked = row["message_id"] is not None and outcome != "abandoned"
            if linked and row["day"] in daily:
                reviewed += 1
                daily[row["day"]]["coached"] += 1
                if row["verdict"] == "needs_context":
                    flagged += 1
                    daily[row["day"]]["flagged"] += 1
                    for issue in json.loads(row["issues"] or "[]"):
                        if isinstance(issue, str) and issue.strip():
                            issue_counts[issue.strip()] = issue_counts.get(issue.strip(), 0) + 1
                if row["score"] is not None:
                    score = int(row["score"])
                    scores.append(score)
                    daily_scores.setdefault(row["day"], []).append(score)

        for day, item in daily.items():
            day_scores = daily_scores.get(day, [])
            if day_scores:
                item["average_score"] = round(sum(day_scores) / len(day_scores), 1)

        chat_model_rows = self.conn.execute(
            f"""SELECT COALESCE(m.model_key, 'unknown') AS model_key,
                       COALESCE(m.provider, 'unknown') AS provider,
                       COUNT(*) AS turns,
                       COALESCE(SUM(m.input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(m.output_tokens), 0) AS output_tokens,
                       COALESCE(SUM(m.cost), 0.0) AS cost
                FROM message m JOIN thread t ON t.id = m.thread_id
                WHERE t.project_id IN ({placeholders}) AND m.role = 'ASSISTANT'
                  AND date(m.created_at) BETWEEN ? AND ?
                GROUP BY m.model_key, m.provider
                ORDER BY cost DESC, turns DESC""",
            (*scope, *date_range),
        ).fetchall()
        models = [
            {**dict(row), "source": "chat", "cost_unknown_turns": 0}
            for row in chat_model_rows
        ]
        coach_model_rows = self.conn.execute(
            f"""SELECT COALESCE(r.coach_model, 'gemini-cli/unknown') AS model_key,
                       'gemini_cli' AS provider,
                       COUNT(*) AS turns,
                       COALESCE(SUM(r.input_tokens), 0) AS input_tokens,
                       COALESCE(SUM(r.output_tokens), 0) AS output_tokens,
                       SUM(r.cost_usd) AS cost,
                       COUNT(CASE WHEN r.cost_usd IS NULL THEN 1 END) AS cost_unknown_turns
                FROM prompt_review r JOIN thread t ON t.id = r.thread_id
                WHERE t.project_id IN ({placeholders}) AND date(r.created_at) BETWEEN ? AND ?
                  AND (r.input_tokens IS NOT NULL OR r.output_tokens IS NOT NULL OR r.cost_usd IS NOT NULL)
                GROUP BY r.coach_model
                ORDER BY cost DESC, turns DESC""",
            (*scope, *date_range),
        ).fetchall()
        models.extend({**dict(row), "source": "coach"} for row in coach_model_rows)
        models.sort(
            key=lambda row: (
                row["cost"] is None,
                -(float(row["cost"]) if row["cost"] is not None else 0.0),
                row["provider"],
                row["model_key"],
                row["source"],
            )
        )

        switch_rows = self.conn.execute(
            f"""WITH ordered AS (
                    SELECT m.thread_id, m.model_key, m.provider,
                           LAG(m.model_key) OVER (PARTITION BY m.thread_id ORDER BY m.seq) AS previous_model,
                           LAG(m.provider) OVER (PARTITION BY m.thread_id ORDER BY m.seq) AS previous_provider
                    FROM message m JOIN thread t ON t.id = m.thread_id
                    WHERE t.project_id IN ({placeholders}) AND m.role = 'ASSISTANT'
                      AND m.model_key IS NOT NULL AND date(m.created_at) BETWEEN ? AND ?
                )
                SELECT thread_id, COUNT(*) AS switches
                FROM ordered
                WHERE previous_model IS NOT NULL
                  AND (model_key != previous_model OR COALESCE(provider, '') != COALESCE(previous_provider, ''))
                GROUP BY thread_id""",
            (*scope, *date_range),
        ).fetchall()
        switches = {int(row["thread_id"]): int(row["switches"]) for row in switch_rows}

        fallback_rows = self.conn.execute(
            f"""SELECT m.thread_id, COUNT(*) AS fallbacks
                FROM message m JOIN thread t ON t.id = m.thread_id
                WHERE t.project_id IN ({placeholders}) AND m.role = 'SYSTEM'
                  AND m.stop_reason = 'quota_fallback' AND date(m.created_at) BETWEEN ? AND ?
                GROUP BY m.thread_id""",
            (*scope, *date_range),
        ).fetchall()
        fallbacks = {int(row["thread_id"]): int(row["fallbacks"]) for row in fallback_rows}
        active_threads = set(switches) | set(fallbacks)
        thread_rows = []
        if active_threads:
            thread_marks = ",".join("?" for _ in active_threads)
            thread_rows = self.conn.execute(
                f"""SELECT t.id, p.name AS project, t.ref, t.title
                    FROM thread t JOIN project p ON p.id = t.project_id
                    WHERE t.id IN ({thread_marks})
                    ORDER BY p.name, t.updated_at DESC, t.ref""",
                tuple(sorted(active_threads)),
            ).fetchall()

        input_tokens = sum(int(row["input_tokens"]) for row in models if row["source"] == "chat")
        output_tokens = sum(int(row["output_tokens"]) for row in models if row["source"] == "chat")
        cost = sum(float(row["cost"]) for row in models if row["source"] == "chat")
        total_switches = sum(switches.values())
        total_fallbacks = sum(fallbacks.values())
        return {
            "days": days,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "summary": {
                "prompts": sum(item["prompts"] for item in daily.values()),
                "reviewed_prompts": reviewed,
                "flagged_prompts": flagged,
                "flagged_share": round(flagged / reviewed * 100, 1) if reviewed else None,
                "average_score": round(sum(scores) / len(scores), 1) if scores else None,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost": round(cost, 6),
                "model_switches": total_switches,
                "fallbacks": total_fallbacks,
            },
            "daily": list(daily.values()),
            "outcomes": outcomes,
            "issues": [
                {"issue": issue, "count": count}
                for issue, count in sorted(issue_counts.items(), key=lambda item: (-item[1], item[0]))[:10]
            ],
            "models": models,
            "threads": [
                {
                    "project": row["project"],
                    "ref": row["ref"],
                    "title": row["title"],
                    "model_switches": switches.get(int(row["id"]), 0),
                    "fallbacks": fallbacks.get(int(row["id"]), 0),
                }
                for row in thread_rows
            ],
        }

    # ---- thread context ---------------------------------------------------

    def add_thread_context(
        self,
        thread_id: int,
        kind: ContextKind,
        path: str,
        label: str = "",
        note: str = "",
    ) -> ThreadContext:
        self.conn.execute(
            """INSERT INTO thread_context (thread_id, kind, path, label, note, created_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT (thread_id, path)
               DO UPDATE SET kind = excluded.kind, label = excluded.label,
                             note = excluded.note""",
            (thread_id, kind.value, path, label, note, utcnow()),
        )
        row = self.conn.execute(
            "SELECT * FROM thread_context WHERE thread_id = ? AND path = ?",
            (thread_id, path),
        ).fetchone()
        self.conn.commit()
        return ThreadContext.from_row(row)

    def list_thread_context(self, thread_id: int) -> list[ThreadContext]:
        rows = self.conn.execute(
            "SELECT * FROM thread_context WHERE thread_id = ? ORDER BY kind, path",
            (thread_id,),
        ).fetchall()
        return [ThreadContext.from_row(r) for r in rows]

    def remove_thread_context(self, thread_id: int, path: str) -> bool:
        cur = self.conn.execute(
            "DELETE FROM thread_context WHERE thread_id = ? AND path = ?",
            (thread_id, path),
        )
        self.conn.commit()
        return cur.rowcount > 0

    # ---- thread scope -----------------------------------------------------

    def grant_thread_scope(
        self,
        thread_id: int,
        path_glob: str,
        mode: ScopeMode = ScopeMode.WRITE,
        granted_by: str = "",
    ) -> ThreadFile:
        """Widen what a conversation may write.

        Separate from attaching context on purpose: showing a model a file and
        letting it change that file are different acts, and collapsing them would
        make "@ Context" quietly mean "and you may edit this".
        """
        self.conn.execute(
            """INSERT INTO thread_file (thread_id, path_glob, mode, granted_by, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (thread_id, path_glob, mode)
               DO UPDATE SET granted_by = excluded.granted_by""",
            (thread_id, path_glob, mode.value, granted_by, utcnow()),
        )
        row = self.conn.execute(
            "SELECT * FROM thread_file WHERE thread_id = ? AND path_glob = ? AND mode = ?",
            (thread_id, path_glob, mode.value),
        ).fetchone()
        self.conn.commit()
        return ThreadFile.from_row(row)

    def list_thread_scope(self, thread_id: int) -> list[ThreadFile]:
        rows = self.conn.execute(
            "SELECT * FROM thread_file WHERE thread_id = ? ORDER BY mode, path_glob",
            (thread_id,),
        ).fetchall()
        return [ThreadFile.from_row(r) for r in rows]

    def revoke_thread_scope(
        self, thread_id: int, path_glob: str, mode: ScopeMode = ScopeMode.WRITE
    ) -> bool:
        cur = self.conn.execute(
            "DELETE FROM thread_file WHERE thread_id = ? AND path_glob = ? AND mode = ?",
            (thread_id, path_glob, mode.value),
        )
        self.conn.commit()
        return cur.rowcount > 0

    # ---- settings ---------------------------------------------------------

    def set_setting(self, key: str, value: Any) -> None:
        self.conn.execute(
            """INSERT INTO setting (key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value,
               updated_at = excluded.updated_at""",
            (key, json.dumps(value), utcnow()),
        )

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    # ---- internals --------------------------------------------------------

    def _tx(self) -> sqlite3.Connection:
        """Explicit transaction; the connection runs in autocommit otherwise."""
        return _Transaction(self.conn)


class _Transaction:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._owns = False

    def __enter__(self) -> sqlite3.Connection:
        if not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
            self._owns = True
        return self.conn

    def __exit__(self, exc_type: object, *rest: object) -> None:
        if not self._owns:
            return
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
