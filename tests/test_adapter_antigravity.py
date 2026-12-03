"""The Antigravity adapter: discovery, stream parsing, exit classification.

This is the step where the adapter interface earns its keep. Antigravity differs
from Claude Code in every surface detail - flag shape, stream keys, terminal
envelope, permission model - so most of these tests are really assertions that
those differences stop inside `antigravity.py`. The last section runs the shared
`AgentRunner` against a fake `agy` and asserts the loop needed no vendor branch.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pegasus.adapters import (
    AdapterError,
    AgentRunner,
    AntigravityAdapter,
    Capabilities,
    CapabilityMissing,
    get_adapter_class,
)
from pegasus.enums import ExitClass, ScopeMode, TaskState
from pegasus.events import read_log
from pegasus.models import Task, Workspace
from pegasus.worktree import WorktreeManager

FAKE = str(Path(__file__).with_name("fake_antigravity.py"))

#: A synthetic `--help` carrying every flag the docs describe, so discovery is
#: testable without the CLI installed.
HELP_TEXT = """
Usage: agy [options]
  -p, --print, --prompt        Execute a single prompt non-interactively
      --output-format <fmt>    text, json, or stream-json
      --input-format <fmt>     text or stream-json
      --json-schema <schema>   Enforce structured output
      --model <slug>           Select the model
      --effort <level>         low, medium, high
      --agent <name>           Select an agent
  -c, --continue               Resume the most recent conversation
      --conversation <id>      Resume a specific conversation
      --print-timeout <dur>    Maximum wait time (default 5m)
      --sandbox                Run with terminal sandbox restrictions
      --dangerously-skip-permissions
"""


@pytest.fixture
def adapter():
    """An adapter with fully-capable flags, independent of what is installed."""
    caps = Capabilities(
        executable="agy",
        version="9.9.9",
        flags={
            "print": "--print",
            "output_format": "--output-format",
            "conversation": "--conversation",
            "print_timeout": "--print-timeout",
            "model": "--model",
        },
        non_interactive=True,
        stream_json=True,
        permission_hook=False,
        resume=True,
        reports_usage=True,
    )
    return AntigravityAdapter(caps)


def step(state="DONE", **fields) -> str:
    return json.dumps({"event": "step_update", "step_update": {"state": state, **fields}})


def result_line(status="SUCCESS", **fields) -> str:
    return json.dumps({"event": "result", "result": {"status": status, **fields}})


# --- registry --------------------------------------------------------------


def test_adapter_is_registered_under_a_stable_key():
    """The key is stored on agent rows, so it is part of the data model."""
    assert get_adapter_class("antigravity") is AntigravityAdapter
    assert AntigravityAdapter.key == "antigravity"


# --- discovery -------------------------------------------------------------


@pytest.fixture
def discovered(monkeypatch):
    """Discovery against a synthetic install, so the probe is testable offline."""
    monkeypatch.setattr(AntigravityAdapter, "find_executable", classmethod(lambda cls, e=None: "agy"))
    monkeypatch.setattr(
        AntigravityAdapter,
        "_probe",
        staticmethod(
            lambda executable, *args, **kw: (0, "agy 1.2.3" if "--version" in args else HELP_TEXT)
        ),
    )
    return AntigravityAdapter.discover()


def test_discovery_reports_a_missing_executable_without_raising():
    caps = AntigravityAdapter.discover("definitely-not-installed-xyz")
    assert caps.version is None
    assert not caps.non_interactive
    assert any("not found" in note for note in caps.notes)


def test_discovery_probes_the_documented_flags(discovered):
    assert discovered.version == "1.2.3"
    assert discovered.flags["print"] == "--print"
    assert discovered.flags["conversation"] == "--conversation"
    assert discovered.non_interactive and discovered.stream_json and discovered.resume


def test_the_short_p_spelling_is_never_probed():
    """`-p` occurs inside `--print` and inside most option paragraphs, so probing
    it by substring would report it present against any help text at all."""
    from pegasus.adapters.antigravity import FLAG_PROBES

    assert all("-p" not in spellings for spellings in FLAG_PROBES.values())


def test_discovery_never_claims_a_permission_hook(discovered):
    """The rule, not the probe: this CLI has no per-tool callback, only static
    rules in one global settings file. Deriving the capability from a flag would
    let a future flag flip it true while no scope was actually being delivered."""
    assert discovered.permission_hook is False


def test_discovery_says_why_scope_cannot_be_enforced(discovered):
    """An operator must learn this from `pegasus agent list`, not from a refusal at
    launch time."""
    assert any("scope" in note for note in discovered.notes)


def test_discovery_records_that_cost_is_not_reported(discovered):
    """Tokens are in the stream, cost never is - so a cost budget is unenforceable
    for this agent and that has to be visible rather than read as $0 spent."""
    assert any("cost" in note for note in discovered.notes)


# --- launching -------------------------------------------------------------


def make_ctx(adapter, tmp_path, prompt="do the thing", resume=None, wall=None):
    from pegasus.adapters import LaunchContext

    task = Task(
        id=1,
        project_id=1,
        ref="T-001",
        title="t",
        state="DISCOVERED",
        max_wall_seconds=wall,
        created_at="",
        updated_at="",
    )
    workspace = Workspace(id=1, project_id=1, path=str(tmp_path), state="READY", created_at="")
    return LaunchContext(
        task=task,
        workspace=workspace,
        prompt=prompt,
        capabilities=adapter.capabilities,
        resume_token=resume,
    )


def test_command_is_non_interactive_and_streams(adapter, tmp_path):
    command = adapter.build_command(make_ctx(adapter, tmp_path))
    assert command[command.index("--output-format") + 1] == "stream-json"


def test_the_prompt_is_the_value_of_print_and_still_comes_last(adapter, tmp_path):
    """The first real divergence from Claude Code: `agy` takes the prompt as a
    flag value. Keeping it last anyway means `command[:-1]` is still a printable,
    promptless command line, which is what `pegasus run --dry-run` shows."""
    command = adapter.build_command(make_ctx(adapter, tmp_path))
    assert command[-2:] == ["--print", "do the thing"]


def test_json_is_used_when_the_build_cannot_stream(tmp_path):
    """Without a stream there is no event log, but there is still a classifiable
    envelope - so the run degrades rather than becoming unreadable."""
    caps = Capabilities(
        executable="agy",
        flags={"print": "--print", "output_format": "--output-format"},
        non_interactive=True,
        stream_json=False,
    )
    command = AntigravityAdapter(caps).build_command(make_ctx(AntigravityAdapter(caps), tmp_path))
    assert command[command.index("--output-format") + 1] == "json"


def test_the_vendor_timeout_is_set_above_the_task_budget(adapter, tmp_path):
    """The CLI's own 5m default would end a longer run before PEGASUS's guard could
    record why it ended, so the vendor cap is pushed past ours deliberately."""
    command = adapter.build_command(make_ctx(adapter, tmp_path, wall=600))
    assert command[command.index("--print-timeout") + 1] == "11m"


def test_no_vendor_timeout_is_invented_when_the_task_states_none(adapter, tmp_path):
    assert "--print-timeout" not in adapter.build_command(make_ctx(adapter, tmp_path))


def test_a_conversation_is_resumed_by_id(adapter, tmp_path):
    command = adapter.build_command(make_ctx(adapter, tmp_path, resume="conv-7"))
    assert command[command.index("--conversation") + 1] == "conv-7"


def test_build_refuses_without_a_print_mode(tmp_path):
    crippled = AntigravityAdapter(Capabilities(executable="agy", flags={"print": None}))
    with pytest.raises(AdapterError, match="--print"):
        crippled.build_command(make_ctx(crippled, tmp_path))


# --- stream parsing --------------------------------------------------------


def test_a_write_tool_yields_a_path(adapter):
    events = adapter.parse_stream(
        step(
            step_type="tool",
            tool_info={"name": "write_file", "parameters": {"path": "src/a.py"}},
        )
    )
    assert [(e.kind, e.tool, e.paths) for e in events] == [("tool_use", "write_file", ["src/a.py"])]


def test_reads_are_not_recorded_as_edits(adapter):
    events = adapter.parse_stream(
        step(step_type="tool", tool_info={"name": "read_file", "parameters": {"path": "src/a.py"}})
    )
    assert events[0].paths == []


def test_a_command_tool_is_captured_as_a_command(adapter):
    events = adapter.parse_stream(
        step(
            step_type="tool",
            tool_info={"name": "run_command", "parameters": {"command": "pytest -q"}},
        )
    )
    assert events[0].command == "pytest -q"


def test_an_unknown_tool_is_still_recorded_by_name(adapter):
    """The tool vocabulary grows between versions. A tool nobody has seen must show
    up in the log as itself rather than vanish from it."""
    events = adapter.parse_stream(
        step(step_type="tool", tool_info={"name": "quantum_refactor", "parameters": {}})
    )
    assert events[0].kind == "tool_use" and events[0].tool == "quantum_refactor"


def test_an_active_step_is_not_counted_twice(adapter):
    """Every step is reported ACTIVE then DONE. Counting both would double each
    edit in the log and halve every token budget without anyone noticing."""
    fields = {
        "step_type": "tool",
        "tool_info": {"name": "write_file", "parameters": {"path": "src/a.py"}},
        "usage": {"input_tokens": 100, "output_tokens": 10},
    }
    active = adapter.parse_stream(step(state="ACTIVE", **fields))
    done = adapter.parse_stream(step(state="DONE", **fields))

    assert active == []
    assert [e.kind for e in done] == ["tool_use", "usage"]


def test_thinking_tokens_are_billed_as_output(adapter):
    events = adapter.parse_stream(
        step(
            step_type="agent_response",
            usage={"input_tokens": 300, "output_tokens": 90, "thinking_tokens": 40},
        )
    )
    usage = next(e for e in events if e.kind == "usage")
    assert (usage.input_tokens, usage.output_tokens) == (300, 130)


def test_cache_reads_are_not_added_to_the_meter(adapter):
    """They are a cheaper re-read of input already counted; adding them would trip
    budgets on work that was never done."""
    events = adapter.parse_stream(
        step(
            step_type="agent_response",
            usage={"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 90_000},
        )
    )
    usage = next(e for e in events if e.kind == "usage")
    assert usage.input_tokens == 10


def test_a_soft_denied_tool_surfaces_as_an_error(adapter):
    """This vendor's trap: a refused tool does not stop the run and does not change
    the exit code, so the error on the step is the only place the refusal exists."""
    events = adapter.parse_stream(
        step(
            step_type="tool",
            tool_info={
                "name": "write_file",
                "parameters": {"path": "src/a.py"},
                "error": {"type": "PermissionDenied", "message": "write_file not permitted"},
            },
        )
    )
    failure = next(e for e in events if e.kind == "tool_result")
    assert failure.is_error and "not permitted" in failure.text


def test_the_result_envelope_carries_totals_and_status(adapter):
    events = adapter.parse_stream(
        result_line("SUCCESS", usage={"input_tokens": 10, "output_tokens": 5})
    )
    assert events[0].kind == "result" and events[0].text == "SUCCESS"
    assert events[0].input_tokens == 10
    # No cost field exists in this envelope; reporting 0.0 as spend measured would
    # be a fabrication, so it stays at its default and the capability note says so.
    assert events[0].cost == 0.0


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not json",
        "{ broken",
        "[]",
        '{"event": "something_new_in_v9"}',
        '{"event": "init", "init": {"cwd": "/tmp"}}',
    ],
)
def test_unparseable_and_unknown_lines_are_ignored(adapter, raw):
    assert adapter.parse_stream(raw) == []


# --- exit classification: the brittle surface ------------------------------


def test_the_status_enum_beats_pattern_matching(adapter):
    exit_class, detail = adapter.classify_exit(0, "", result_line("SUCCESS"))
    assert exit_class is ExitClass.SUCCESS and "SUCCESS" in detail


def test_a_status_wins_over_a_nonzero_code(adapter):
    assert adapter.classify_exit(1, "some warning", result_line("SUCCESS"))[0] is ExitClass.SUCCESS


@pytest.mark.parametrize(
    "status,expected",
    [
        ("SUCCESS", ExitClass.SUCCESS),
        ("CANCELED", ExitClass.CANCELLED),
        ("INTERRUPTED", ExitClass.CANCELLED),
        # Not successes, not budget exhaustion: stopped somewhere it should not
        # have, which is resumable and wants investigating.
        ("WAITING", ExitClass.CRASH),
        ("RUNNING", ExitClass.CRASH),
        ("INVALID", ExitClass.CRASH),
    ],
)
def test_every_status_maps_to_one_class(adapter, status, expected):
    assert adapter.classify_exit(0, "", result_line(status))[0] is expected


@pytest.mark.parametrize(
    "error,expected",
    [
        ("RESOURCE_EXHAUSTED: quota exceeded", ExitClass.QUOTA_LIMIT),
        ("429 Too Many Requests", ExitClass.QUOTA_LIMIT),
        ("UNAUTHENTICATED: API key not valid", ExitClass.AUTH_ERROR),
        ("PERMISSION_DENIED", ExitClass.AUTH_ERROR),
        ("print-timeout exceeded", ExitClass.TIMEOUT),
    ],
)
def test_error_is_refined_by_what_it_says(adapter, error, expected):
    """ERROR says only *that* it failed, and quota, auth and timeout all arrive as
    ERROR while routing three different ways."""
    assert adapter.classify_exit(1, "", result_line("ERROR", error=error))[0] is expected


def test_quota_and_auth_are_never_confused(adapter):
    """Quota hands off to another provider; auth stops and asks a human."""
    quota = adapter.classify_exit(1, "", result_line("ERROR", error="RESOURCE_EXHAUSTED"))[0]
    auth = adapter.classify_exit(1, "", result_line("ERROR", error="UNAUTHENTICATED"))[0]
    assert quota is ExitClass.QUOTA_LIMIT and auth is ExitClass.AUTH_ERROR


def test_an_unrecognized_error_is_a_crash_not_a_success(adapter):
    exit_class, detail = adapter.classify_exit(
        1, "", result_line("ERROR", error="something nobody has seen before")
    )
    assert exit_class is ExitClass.CRASH and "something nobody" in detail


def test_a_bare_envelope_from_the_json_format_is_still_classified(adapter):
    """`--output-format json` prints the same object without the event wrapper, so
    a build without stream-json is classified from structure, not from prose."""
    bare = json.dumps({"conversation_id": "", "status": "ERROR", "error": "invalid model"})
    assert adapter.classify_exit(1, "", bare)[0] is ExitClass.CRASH


def test_prose_fallback_when_no_envelope_was_emitted(adapter):
    assert adapter.classify_exit(1, "quota exceeded", "")[0] is ExitClass.QUOTA_LIMIT


def test_clean_exit_without_an_envelope_is_success(adapter):
    assert adapter.classify_exit(0, "", "")[0] is ExitClass.SUCCESS


def test_signal_termination_reads_as_cancelled(adapter):
    exit_class, detail = adapter.classify_exit(-15, "", "")
    assert exit_class is ExitClass.CANCELLED and "signal 15" in detail


def test_an_unsupported_stream_message_is_a_visible_crash(adapter):
    """Exit 2 is a usage bug to fix, not a run to retry - so it must not be quiet."""
    assert adapter.classify_exit(2, "unsupported slash command", "")[0] is ExitClass.CRASH


# --- the shared loop, with a second vendor behind it -----------------------


class FakeAntigravity(AntigravityAdapter):
    """The real parsing and classification, pointed at a fake `agy`."""

    key = "fake_antigravity"
    display_name = "Fake Antigravity"

    def __init__(self, script: str = "success") -> None:
        super().__init__(
            Capabilities(
                executable=sys.executable,
                version="0.0.1-fake",
                flags={"print": "--print", "output_format": "--output-format"},
                non_interactive=True,
                stream_json=True,
                permission_hook=False,
                reports_usage=True,
            )
        )
        self.script = script

    def build_command(self, ctx):
        return [sys.executable, FAKE, "--script", self.script, "--print", ctx.prompt]


@pytest.fixture
def ready_task(store, project, pegasus_home):
    task = store.create_task(
        project.id, "reports", scope=[("src/**", ScopeMode.WRITE)], max_tokens=100_000
    )
    WorktreeManager(store, project).acquire(task, install=False)
    return store.get_task_by_id(task.id)


@pytest.fixture
def runner_for(store, project, other_agent):
    def build(script: str = "success", **kwargs):
        kwargs.setdefault("require_scope_enforcement", False)
        return AgentRunner(store, project, FakeAntigravity(script), other_agent, **kwargs)

    return build


def test_the_runner_refuses_this_agent_by_default(store, project, other_agent, ready_task):
    """The honest consequence of the permission model: without a tool-boundary
    callback, running it in parallel with other tasks is not safe, so the default
    is a refusal rather than a warning."""
    runner = AgentRunner(store, project, FakeAntigravity(), other_agent)
    with pytest.raises(CapabilityMissing, match="scope"):
        runner.preflight(ready_task)


def test_a_successful_run_records_what_the_agent_did(store, ready_task, runner_for):
    """The interface test: a different stream shape, the same log, no change to
    the loop."""
    outcome = runner_for("success").run(ready_task, "fix the totals")

    assert outcome.exit_class is ExitClass.SUCCESS
    summary = read_log(store, outcome.run.id)
    assert "src/reports/api.py" in summary.files_edited
    assert store.get_task_by_id(ready_task.id).state is TaskState.VERIFYING


def test_a_soft_denied_write_leaves_a_blocker_behind_a_success(store, ready_task, runner_for):
    """The run exits 0 and reports SUCCESS with every write refused. Without the
    blocker in the log, a resuming agent would have no idea why nothing changed."""
    outcome = runner_for("soft_denied").run(ready_task, "go")

    assert outcome.exit_class is ExitClass.SUCCESS
    assert any("not permitted" in b["description"] for b in read_log(store, outcome.run.id).blockers)


def test_malformed_output_does_not_break_the_run(store, ready_task, runner_for):
    assert runner_for("noise").run(ready_task, "go").exit_class is ExitClass.SUCCESS


@pytest.mark.parametrize(
    "script,exit_class,task_state",
    [
        ("success", ExitClass.SUCCESS, TaskState.VERIFYING),
        ("quota", ExitClass.QUOTA_LIMIT, TaskState.QUOTA_EXHAUSTED),
        ("auth", ExitClass.AUTH_ERROR, TaskState.AUTH_ERROR),
        ("crash", ExitClass.CRASH, TaskState.INTERRUPTED),
        ("canceled", ExitClass.CANCELLED, TaskState.CANCELLED),
        ("waiting", ExitClass.CRASH, TaskState.INTERRUPTED),
    ],
)
def test_every_ending_routes_the_task(store, ready_task, runner_for, script, exit_class, task_state):
    outcome = runner_for(script).run(ready_task, "go")
    assert outcome.exit_class is exit_class
    assert store.get_task_by_id(ready_task.id).state is task_state


def test_a_token_budget_stops_a_run_mid_flight(store, project, other_agent, pegasus_home):
    task = store.create_task(
        project.id, "expensive", scope=[("src/**", ScopeMode.WRITE)], max_tokens=1500
    )
    WorktreeManager(store, project).acquire(task, install=False)
    runner = AgentRunner(
        store, project, FakeAntigravity("expensive"), other_agent, require_scope_enforcement=False
    )

    outcome = runner.run(store.get_task_by_id(task.id), "go")

    assert outcome.exit_class is ExitClass.TIMEOUT
    assert outcome.budget_verdict is not None and not outcome.budget_verdict.ok
    # Resumable, not failed: the work is not wrong, it ran out of room.
    assert store.get_task_by_id(task.id).state is TaskState.BUDGET_EXCEEDED


def test_a_successful_result_carries_the_final_answer(adapter):
    events = adapter.parse_stream(result_line("SUCCESS", response="## Findings"))
    assert events[0].output == "## Findings"


def test_a_failed_result_carries_no_answer(adapter):
    events = adapter.parse_stream(result_line("ERROR", response="partial"))
    assert events[0].output is None
