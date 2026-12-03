"""Structured logging: correlation, bounds, and the secret that must never appear.

Two of these are ordinary tests and one is a safety property.

The safety property is redaction. PEGASUS handles provider credentials and
deliberately passes them back into agent environments, so a logger that rendered
an environment dict, a settings blob or an exception's arguments would spill them
into a file, a database and a dashboard at once. Redaction is therefore applied
centrally - to every field of every record - rather than at call sites, because a
rule each caller has to remember is one that will be forgotten once and then leak
forever. `test_a_secret_never_reaches_a_sink` is the end-to-end version of that
claim, and it goes through the real handler rather than calling `redact`.

The rest is what makes the Logs view usable: a record carries the correlation
needed to reconstruct a run, filters mean what an operator thinks they mean, and
no query can return an unbounded page.
"""

from __future__ import annotations


import pytest

from pegasus import obslog
from pegasus.db.store import MAX_LOG_PAGE


@pytest.fixture
def logged(store):
    """A logger writing into `store`, torn down so it cannot leak between tests."""
    obslog.configure(level="DEBUG", store=store, console=False, to_file=False)
    yield store
    obslog.configure(level="INFO", store=None, console=False, to_file=False)


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key,value",
    [
        ("ANTHROPIC_API_KEY", "sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAA"),
        ("api_key", "sk-proj-BBBBBBBBBBBBBBBBBBBBBBB"),
        ("token", "ghp_CCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"),
        ("authorization", "Bearer DDDDDDDDDDDDDDDDDDDD"),
        ("password", "hunter2hunter2"),
        ("CLAUDE_CODE_OAUTH_TOKEN", "oat-EEEEEEEEEEEEEEEEEEEE"),
        ("env", {"PATH": "/usr/bin", "SECRET": "x"}),
    ],
)
def test_a_secret_field_is_redacted_by_name(key, value):
    assert obslog.redact(value, key) == obslog.REDACTED


@pytest.mark.parametrize(
    "text",
    [
        "launching with ANTHROPIC_API_KEY=sk-ant-api03-REALSECRETVALUE1234",
        "failed: token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345 rejected",
        "curl -H 'Authorization: Bearer abcdefghijklmnopqrst'",
        "using AKIAIOSFODNN7EXAMPLE for s3",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w",
        "google key AIzaSyD-1234567890abcdefghijklmnopqrstuv",
    ],
)
def test_a_secret_is_redacted_by_value_whatever_field_it_arrives_in(text):
    """A token does not stop being a token because it was put in `detail`.

    Key-name matching alone would miss every credential that arrives inside a
    free-form message, an exception string or a URL - which is most of the ways
    one actually escapes.
    """
    redacted = obslog.redact(text, "detail")
    assert obslog.REDACTED in redacted
    for secret in ("REALSECRETVALUE1234", "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345",
                   "abcdefghijklmnopqrst", "AKIAIOSFODNN7EXAMPLE"):
        assert secret not in redacted


def test_redaction_keeps_the_diagnostic_half():
    """`ANTHROPIC_API_KEY=***` still says which variable was set.

    Blanking the whole line would remove the only useful part - an operator
    debugging auth needs to know *which* credential was present.
    """
    out = obslog.redact("set ANTHROPIC_API_KEY=sk-ant-api03-SECRETVALUE99999", "msg")
    assert "ANTHROPIC_API_KEY" in out
    assert "SECRETVALUE99999" not in out


def test_a_secret_never_reaches_a_sink(logged):
    """End to end, through the real handler rather than through `redact`."""
    log = obslog.get_logger("test")
    log.error(
        "AUTH_FAILED",
        "auth failed with ANTHROPIC_API_KEY=sk-ant-api03-LEAKEDVALUE12345",
        api_key="sk-ant-api03-ALSOLEAKED9876",
        env={"ANTHROPIC_API_KEY": "sk-ant-api03-THIRDLEAK555"},
    )

    rows = logged.query_logs()
    assert len(rows) == 1
    blob = str(rows[0])
    for secret in ("LEAKEDVALUE12345", "ALSOLEAKED9876", "THIRDLEAK555"):
        assert secret not in blob


def test_a_prompt_is_not_logged_by_the_runner():
    """Prompts carry whatever the objective carried, so they are not a log field.

    The runner logs the argv *shape* - program and argument count - and never the
    prompt itself. This asserts the intent at the module level so a future
    "just log the command" change has to argue with a test.
    """
    import ast
    import inspect
    import textwrap

    from pegasus.adapters import base

    source = textwrap.dedent(inspect.getsource(base.AgentRunner))
    tree = ast.parse(source)

    logged_fields: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        target = node.func.value
        # Only calls on a logger: `runlog.info(...)`, `log.warning(...)`.
        if not (isinstance(target, ast.Name) and target.id in {"runlog", "log"}):
            continue
        logged_fields.update(kw.arg for kw in node.keywords if kw.arg)

    # The prompt and the full argv carry whatever the task's objective carried.
    # The shape of the command is a diagnostic; its contents are not.
    assert "prompt" not in logged_fields
    assert "command" not in logged_fields
    assert "env" not in logged_fields
    assert "argv_length" in logged_fields


# ---------------------------------------------------------------------------
# Correlation and shape
# ---------------------------------------------------------------------------


def test_a_record_carries_the_correlation_a_run_is_reconstructed_from(logged):
    log = obslog.get_logger("runner").bind(
        project_id=7, task_id=3, task_ref="T-001", run_id=42, agent="claude"
    )
    log.info("RUN_STARTED", "off it goes", pid=1234)

    row = logged.query_logs()[0]
    assert row["event"] == "RUN_STARTED"
    assert row["component"] == "runner"
    assert (row["project_id"], row["task_id"], row["task_ref"], row["run_id"]) == (
        7, 3, "T-001", 42
    )
    assert row["agent"] == "claude"
    assert row["fields"]["pid"] == 1234


def test_bind_adds_context_without_losing_what_was_there(logged):
    """A run id only exists after the run row does, so binding happens twice."""
    base = obslog.get_logger("runner", project_id=1, task_ref="T-001")
    base.bind(run_id=9).info("RUN_STARTED")

    row = logged.query_logs()[0]
    assert row["project_id"] == 1 and row["task_ref"] == "T-001" and row["run_id"] == 9


def test_timed_logs_both_endings(logged):
    """"It started" with no "it finished" is the shape of every hang."""
    log = obslog.get_logger("verify")
    with log.timed("CHECKS", "ran the checks"):
        pass
    row = logged.query_logs()[0]
    assert row["event"] == "CHECKS"
    assert row["duration_ms"] is not None

    with pytest.raises(ValueError):
        with log.timed("CHECKS"):
            raise ValueError("boom")
    assert logged.query_logs()[0]["event"] == "CHECKS_FAILED"


def test_logging_never_raises_out_of_a_call(logged):
    """An orchestrator that dies because its log sink is unavailable has turned
    observability into an outage."""
    logged.close()
    obslog.get_logger("runner").error("SOMETHING", "the store is gone")


def test_a_logged_value_is_bounded(logged):
    """A log line is a diagnostic, not a transcript."""
    obslog.get_logger("runner").info("BIG", "x" * 50_000, blob="y" * 50_000)
    row = logged.query_logs()[0]
    assert len(row["message"]) <= obslog.MAX_VALUE_CHARS
    assert len(row["fields"]["blob"]) <= obslog.MAX_VALUE_CHARS


# ---------------------------------------------------------------------------
# Querying
# ---------------------------------------------------------------------------


def test_a_level_filter_means_this_severity_and_worse(logged):
    """An operator asking for WARNING wants the errors too.

    Matching the level exactly would hide precisely what they were looking for.
    """
    log = obslog.get_logger("runner")
    log.debug("D")
    log.info("I")
    log.warning("W")
    log.error("E")

    events = {r["event"] for r in logged.query_logs(level="WARNING")}
    assert events == {"W", "E"}


def test_filters_narrow_by_run_component_and_event(logged):
    obslog.get_logger("runner").bind(run_id=1).info("RUN_STARTED")
    obslog.get_logger("scope").bind(run_id=1).warning("SCOPE_DENIED")
    obslog.get_logger("runner").bind(run_id=2).info("RUN_STARTED")

    assert len(logged.query_logs(run_id=1)) == 2
    assert len(logged.query_logs(component="scope")) == 1
    assert len(logged.query_logs(event="RUN_STARTED")) == 2
    assert len(logged.query_logs(run_id=2, component="runner")) == 1


def test_search_matches_the_message_and_the_fields(logged):
    obslog.get_logger("runner").info("X", "denied writing to docs/readme.md")
    obslog.get_logger("runner").info("Y", "all fine", denied_path="src/secret.py")

    assert len(logged.query_logs(search="docs/readme.md")) == 1
    assert len(logged.query_logs(search="src/secret.py")) == 1


def test_paging_is_by_row_id_and_never_repeats_a_record(logged):
    """Timestamps have second granularity and a run writes many records inside
    one second, so a `ts` cursor would either skip or repeat them."""
    log = obslog.get_logger("runner")
    for i in range(25):
        log.info("TICK", f"tick {i}")

    first = logged.query_logs(limit=10)
    second = logged.query_logs(limit=10, cursor=first[-1]["id"])
    assert len(first) == len(second) == 10
    assert {r["id"] for r in first}.isdisjoint({r["id"] for r in second})
    # Newest first, deterministically.
    assert [r["id"] for r in first] == sorted((r["id"] for r in first), reverse=True)


def test_a_page_is_capped_however_large_a_limit_is_asked_for(logged):
    """A cap the caller can raise is not a cap."""
    log = obslog.get_logger("runner")
    for i in range(5):
        log.info("TICK")
    assert len(logged.query_logs(limit=10_000)) <= MAX_LOG_PAGE


def test_retention_drops_the_oldest_and_reports_how_many(logged):
    log = obslog.get_logger("runner")
    for i in range(20):
        log.info("TICK", f"tick {i}")

    assert logged.prune_logs(keep=5) == 15
    remaining = logged.query_logs(limit=100)
    assert len(remaining) == 5
    # The newest survived, which is what an operator is looking at.
    assert remaining[0]["message"] == "tick 19"
    # Nothing left to do on a second pass.
    assert logged.prune_logs(keep=5) == 0


def test_correlation_passed_at_the_call_site_reaches_the_indexed_columns(logged):
    """The bug this caught, stated as a rule.

    `task_ref=` handed to `.warning()` is the natural way to write a one-off
    record from a component with no bound context - and it landed in `fields` as
    unindexed JSON, so the record reported `task_ref: null` and filtering the
    Logs view by that task did not find it. A real shell denial was invisible
    that way.
    """
    obslog.get_logger("scope").warning(
        "SHELL_DENIED", "denied", task_id=4, task_ref="T-007", run_id=11, reason="out of scope"
    )

    row = logged.query_logs()[0]
    assert (row["task_id"], row["task_ref"], row["run_id"]) == (4, "T-007", 11)
    # Promoted out of `fields`, not duplicated into both.
    assert "task_ref" not in row["fields"]
    assert row["fields"]["reason"] == "out of scope"
    # And it is findable the way the UI looks for it.
    assert len(logged.query_logs(task_ref="T-007")) == 1


def test_an_explicit_argument_beats_the_bound_context(logged):
    """The more specific statement about this record wins."""
    obslog.get_logger("runner", task_ref="T-001").info("X", run_id=2, task_ref="T-002")
    assert logged.query_logs()[0]["task_ref"] == "T-002"
