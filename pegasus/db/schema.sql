-- PEGASUS orchestration state (README section 17).
--
-- Git is the source of truth for code; this database is the source of truth for
-- work. Nothing here duplicates what Git can answer - commits and diffs are
-- referenced by sha, never copied.
--
-- The load-bearing split is task vs run (section 17.1): a task is the durable unit
-- of work and survives every agent; a run is one attempt by one agent. Handoff is
-- then "start run N+1 from run N's checkpoint" and needs no other machinery.

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------------
-- Project and its discovered environment
-- ---------------------------------------------------------------------------

CREATE TABLE project (
    id                  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,
    repo_path           TEXT NOT NULL UNIQUE,      -- absolute path to the target Git repo
    default_branch      TEXT NOT NULL,
    stack               TEXT NOT NULL DEFAULT '{}',-- JSON: detected languages/managers
    provision_profile   TEXT NOT NULL DEFAULT '{}',-- JSON: what a fresh worktree needs
    task_seq            INTEGER NOT NULL DEFAULT 0,-- allocator for T-001 style refs
    thread_seq          INTEGER NOT NULL DEFAULT 0,-- allocator for C-001 style refs (v5)
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    hidden_at           TEXT                       -- put out of sight by a person (v13); never deleted
);

-- The only commands the verification runner is ever allowed to invoke
-- (section 11.6, "command discovery"). Auto-detected at init, overridable.
CREATE TABLE verification_command (
    id                  INTEGER PRIMARY KEY,
    project_id          INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    kind                TEXT NOT NULL,             -- CheckKind
    command             TEXT NOT NULL,
    working_dir         TEXT,
    timeout_seconds     INTEGER NOT NULL DEFAULT 1800,
    source              TEXT NOT NULL,             -- CommandSource
    enabled             INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL,
    UNIQUE (project_id, kind, command)
);

-- ---------------------------------------------------------------------------
-- Providers and agents
-- ---------------------------------------------------------------------------

-- Concurrency is capped per provider account, not globally (section 10.2):
-- parallelism spends the same quota that continuity is meant to protect.
CREATE TABLE provider (
    id                  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL,             -- 'anthropic', 'google', ...
    account_label       TEXT NOT NULL DEFAULT 'default',
    max_concurrent      INTEGER NOT NULL DEFAULT 1,
    daily_token_budget  INTEGER,
    daily_cost_budget   REAL,
    reports_usage       INTEGER NOT NULL DEFAULT 0,-- 1 if usage numbers are trustworthy
    created_at          TEXT NOT NULL,
    UNIQUE (name, account_label)
);

CREATE TABLE agent (
    id                  INTEGER PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,      -- 'claude', 'antigravity', ...
    adapter             TEXT NOT NULL,             -- adapter class key
    provider_id         INTEGER NOT NULL REFERENCES provider(id) ON DELETE CASCADE,
    version             TEXT,
    -- Capability discovery, not hardcoded flags (Risk 10). Records which exit
    -- conditions this CLI version can actually be made to distinguish, and how
    -- file scope is enforced at its tool boundary.
    capabilities        TEXT NOT NULL DEFAULT '{}',
    enabled             INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Tasks
-- ---------------------------------------------------------------------------

CREATE TABLE task (
    id                  INTEGER PRIMARY KEY,
    project_id          INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    ref                 TEXT NOT NULL,             -- 'T-001', stable and human-facing
    title               TEXT NOT NULL,
    objective           TEXT NOT NULL DEFAULT '',  -- what done looks like, for the context packet
    state               TEXT NOT NULL,             -- TaskState
    risk_tier           TEXT NOT NULL DEFAULT 'LOW',
    branch              TEXT,                      -- task branch name once created
    base_commit         TEXT,                      -- sha the task branched from
    -- Budgets are enforcement, not tracking (section 18.1). NULL means "inherit
    -- the project default"; 0 is a real value meaning "not allowed".
    max_wall_seconds    INTEGER,
    max_retries         INTEGER NOT NULL DEFAULT 2,
    max_tokens          INTEGER,
    max_cost            REAL,
    attempt_count       INTEGER NOT NULL DEFAULT 0,
    -- A deliberate stop asked for by a person, durable so it survives the thing
    -- that has to act on it. Held on the task rather than the run for two
    -- reasons: a task is ASSIGNED before its run row exists, so a run-scoped
    -- flag would lose a pause asked for in that window; and one field for both
    -- intents is what makes a pause and a cancel racing resolve to one outcome
    -- instead of both. Cleared when the stop completes, or when resume
    -- supersedes it. NULL means nothing was asked for.
    stop_requested      TEXT,                      -- StopIntent | NULL
    stop_requested_by   TEXT,
    stop_requested_at   TEXT,
    -- The conversation this task came out of, when it did (schema v12): a task
    -- a chat spawned, or working-tree changes a person adopted from one. SET NULL
    -- rather than CASCADE because the task outlives the thread - deleting a
    -- conversation must never delete work that was merged from it.
    origin_thread_id    INTEGER REFERENCES thread(id) ON DELETE SET NULL,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (project_id, ref)
);

CREATE INDEX idx_task_state ON task(project_id, state);

-- Dependencies and file conflicts are edges in one graph (section 9.2), and the
-- graph is mutable (section 9.1) - edges are added as work reveals them.
CREATE TABLE task_edge (
    id                  INTEGER PRIMARY KEY,
    from_task_id        INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    to_task_id          INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    kind                TEXT NOT NULL,             -- EdgeKind
    reason              TEXT,
    created_at          TEXT NOT NULL,
    UNIQUE (from_task_id, to_task_id, kind),
    CHECK (from_task_id != to_task_id)
);

CREATE INDEX idx_edge_to ON task_edge(to_task_id, kind);

-- Predicted file scope. A prediction, so it is enforced at the tool boundary and
-- a denial is a signal that the decomposition was wrong (section 10.1).
CREATE TABLE task_file (
    id                  INTEGER PRIMARY KEY,
    task_id             INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    path_glob           TEXT NOT NULL,
    mode                TEXT NOT NULL,             -- ScopeMode
    predicted           INTEGER NOT NULL DEFAULT 1,-- 0 once observed in a real edit
    created_at          TEXT NOT NULL,
    UNIQUE (task_id, path_glob, mode)
);

-- What the *person* attached when they asked for the work (schema v4).
--
-- Distinct from `task_file` on purpose. `task_file` is a *prediction of what the
-- task will touch*, enforced at the tool boundary; this table is a record of what
-- the requester pointed at, which is a different fact with a different author and
-- a different lifetime. Merging them would make "what did I attach?" unanswerable
-- the moment scope was widened by a planner, and would make a requirements PDF
-- indistinguishable from a source directory the task may edit.
--
-- Attaching an in-repo item also adds a READ scope row, so the declared scope and
-- the attached context agree; that is done in `pegasus/context.py`, in one place,
-- rather than by a trigger nobody can see from Python.
CREATE TABLE task_context (
    id                  INTEGER PRIMARY KEY,
    task_id             INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    kind                TEXT NOT NULL,             -- ContextKind
    -- Repo-relative POSIX path for anything inside the project, an absolute path
    -- for a document that lives outside it. Stored as given so the UI can show
    -- the user the same string they picked.
    path                TEXT NOT NULL,
    label               TEXT NOT NULL DEFAULT '',
    note                TEXT NOT NULL DEFAULT '',  -- why the requester attached it
    created_at          TEXT NOT NULL,
    UNIQUE (task_id, path)
);

CREATE INDEX idx_task_context ON task_context(task_id);

-- ---------------------------------------------------------------------------
-- Workspaces
-- ---------------------------------------------------------------------------

-- A worktree shares .git but not node_modules, venvs, caches or .env, so
-- provisioning cost is the real cap on concurrency (section 11.1). Worktrees
-- outlive their task's merge so failures stay inspectable (section 11.3).
CREATE TABLE workspace (
    id                  INTEGER PRIMARY KEY,
    project_id          INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    task_id             INTEGER REFERENCES task(id) ON DELETE SET NULL,
    path                TEXT NOT NULL UNIQUE,
    branch              TEXT,
    state               TEXT NOT NULL,             -- WorkspaceState
    provisioned_at      TEXT,
    provision_seconds   REAL,                      -- measured, feeds the concurrency cap
    disk_bytes          INTEGER,
    last_used_at        TEXT,
    created_at          TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Runs: one attempt by one agent
-- ---------------------------------------------------------------------------

CREATE TABLE run (
    id                  INTEGER PRIMARY KEY,
    task_id             INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    agent_id            INTEGER NOT NULL REFERENCES agent(id),
    workspace_id        INTEGER REFERENCES workspace(id) ON DELETE SET NULL,
    attempt             INTEGER NOT NULL,          -- 1-based; N+1 resumes N's checkpoint
    resumed_from        INTEGER REFERENCES checkpoint(id),
    state               TEXT NOT NULL,             -- RunState
    pid                 INTEGER,                   -- required for startup reconciliation
    heartbeat_at        TEXT,                      -- ditto; liveness is unknowable without it
    started_at          TEXT NOT NULL,
    ended_at            TEXT,
    exit_class          TEXT,                      -- ExitClass, normalized across adapters
    exit_detail         TEXT,                      -- raw signal the adapter classified from
    -- The tail of what the agent actually said, bounded (schema v3). `exit_detail`
    -- is the adapter's *classification*; when that classification turns out to be
    -- wrong there was previously nothing left to check it against, which is why
    -- five historical failures could never be explained. Truncated deliberately:
    -- an unbounded transcript in a row read by the dashboard is its own problem.
    result_tail         TEXT,
    -- The agent's final answer as Markdown (schema v9). For a report or review
    -- task this *is* the deliverable; `result_tail` is diagnostic evidence.
    output              TEXT,
    input_tokens       INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    cost                REAL NOT NULL DEFAULT 0.0,
    UNIQUE (task_id, attempt)
);

CREATE INDEX idx_run_live ON run(state, heartbeat_at);

-- The continuously captured log a checkpoint folds over (section 19.1). Captured
-- as it happens; a summary requested from a dying agent has already lost the why.
CREATE TABLE event (
    id                  INTEGER PRIMARY KEY,
    run_id              INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    seq                 INTEGER NOT NULL,
    ts                  TEXT NOT NULL,
    kind                TEXT NOT NULL,             -- EventKind
    payload             TEXT NOT NULL DEFAULT '{}',
    UNIQUE (run_id, seq)
);

CREATE INDEX idx_event_kind ON event(run_id, kind);

-- ---------------------------------------------------------------------------
-- Checkpoints and handoff
-- ---------------------------------------------------------------------------

-- A fold over event[from_seq..to_seq]. Deliberately excludes conversation history
-- and the full repository (section 19).
CREATE TABLE checkpoint (
    id                  INTEGER PRIMARY KEY,
    task_id             INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    run_id              INTEGER NOT NULL REFERENCES run(id) ON DELETE CASCADE,
    from_seq            INTEGER NOT NULL,
    to_seq              INTEGER NOT NULL,
    phase               TEXT,                      -- where in the task the work stopped
    summary             TEXT NOT NULL DEFAULT '',
    done                TEXT NOT NULL DEFAULT '[]',
    undone              TEXT NOT NULL DEFAULT '[]',
    files_changed       TEXT NOT NULL DEFAULT '[]',
    blockers            TEXT NOT NULL DEFAULT '[]',
    git_state           TEXT NOT NULL DEFAULT '{}',-- branch, head sha, dirty, ahead/behind
    test_state          TEXT NOT NULL DEFAULT '{}',
    memory_refs         TEXT NOT NULL DEFAULT '[]',
    created_at          TEXT NOT NULL
);

CREATE INDEX idx_checkpoint_task ON checkpoint(task_id, created_at);

-- The durable "why" behind a change. Survives its run so the next agent does not
-- re-litigate it.
CREATE TABLE decision (
    id                  INTEGER PRIMARY KEY,
    task_id             INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    run_id              INTEGER REFERENCES run(id) ON DELETE SET NULL,
    statement           TEXT NOT NULL,
    rationale           TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Verification
-- ---------------------------------------------------------------------------

-- Captured before agents modify anything, and again at each task's branch point.
-- A task is judged on newly failing tests, never on absolute green (section 11.6).
CREATE TABLE baseline (
    id                  INTEGER PRIMARY KEY,
    project_id          INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    commit_sha          TEXT NOT NULL,
    captured_at         TEXT NOT NULL,
    duration_seconds    REAL,
    failing             TEXT NOT NULL DEFAULT '[]',-- known-red test ids at this commit
    totals              TEXT NOT NULL DEFAULT '{}',
    UNIQUE (project_id, commit_sha)
);

CREATE TABLE verification (
    id                  INTEGER PRIMARY KEY,
    task_id             INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    run_id              INTEGER REFERENCES run(id) ON DELETE SET NULL,
    baseline_id         INTEGER REFERENCES baseline(id),
    kind                TEXT NOT NULL,             -- VerificationKind: task vs integration gate
    commit_sha          TEXT,
    passed              INTEGER,
    newly_failing       TEXT NOT NULL DEFAULT '[]',-- the only thing that blames this task
    still_failing       TEXT NOT NULL DEFAULT '[]',-- red before, red now: not this task's fault
    newly_passing       TEXT NOT NULL DEFAULT '[]',
    flaky               TEXT NOT NULL DEFAULT '[]',-- failed here, also fails on base commit
    duration_seconds    REAL,
    detail              TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL
);

CREATE INDEX idx_verification_task ON verification(task_id, kind);

CREATE TABLE review (
    id                  INTEGER PRIMARY KEY,
    task_id             INTEGER NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    risk_tier           TEXT NOT NULL,
    required_human      INTEGER NOT NULL DEFAULT 0,
    approved_by         TEXT,
    approved_at         TEXT,
    notes               TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Memory: separate store from task state (Decision 3)
-- ---------------------------------------------------------------------------

-- Stores only what cannot be re-derived from the repository (Decision 16). Carries
-- provenance and confidence, and loses to current code when they disagree (Risk 7).
CREATE TABLE memory (
    id                  INTEGER PRIMARY KEY,
    project_id          INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    kind                TEXT NOT NULL,             -- MemoryKind
    statement           TEXT NOT NULL,
    detail              TEXT NOT NULL DEFAULT '',
    confidence          REAL NOT NULL DEFAULT 0.5,
    source_task_id      INTEGER REFERENCES task(id) ON DELETE SET NULL,
    source_run_id       INTEGER REFERENCES run(id) ON DELETE SET NULL,
    source_commit       TEXT,
    source_paths        TEXT NOT NULL DEFAULT '[]',
    invalidated_at      TEXT,                      -- set on major change or REOPENED task
    invalidated_reason  TEXT,
    -- Who vouched for this, and when (schema v8). NULL means *proposed*: a model
    -- suggested it during a conversation and no person has agreed yet.
    --
    -- Section 12.2 forbids an agent mid-run writing facts about its own work,
    -- because a confident wrong entry poisons every future context packet. It
    -- does not forbid memory *originating* in a conversation - a person stating
    -- something durable there is the same act as `pegasus memory add`. This column
    -- is what separates the two: a proposal is stored, shown and revocable, and
    -- is never retrieved into a context packet until somebody confirms it.
    confirmed_at        TEXT,
    confirmed_by        TEXT,
    proposed_by         TEXT,                      -- thread ref, when a chat suggested it
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX idx_memory_live ON memory(project_id, invalidated_at);

-- Graph edges over memory. Starts as plain rows; a vector/graph backend can be
-- added later without changing what is stored.
CREATE TABLE memory_edge (
    id                  INTEGER PRIMARY KEY,
    from_memory_id      INTEGER NOT NULL REFERENCES memory(id) ON DELETE CASCADE,
    to_memory_id        INTEGER NOT NULL REFERENCES memory(id) ON DELETE CASCADE,
    relation            TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    UNIQUE (from_memory_id, to_memory_id, relation),
    CHECK (from_memory_id != to_memory_id)
);

-- Full-text search over memory statements. Hybrid/vector search comes later.
CREATE VIRTUAL TABLE memory_fts USING fts5(
    statement,
    detail,
    content='memory',
    content_rowid='id'
);

CREATE TRIGGER memory_fts_insert AFTER INSERT ON memory BEGIN
    INSERT INTO memory_fts(rowid, statement, detail) VALUES (new.id, new.statement, new.detail);
END;

CREATE TRIGGER memory_fts_delete AFTER DELETE ON memory BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, statement, detail)
    VALUES ('delete', old.id, old.statement, old.detail);
END;

CREATE TRIGGER memory_fts_update AFTER UPDATE ON memory BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, statement, detail)
    VALUES ('delete', old.id, old.statement, old.detail);
    INSERT INTO memory_fts(rowid, statement, detail) VALUES (new.id, new.statement, new.detail);
END;

-- ---------------------------------------------------------------------------
-- Conversation (schema v5)
--
-- The interactive counterpart to task/run, and the same principle one layer up:
-- a task survives its agent because the checkpoint is PEGASUS's, and a thread
-- survives its *model* because the messages are PEGASUS's. Neither continuity
-- mechanism is a vendor's, which is what makes both portable.
--
-- Deliberately NOT built on run/event. A run is one supervised attempt by one
-- agent process with a heartbeat, a workspace and an exit classification; a
-- turn is a request/response against an HTTP API. Reusing `run` for turns would
-- put rows with no pid and no heartbeat into the table reconciliation scans for
-- abandoned processes, and every liveness query would need to learn about a
-- second kind of row that can never be stale.
-- ---------------------------------------------------------------------------

-- The provider-neutral model registry. Separate from `agent` because they are
-- different things that were previously conflated: an `agent` is a *CLI runtime*
-- (a binary, its flags, its hook dialect), a `model` is something you send
-- messages to. Claude Code the CLI and claude-opus-5 the model are not the same
-- object and do not have the same lifetime.
CREATE TABLE model (
    id                  INTEGER PRIMARY KEY,
    -- The wire identifier, e.g. 'claude-opus-5'. Unique across providers because
    -- it is what the UI selects by and what a message records; two providers
    -- serving the same name would make a stored message ambiguous.
    key                 TEXT NOT NULL UNIQUE,
    provider_id         INTEGER NOT NULL REFERENCES provider(id) ON DELETE CASCADE,
    display_name        TEXT NOT NULL,
    context_window      INTEGER,
    max_output          INTEGER,
    input_price         REAL,                      -- USD per 1M input tokens
    output_price        REAL,                      -- USD per 1M output tokens
    -- JSON: tools / vision / reasoning / streaming. Capabilities are data, not
    -- branches in the UI - the frontend asks the backend what a model can do
    -- rather than carrying a hardcoded list that drifts on every release.
    capabilities        TEXT NOT NULL DEFAULT '{}',
    source              TEXT NOT NULL DEFAULT 'BUILTIN',  -- ModelSource
    enabled             INTEGER NOT NULL DEFAULT 1,
    sort_order          INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX idx_model_provider ON model(provider_id, enabled);

CREATE TABLE thread (
    id                  INTEGER PRIMARY KEY,
    project_id          INTEGER NOT NULL REFERENCES project(id) ON DELETE CASCADE,
    ref                 TEXT NOT NULL,             -- 'C-001', stable and human-facing
    title               TEXT NOT NULL DEFAULT '',
    -- The model the NEXT turn will use. Held on the thread rather than passed
    -- per request so a reload, a second tab and a reconnect all agree on what is
    -- selected; each message separately records what actually answered it.
    model_key           TEXT,
    -- Optional: a thread that edits code borrows a worktree the same way a task
    -- does. NULL for a read-only conversation, which is most of them.
    workspace_id        INTEGER REFERENCES workspace(id) ON DELETE SET NULL,
    msg_seq             INTEGER NOT NULL DEFAULT 0,-- allocator for message.seq
    -- A runtime provider's own session id (schema v7), e.g. Claude Code's.
    -- Implementation metadata and never the source of truth: the messages are.
    -- It exists so a turn continuing on the *same* runtime need not re-send the
    -- whole conversation, and it is ignored the moment the model changes -
    -- at which point PEGASUS's stored history is what carries the thread across.
    provider_session    TEXT,
    -- The AI account this chat answers as (schema v15, phase 3.5c). NULL means
    -- the tier's default. Only consulted while the chat's model belongs to the
    -- account's provider; the tier seal still decides whether it may answer.
    account_key         TEXT,
    archived_at         TEXT,
    pinned_at           TEXT,                      -- schema v16
    title_source        TEXT NOT NULL DEFAULT '',  -- '' | first | model | user (v16)
    -- The automatic prompt coach in this chat (v17): '' follows the global
    -- setting, 'off' turns the automatic coach off here. The button still works.
    coach               TEXT NOT NULL DEFAULT '',
    -- Automatic fallback on a usage limit (v18, plan phase 7): '' off, 'on' on.
    -- Switches *models*, never accounts. `fallback_model` is this chat's own
    -- choice; NULL follows the `fallback_from_*` setting for the failing vendor.
    fallback            TEXT NOT NULL DEFAULT '',
    fallback_model      TEXT,
    -- How edits are decided in this chat (v19, plan phase 6): 'ask' (inside the
    -- grants they go ahead, anything else pauses for the person), 'auto' (inside
    -- the grants they go ahead, anything else is refused) or 'plan' (no edit to
    -- the repository; the model answers with a plan). Chats created before v19
    -- keep 'auto', which is how they behaved; new chats start on 'ask'.
    permission_mode     TEXT NOT NULL DEFAULT 'auto',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (project_id, ref)
);

CREATE INDEX idx_thread_live ON thread(project_id, archived_at, updated_at);

-- A tool call held for the person's answer (schema v19, plan phase 6).
--
-- Written by `pegasus scope hook` when a chat in Ask mode reaches for an edit
-- or a command its grants do not cover, and read back by the same hook until
-- somebody decides. The hook is a separate process with no line to the page,
-- so the database is the meeting point: the chat socket shows a pending row,
-- the answer endpoint decides it, the hook sees the decision on its next poll.
-- `decision` is once | path | deny | timeout | stopped; 'path' also wrote a
-- grant, which is a row in `thread_file` with the person's name on it.
CREATE TABLE permission_request (
    id                  INTEGER PRIMARY KEY,
    thread_id           INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
    tool                TEXT NOT NULL DEFAULT '',
    kind                TEXT NOT NULL,             -- path | command
    target              TEXT NOT NULL,             -- repo-relative path, or the command
    reason              TEXT NOT NULL DEFAULT '',  -- why the grants do not cover it
    suggested_glob      TEXT,                      -- what "Allow this path" would grant
    status              TEXT NOT NULL DEFAULT 'pending',  -- pending | allowed | denied
    decision            TEXT,
    decided_by          TEXT,
    created_at          TEXT NOT NULL,
    decided_at          TEXT
);

CREATE INDEX idx_permission_request_thread ON permission_request(thread_id, status, id);

-- One review of a draft by the Gemini prompt coach (schema v17, plan phase 4).
--
-- Not a message: the coach's questions and the person's answers never enter the
-- transcript, and Claude receives only the prompt that was finally sent. This
-- row is what links the two, and what the personal Insights screen reads.
-- `account_key` and `tier` are the Gemini login that read the draft; the row
-- lives in the tier's own database, so the column is a record, not a filter.
CREATE TABLE prompt_review (
    id                  INTEGER PRIMARY KEY,
    thread_id           INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
    -- The message actually sent; NULL until then (and for ever, if abandoned).
    message_id          INTEGER REFERENCES message(id) ON DELETE SET NULL,
    account_key         TEXT,
    tier                TEXT NOT NULL,
    trigger             TEXT NOT NULL,             -- auto | manual
    original            TEXT NOT NULL,
    final               TEXT,
    -- pending | clear | needs_context | timed_out | error
    verdict             TEXT NOT NULL DEFAULT 'pending',
    score               INTEGER,
    issues              TEXT NOT NULL DEFAULT '[]',
    questions           TEXT NOT NULL DEFAULT '[]',
    answers             TEXT NOT NULL DEFAULT '{}',
    coach_model         TEXT,
    latency_ms          INTEGER,
    input_tokens        INTEGER,
    output_tokens       INTEGER,
    cost_usd            REAL,                      -- agy reports none; NULL, never 0
    -- NULL while undecided | sent_improved | sent_original | skipped | timed_out | abandoned
    outcome             TEXT,
    error               TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX idx_prompt_review_thread ON prompt_review(thread_id, id);

-- One turn in a conversation, in PEGASUS's normalized block format.
--
-- `model_key` and `provider` are denormalized strings with no foreign key, for
-- the same reason `log` carries `task_ref`: history must outlive the registry
-- row that described it. Disabling or deleting a model must never rewrite what
-- a past conversation says answered it.
CREATE TABLE message (
    id                  INTEGER PRIMARY KEY,
    thread_id           INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
    seq                 INTEGER NOT NULL,
    role                TEXT NOT NULL,             -- MessageRole
    content             TEXT NOT NULL DEFAULT '[]',-- JSON: normalized ContentBlock[]
    model_key           TEXT,                      -- NULL for USER and SYSTEM
    provider            TEXT,
    -- The AI account that answered (schema v14, docs/PLAN-ACCOUNTS-AND-TIERS.md
    -- guardrail 5). Plain string, no foreign key: accounts live in a registry
    -- file, and history outlives a removed one.
    account_key         TEXT,
    state               TEXT NOT NULL DEFAULT 'COMPLETED',  -- TurnState
    stop_reason         TEXT,
    error               TEXT,
    input_tokens        INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    -- Tracked separately because a model switch makes it collapse to zero: the
    -- prompt cache is per-model, so every switch pays a cold cache. Recording it
    -- is what lets the UI say that out loud instead of leaving it to the bill.
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
    cost                REAL NOT NULL DEFAULT 0.0,
    created_at          TEXT NOT NULL,
    UNIQUE (thread_id, seq)
);

CREATE INDEX idx_message_thread ON message(thread_id, seq);

-- Each runtime provider's own native session for a thread (schema v11).
--
-- One row per (thread, provider), which is what lets a thread hold a Claude Code
-- session *and* a Gemini CLI session at once: switching away no longer
-- overwrites the other's id, as the single `thread.provider_session` column did.
-- Still implementation metadata - the messages are the conversation.
--
-- `last_seen_message_seq` is how far into PEGASUS's transcript this native
-- session has been brought. Resuming sends only what came after it (the turns
-- another model answered in between), never the whole thread again.
-- `context_digest` is the context packet it last received, so an unchanged
-- packet is not re-sent every turn.
CREATE TABLE thread_provider_session (
    id                      INTEGER PRIMARY KEY,
    thread_id               INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
    provider                TEXT NOT NULL,
    -- Whose login the native session lives in (schema v15). A Claude session id
    -- exists only inside one account's folder, so it can be resumed only by
    -- that account. '' (never NULL, which UNIQUE treats as all-distinct) for a
    -- provider with no account. 'legacy-shared-login' marks sessions made under
    -- the shared ~/.claude login before 3.5a: no account matches it, so they
    -- are never resumed and the next turn starts fresh with a full catch-up.
    account_key             TEXT NOT NULL DEFAULT '',
    provider_session_id     TEXT,
    last_seen_message_seq   INTEGER NOT NULL DEFAULT 0,
    context_digest          TEXT,
    last_used_at            TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    UNIQUE (thread_id, provider, account_key)
);

-- What the person attached to the conversation. Same three kinds and same
-- meaning as `task_context`, kept as its own table rather than given a nullable
-- task_id/thread_id pair: a row that must have exactly one of two parents is a
-- constraint SQLite cannot state, and every query would carry the disambiguation.
CREATE TABLE thread_context (
    id                  INTEGER PRIMARY KEY,
    thread_id           INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
    kind                TEXT NOT NULL,             -- ContextKind
    path                TEXT NOT NULL,
    label               TEXT NOT NULL DEFAULT '',
    note                TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    UNIQUE (thread_id, path)
);

CREATE INDEX idx_thread_context ON thread_context(thread_id);

-- What a conversation may write (schema v6).
--
-- The thread-scoped twin of `task_file`, and kept apart from `thread_context`
-- for the reason `task_file` and `task_context` are kept apart: attaching a file
-- so a model can read it is not the same act as granting permission to change
-- it. Merging them would make "@ Context" silently mean "and you may edit this",
-- which is the one inference a person should never have to discover by finding
-- their file rewritten.
--
-- A thread with no WRITE rows can read and cannot write. That is the same floor
-- an unscoped task has, and for the same reason: defaulting to allowed would
-- make every conversation a repo-wide writer. Reads stay open by default, since
-- a model must read surrounding code to say anything useful and a read cannot
-- collide.
CREATE TABLE thread_file (
    id                  INTEGER PRIMARY KEY,
    thread_id           INTEGER NOT NULL REFERENCES thread(id) ON DELETE CASCADE,
    path_glob           TEXT NOT NULL,
    mode                TEXT NOT NULL,             -- ScopeMode
    granted_by          TEXT NOT NULL DEFAULT '',  -- who widened it, for the record
    created_at          TEXT NOT NULL,
    UNIQUE (thread_id, path_glob, mode)
);

CREATE INDEX idx_thread_file ON thread_file(thread_id);

-- ---------------------------------------------------------------------------
-- Settings: machine-level knobs the scheduler reads (concurrency inputs)
-- ---------------------------------------------------------------------------

CREATE TABLE setting (
    key                 TEXT PRIMARY KEY,
    value               TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Diagnostic log (schema v3)
--
-- Deliberately NOT the event table. The two answer different questions and are
-- read by different people:
--
--     event  "what happened to this task?"      product history, durable,
--                                               folded into checkpoints, shown
--                                               to users as Activity
--     log    "why did the system behave that    operational diagnostics, bounded,
--             way, and where did it fail?"      prunable, shown to an operator
--
-- Merging them would make one of the two wrong: a checkpoint must not fold
-- retry noise, and an operator chasing a launch failure must not be limited to
-- the events a *successful* run happens to record. A run that dies before its
-- first event still logs why.
--
-- Every column here is a filter an operator actually needs, which is what keeps
-- this queryable rather than a text file with SQL around it. Free-form context
-- goes in `fields` as JSON and is never indexed.
CREATE TABLE log (
    id                  INTEGER PRIMARY KEY,
    ts                  TEXT NOT NULL,
    level               TEXT NOT NULL,             -- DEBUG|INFO|WARNING|ERROR|CRITICAL
    event               TEXT NOT NULL,             -- stable machine name, e.g. RUN_STARTED
    component           TEXT NOT NULL,             -- runner|scheduler|api|scope|verify|...
    message             TEXT NOT NULL DEFAULT '',
    project_id          INTEGER,                   -- no FK: a log outlives what it describes
    task_id             INTEGER,
    task_ref            TEXT,                      -- denormalized: the operator filters on this
    -- Same promotion as task_ref, for the same reason (schema v6). A conversation
    -- denial left in unindexed `fields` is a record the Logs view cannot find,
    -- which is the bug that already shipped once for tasks.
    thread_ref          TEXT,
    run_id              INTEGER,
    agent               TEXT,
    duration_ms         INTEGER,
    fields              TEXT NOT NULL DEFAULT '{}' -- JSON, bounded, redacted
);

-- The three shapes every Logs query takes: newest-first overall, one run's
-- story, and one task's story.
CREATE INDEX idx_log_recent ON log(id DESC);
CREATE INDEX idx_log_run ON log(run_id, id);
CREATE INDEX idx_log_task ON log(task_id, id);
