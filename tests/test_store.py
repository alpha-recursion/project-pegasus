from __future__ import annotations

import pytest

from pegasus.db.store import SCHEMA_VERSION, AgentHasRunHistory, NotFound, Store
from pegasus.enums import (
    CheckKind,
    CommandSource,
    EdgeKind,
    EventKind,
    ExitClass,
    ModelSource,
    RunState,
    ScopeMode,
    TaskState,
)
from pegasus.lifecycle import IllegalTransition


def test_migrate_is_idempotent(tmp_path):
    """Opening an already-current database changes nothing.

    Bound to SCHEMA_VERSION rather than to a literal, so this keeps testing
    idempotence as the schema moves instead of failing on every migration.
    """
    path = tmp_path / "s.db"
    Store.open(path).close()
    store = Store.open(path)
    assert store.migrate() == SCHEMA_VERSION
    assert store.migrate() == SCHEMA_VERSION
    store.close()


def test_an_older_database_is_upgraded_rather_than_refused(tmp_path):
    """A database that predates a column is not a broken database.

    Reconstructs a genuine v1 database - schema.sql with everything later
    versions added stripped back out - and opens it with the current build.
    Without a migration this would be the moment every existing install started
    raising on a missing column.

    The stripping has to keep pace with the schema: a "v1" database that still
    carried v3's columns would pass this test while the real upgrade path stayed
    untested, and the migration would then fail for the first time on somebody's
    actual install.
    """
    import sqlite3

    from pegasus.db.store import SCHEMA_PATH

    path = tmp_path / "old.db"
    raw = SCHEMA_PATH.read_text(encoding="utf-8")
    # v2 added the stop columns; v3 added run.result_tail and the log table;
    # v4 added task_context; v5 added the conversation layer and project.thread_seq;
    # v6 added thread_file and log.thread_ref (the latter goes with the log table).
    later_tables = (
        "CREATE TABLE log (",
        "CREATE TABLE task_context (",
        "CREATE TABLE model (",
        "CREATE TABLE thread (",
        "CREATE TABLE message (",
        "CREATE TABLE thread_context (",
        "CREATE TABLE thread_file (",
    )
    later_columns = (
        "stop_requested",
        "result_tail",
        "thread_seq",
        # v8 added these to the *memory* table, which is not stripped wholesale -
        # it has existed since v1 - so its new columns are removed individually
        # or the ALTER in migration 7 collides with them.
        "confirmed_at",
        "confirmed_by",
        "proposed_by",
        # v9: run.output. The trailing space keeps `output_tokens` (v1) in place.
        "output ",
        # v12: task.origin_thread_id, which references a table v1 did not have.
        "origin_thread_id",
    )
    later_indexes = (
        "CREATE INDEX idx_log_",
        "CREATE INDEX idx_task_context",
        "CREATE INDEX idx_model_provider",
        "CREATE INDEX idx_thread_live",
        "CREATE INDEX idx_message_thread",
        "CREATE INDEX idx_thread_context",
        "CREATE INDEX idx_thread_file",
    )
    kept: list[str] = []
    dropping = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith(later_tables):
            dropping = True
        if dropping:
            if stripped.endswith(");"):
                dropping = False
            continue
        if stripped.startswith(later_columns):
            continue
        if stripped.startswith(later_indexes):
            continue
        kept.append(line)

    conn = sqlite3.connect(path)
    conn.executescript("\n".join(kept))
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    assert [c[1] for c in conn.execute("PRAGMA table_info(task)") if c[1].startswith("stop_")] == []
    assert [c[1] for c in conn.execute("PRAGMA table_info(run)") if c[1] == "result_tail"] == []
    assert [c[1] for c in conn.execute("PRAGMA table_info(run)") if c[1] == "output"] == []
    assert [c[1] for c in conn.execute("PRAGMA table_info(project)") if c[1] == "thread_seq"] == []
    conn.close()

    store = Store.open(path)
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    columns = [c[1] for c in store.conn.execute("PRAGMA table_info(task)")]
    assert "stop_requested" in columns
    assert "output" in [c[1] for c in store.conn.execute("PRAGMA table_info(run)")]
    # v3 arrived too: every step ran, not just the first one.
    assert "result_tail" in [c[1] for c in store.conn.execute("PRAGMA table_info(run)")]
    assert store.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='log'"
    ).fetchone() is not None
    # ...and v5, which is the far end of the chain.
    assert "thread_seq" in [c[1] for c in store.conn.execute("PRAGMA table_info(project)")]
    arrived = {
        r[0]
        for r in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('model','thread','message','thread_context','thread_file')"
        )
    }
    assert arrived == {"model", "thread", "message", "thread_context", "thread_file"}
    # v6's correlation column, which the Logs view filters on.
    assert "thread_ref" in [c[1] for c in store.conn.execute("PRAGMA table_info(log)")]
    # v7 and v8, the far end of the chain.
    assert "provider_session" in [
        c[1] for c in store.conn.execute("PRAGMA table_info(thread)")
    ]
    assert "confirmed_at" in [
        c[1] for c in store.conn.execute("PRAGMA table_info(memory)")
    ]
    # v12, which is now the far end.
    assert "origin_thread_id" in [
        c[1] for c in store.conn.execute("PRAGMA table_info(task)")
    ]
    store.close()


def test_a_database_whose_version_lags_its_shape_still_opens(tmp_path):
    """v11 -> v12 adds a column, and SQLite has no ADD COLUMN IF NOT EXISTS. A
    database restored from a copy, or rewound by hand, already has the column
    its version marker says it lacks; finding it there is the migration's goal
    met, not an error."""
    path = tmp_path / "rewound.db"
    store = Store.open(path)
    store.conn.execute("PRAGMA user_version = 11")
    store.close()

    store = Store.open(path)
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert "origin_thread_id" in [c[1] for c in store.conn.execute("PRAGMA table_info(task)")]
    store.close()


def test_a_newer_database_is_refused_rather_than_guessed_at(tmp_path):
    """Downgrades stay refused: this build cannot reason about a shape it lacks."""
    from pegasus.db.store import StoreError

    path = tmp_path / "future.db"
    Store.open(path).close()
    conn = __import__("sqlite3").connect(path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()

    with pytest.raises(StoreError):
        Store.open(path)


def test_task_refs_are_sequential_per_project(store, project):
    a = store.create_task(project.id, "first")
    b = store.create_task(project.id, "second")
    assert (a.ref, b.ref) == ("T-001", "T-002")


def test_task_refs_do_not_collide_across_projects(store, project, tmp_path):
    other = store.create_project("other", tmp_path / "other", "main")
    assert store.create_task(project.id, "a").ref == "T-001"
    assert store.create_task(other.id, "a").ref == "T-001"


def test_scope_is_recorded_at_creation(store, project):
    task = store.create_task(
        project.id,
        "scoped",
        scope=[("src/api/**", ScopeMode.WRITE), ("src/shared/**", ScopeMode.READ)],
    )
    scope = {s.path_glob: s.mode for s in store.list_scope(task.id)}
    assert scope == {"src/api/**": ScopeMode.WRITE, "src/shared/**": ScopeMode.READ}


def test_illegal_state_change_is_refused(store, project):
    task = store.create_task(project.id, "t")
    with pytest.raises(IllegalTransition):
        store.set_task_state(task.id, TaskState.COMPLETED)
    assert store.get_task_by_id(task.id).state is TaskState.DISCOVERED


def test_force_bypasses_the_lifecycle_check(store, project):
    task = store.create_task(project.id, "t")
    assert store.set_task_state(task.id, TaskState.COMPLETED, force=True).state is TaskState.COMPLETED


# --- task vs run -----------------------------------------------------------


def test_one_task_many_runs_with_increasing_attempts(store, project, agent, other_agent):
    """The core of section 17.1: the task survives, each attempt is a new run."""
    task = store.create_task(project.id, "survives its agents")
    first = store.start_run(task.id, agent.id, pid=111)
    second = store.start_run(task.id, other_agent.id, pid=222)
    assert (first.attempt, second.attempt) == (1, 2)
    assert store.get_task_by_id(task.id).attempt_count == 2
    assert [r.agent_id for r in store.list_runs(task.id)] == [agent.id, other_agent.id]


def test_handoff_is_just_the_next_run_from_a_checkpoint(store, project, agent, other_agent):
    task = store.create_task(project.id, "handoff")
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)
    store.set_task_state(task.id, TaskState.ASSIGNED)
    store.set_task_state(task.id, TaskState.RUNNING)

    run1 = store.start_run(task.id, agent.id, pid=100)
    store.append_event(run1.id, EventKind.FILE_EDITED, {"path": "src/api.py"})
    store.append_event(run1.id, EventKind.DECISION, {"statement": "kept the old column"})

    # The agent is killed; the checkpoint folds what was already captured.
    store.finish_run(run1.id, ExitClass.CRASH, "killed")
    assert store.get_task_by_id(task.id).state is TaskState.INTERRUPTED

    checkpoint = store.write_checkpoint(
        task.id, run1.id, 1, store.max_event_seq(run1.id), phase="edit", summary="half done"
    )
    run2 = store.start_run(task.id, other_agent.id, resumed_from=checkpoint.id)
    assert run2.resumed_from == checkpoint.id
    assert run2.attempt == 2


@pytest.mark.parametrize(
    "exit_class,expected",
    [
        (ExitClass.SUCCESS, TaskState.VERIFYING),
        (ExitClass.QUOTA_LIMIT, TaskState.QUOTA_EXHAUSTED),
        (ExitClass.AUTH_ERROR, TaskState.AUTH_ERROR),
        (ExitClass.CRASH, TaskState.INTERRUPTED),
        (ExitClass.TIMEOUT, TaskState.BUDGET_EXCEEDED),
        (ExitClass.CANCELLED, TaskState.CANCELLED),
        (ExitClass.VERIFICATION_FAILURE, TaskState.TEST_FAILURE),
    ],
)
def test_normalized_exit_routes_the_task(store, project, agent, exit_class, expected):
    task = store.create_task(project.id, "routing")
    run = store.start_run(task.id, agent.id)
    store.finish_run(run.id, exit_class)
    assert store.get_task_by_id(task.id).state is expected
    assert store.get_run(run.id).state is RunState.FINISHED


def test_usage_accumulates_on_the_run(store, project, agent):
    task = store.create_task(project.id, "budget")
    run = store.start_run(task.id, agent.id)
    store.record_usage(run.id, input_tokens=1000, output_tokens=250, cost=0.03)
    store.record_usage(run.id, input_tokens=500, output_tokens=100, cost=0.01)
    run = store.get_run(run.id)
    assert run.total_tokens == 1850
    assert run.cost == pytest.approx(0.04)


# --- event log -------------------------------------------------------------


def test_event_sequence_is_dense_and_per_run(store, project, agent):
    task = store.create_task(project.id, "events")
    run_a = store.start_run(task.id, agent.id)
    run_b = store.start_run(task.id, agent.id)
    for _ in range(3):
        store.append_event(run_a.id, EventKind.FILE_READ, {"path": "x"})
    store.append_event(run_b.id, EventKind.FILE_READ, {"path": "y"})
    # RUN_STARTED occupies seq 1 on each run.
    assert [e.seq for e in store.list_events(run_a.id)] == [1, 2, 3, 4]
    assert [e.seq for e in store.list_events(run_b.id)] == [1, 2]


def test_checkpoint_names_the_event_range_it_folded(store, project, agent):
    task = store.create_task(project.id, "fold")
    run = store.start_run(task.id, agent.id)
    store.append_event(run.id, EventKind.FILE_EDITED, {"path": "a.py"})
    store.append_event(run.id, EventKind.TEST_RUN, {"passed": False})
    to_seq = store.max_event_seq(run.id)
    cp = store.write_checkpoint(
        task.id, run.id, 1, to_seq, files_changed=["a.py"], blockers=["flaky test"]
    )
    assert (cp.from_seq, cp.to_seq) == (1, 3)
    assert cp.files_changed == ["a.py"]
    assert store.latest_checkpoint(task.id).id == cp.id
    # Writing the checkpoint is itself an event, after the folded range.
    assert store.max_event_seq(run.id) == to_seq + 1


# --- graph -----------------------------------------------------------------


def test_unmet_dependencies_block_and_clear(store, project):
    api = store.create_task(project.id, "api")
    ui = store.create_task(project.id, "ui")
    integration = store.create_task(project.id, "integration")
    store.add_edge(integration.id, api.id, EdgeKind.DEPENDS_ON)
    store.add_edge(integration.id, ui.id, EdgeKind.DEPENDS_ON)
    assert {t.ref for t in store.unmet_dependencies(integration.id)} == {api.ref, ui.ref}

    store.set_task_state(api.id, TaskState.COMPLETED, force=True)
    assert {t.ref for t in store.unmet_dependencies(integration.id)} == {ui.ref}
    store.set_task_state(ui.id, TaskState.COMPLETED, force=True)
    assert store.unmet_dependencies(integration.id) == []


def test_conflicts_share_the_dependency_graph(store, project):
    a = store.create_task(project.id, "a")
    b = store.create_task(project.id, "b")
    store.add_edge(a.id, b.id, EdgeKind.CONFLICTS_WITH, reason="both touch reports/api.py")
    edges = store.edges_from(a.id, EdgeKind.CONFLICTS_WITH)
    assert len(edges) == 1 and edges[0].to_task_id == b.id
    # A conflict is not a dependency, so it must not block readiness.
    assert store.unmet_dependencies(a.id) == []


def test_edges_are_deduplicated(store, project):
    a = store.create_task(project.id, "a")
    b = store.create_task(project.id, "b")
    store.add_edge(a.id, b.id, EdgeKind.DEPENDS_ON)
    store.add_edge(a.id, b.id, EdgeKind.DEPENDS_ON)
    assert len(store.edges_from(a.id)) == 1


# --- reconciliation --------------------------------------------------------


def test_reconciliation_lists_only_in_flight_tasks(store, project, agent):
    running = store.create_task(project.id, "running", state=TaskState.RUNNING)
    store.create_task(project.id, "done", state=TaskState.COMPLETED)
    store.create_task(project.id, "waiting", state=TaskState.BLOCKED)
    refs = {t.ref for t in store.tasks_needing_reconciliation(project.id)}
    assert refs == {running.ref}


def test_live_runs_carry_pid_and_heartbeat(store, project, agent):
    task = store.create_task(project.id, "live")
    run = store.start_run(task.id, agent.id, pid=4242)
    store.mark_run_running(run.id)
    store.heartbeat(run.id)
    live = store.live_runs()
    assert [r.id for r in live] == [run.id]
    assert live[0].pid == 4242 and live[0].heartbeat_at is not None

    store.finish_run(run.id, ExitClass.SUCCESS)
    assert store.live_runs() == []


# --- agent registration -----------------------------------------------------


def test_deleting_an_agent_with_no_run_history_removes_it(store, agent):
    store.delete_agent(agent.name)
    with pytest.raises(NotFound):
        store.get_agent(agent.name)


def test_deleting_an_agent_with_run_history_is_refused(store, project, agent):
    task = store.create_task(project.id, "live")
    store.start_run(task.id, agent.id)

    with pytest.raises(AgentHasRunHistory):
        store.delete_agent(agent.name)

    assert store.get_agent(agent.name) is not None


def test_deleting_an_unknown_agent_is_not_found(store):
    with pytest.raises(NotFound):
        store.delete_agent("nope")


def test_a_disabled_agent_with_no_run_history_is_still_deletable(store, agent):
    store.set_agent_enabled(agent.name, False)
    store.delete_agent(agent.name)
    with pytest.raises(NotFound):
        store.get_agent(agent.name)


# --- model registry ---------------------------------------------------------


def _model(store, provider_id, key, source=ModelSource.BUILTIN):
    return store.upsert_model(key=key, provider_id=provider_id, display_name=key, source=source)


def test_pruning_drops_builtin_models_the_provider_no_longer_offers(store):
    """A BUILTIN row is a cache of the last catalogue, not history.

    When the Gemini catalogue changed from one entry per model-and-effort to one
    per model, the retired ids stayed and the picker showed both shapes at once.
    """
    provider = store.upsert_provider("gemini_cli")
    _model(store, provider.id, "gemini-cli/gemini-3.8-flash-low")
    _model(store, provider.id, "gemini-cli/gemini-3.8-flash")

    removed = store.prune_builtin_models(provider.id, ["gemini-cli/gemini-3.8-flash"])

    assert removed == 1
    keys = {m.key for m in store.list_models(enabled_only=False)}
    assert keys == {"gemini-cli/gemini-3.8-flash"}


def test_pruning_never_removes_a_configured_model(store):
    """Detection suggests and configuration decides - the rule upsert_model
    already follows in the other direction."""
    provider = store.upsert_provider("gemini_cli")
    _model(store, provider.id, "mine/custom", source=ModelSource.CONFIGURED)

    store.prune_builtin_models(provider.id, ["something-else"])

    assert {m.key for m in store.list_models(enabled_only=False)} == {"mine/custom"}


def test_an_empty_catalogue_prunes_nothing(store):
    """A provider that could not answer - a CLI off PATH, a query that timed
    out - must not empty the registry for a condition that fixes itself."""
    provider = store.upsert_provider("gemini_cli")
    _model(store, provider.id, "gemini-cli/gemini-3.8-flash")

    assert store.prune_builtin_models(provider.id, []) == 0
    assert len(store.list_models(enabled_only=False)) == 1


def test_pruning_leaves_another_providers_models_alone(store):
    gemini = store.upsert_provider("gemini_cli")
    claude = store.upsert_provider("claude_code")
    _model(store, gemini.id, "gemini-cli/old")
    _model(store, claude.id, "claude-code/opus")

    store.prune_builtin_models(gemini.id, ["gemini-cli/new"])

    assert {m.key for m in store.list_models(enabled_only=False)} == {"claude-code/opus"}


# --- verification contract -------------------------------------------------


def test_configured_command_replaces_detected(store, project):
    store.set_verification_command(project.id, CheckKind.TEST, "npm test", CommandSource.DETECTED)
    store.set_verification_command(
        project.id, CheckKind.TEST, "npm run test:ci", CommandSource.CONFIGURED
    )
    commands = store.list_verification_commands(project.id)
    assert [c.command for c in commands] == ["npm run test:ci"]


def test_settings_round_trip(store):
    store.set_setting("max_machine_concurrency", 3)
    assert store.get_setting("max_machine_concurrency") == 3
    assert store.get_setting("missing", "fallback") == "fallback"


def test_unknown_project_raises(store):
    with pytest.raises(NotFound):
        store.get_project("nope")


def test_historical_no_check_failures_are_reclassified_and_nothing_else_is(tmp_path):
    """v9 -> v10. Before NO_CHECKS existed, "the project configures no checks" was
    stored as TEST_FAILURE. The migration corrects the task state only: the
    verification rows that say why are history, and stay byte-for-byte."""
    from pegasus.enums import NO_CHECKS_REASON, TaskState, VerificationKind

    path = tmp_path / "v9.db"
    store = Store.open(path)
    project = store.create_project("p", tmp_path, "main")

    def task_with(state, *reasons):
        task = store.create_task(project.id, f"t{state}{len(reasons)}")
        for reason in reasons:
            store.record_verification(
                task.id, VerificationKind.TASK, passed=False,
                detail={"checks": [], "reason": reason},
            )
        store.set_task_state(task.id, state, force=True)
        return task.id

    no_checks = task_with(TaskState.TEST_FAILURE, NO_CHECKS_REASON)
    real_failure = task_with(TaskState.TEST_FAILURE, "")
    # Latest wins: once unconfigured, then a real failure after checks were added.
    later_real = task_with(TaskState.TEST_FAILURE, NO_CHECKS_REASON, "")
    other_state = task_with(TaskState.NEEDS_HUMAN, NO_CHECKS_REASON)
    before = store.conn.execute("SELECT * FROM verification ORDER BY id").fetchall()
    store.conn.execute("PRAGMA user_version = 9")
    store.close()

    store = Store.open(path)
    state = lambda task_id: store.get_task_by_id(task_id).state  # noqa: E731
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert state(no_checks) is TaskState.NO_CHECKS
    assert state(real_failure) is TaskState.TEST_FAILURE
    assert state(later_real) is TaskState.TEST_FAILURE
    assert state(other_state) is TaskState.NEEDS_HUMAN
    after = store.conn.execute("SELECT * FROM verification ORDER BY id").fetchall()
    assert [tuple(r) for r in after] == [tuple(r) for r in before]

    # Idempotent: applying the step again changes nothing.
    for statement in Store.MIGRATIONS[9]:
        store.conn.execute(statement)
    assert state(no_checks) is TaskState.NO_CHECKS
    assert state(real_failure) is TaskState.TEST_FAILURE
    store.close()
