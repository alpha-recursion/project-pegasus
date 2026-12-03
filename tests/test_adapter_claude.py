"""The Claude Code adapter: discovery, stream parsing, and exit classification.

Classification is the brittle surface the design calls out (Risk 10), so most of
these tests are about telling one ending from another rather than about launching
anything.
"""

from __future__ import annotations

import json

import pytest

from pegasus.adapters import AdapterError, Capabilities, ClaudeCodeAdapter, get_adapter_class
from pegasus.enums import ExitClass
from pegasus.models import Task, Workspace


@pytest.fixture
def adapter():
    """An adapter with fully-capable flags, so tests do not depend on what is
    installed on the machine running them."""
    caps = Capabilities(
        executable="claude",
        version="9.9.9",
        flags={
            "print": "--print",
            "output_format": "--output-format",
            "verbose": "--verbose",
            "settings": "--settings",
            "resume": "--resume",
        },
        non_interactive=True,
        stream_json=True,
        permission_hook=True,
        resume=True,
        reports_usage=True,
    )
    return ClaudeCodeAdapter(caps)


def line(payload: dict) -> str:
    return json.dumps(payload)


# --- registry --------------------------------------------------------------


def test_adapter_is_registered_under_a_stable_key():
    """The key is stored on agent rows, so it is part of the data model."""
    assert get_adapter_class("claude_code") is ClaudeCodeAdapter
    assert ClaudeCodeAdapter.key == "claude_code"


def test_unknown_adapter_names_what_is_known():
    with pytest.raises(AdapterError, match="claude_code"):
        get_adapter_class("nonexistent")


# --- discovery -------------------------------------------------------------


def test_discovery_reports_a_missing_executable_without_raising():
    """A machine without the CLI installed should register the agent and say so,
    not crash at registration time."""
    caps = ClaudeCodeAdapter.discover("definitely-not-installed-xyz")
    assert caps.version is None
    assert not caps.non_interactive
    assert any("not found" in note for note in caps.notes)


def test_discovery_probes_flags_rather_than_assuming_them():
    """The point of discovery: a flag that vanished must read as absent, not as
    present-but-broken at launch."""
    caps = ClaudeCodeAdapter.discover()
    if caps.version is None:
        pytest.skip("Claude Code is not installed on this machine")
    assert caps.flags["print"] == "--print"
    # Every probed flag is either a real spelling or an explicit None.
    assert all(v is None or v.startswith("--") for v in caps.flags.values())


# --- launching -------------------------------------------------------------


def make_ctx(adapter, tmp_path, prompt="do the thing", scope_hook=None, resume=None):
    from pegasus.adapters import LaunchContext

    task = Task(
        id=1,
        project_id=1,
        ref="T-001",
        title="t",
        state="DISCOVERED",
        created_at="",
        updated_at="",
    )
    workspace = Workspace(
        id=1, project_id=1, path=str(tmp_path), state="READY", created_at=""
    )
    return LaunchContext(
        task=task,
        workspace=workspace,
        prompt=prompt,
        capabilities=adapter.capabilities,
        scope_hook=scope_hook,
        resume_token=resume,
    )


def test_command_is_non_interactive_and_streams(adapter, tmp_path):
    command = adapter.build_command(make_ctx(adapter, tmp_path))
    assert "--print" in command
    assert command[command.index("--output-format") + 1] == "stream-json"
    # Without --verbose the CLI streams nothing and the event log would be empty.
    assert "--verbose" in command
    assert command[-1] == "do the thing"


def test_scope_hook_is_installed_as_a_pretooluse_hook(adapter, tmp_path):
    """This is what makes an edit ask before it lands, rather than being noticed
    afterwards."""
    hook = ["pegasus", "scope", "hook", "--project", "demo"]
    command = adapter.build_command(make_ctx(adapter, tmp_path, scope_hook=hook))
    settings = json.loads(command[command.index("--settings") + 1])

    pre = settings["hooks"]["PreToolUse"][0]
    assert "Edit" in pre["matcher"] and "Write" in pre["matcher"]
    assert pre["hooks"][0]["command"] == "pegasus scope hook --project demo"


def test_build_refuses_without_a_print_mode(tmp_path):
    crippled = ClaudeCodeAdapter(Capabilities(executable="claude", flags={"print": None}))
    with pytest.raises(AdapterError, match="--print"):
        crippled.build_command(make_ctx(crippled, tmp_path))


# --- stream parsing --------------------------------------------------------


def test_tool_use_on_a_write_tool_yields_a_path(adapter):
    events = adapter.parse_stream(
        line(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Edit", "input": {"file_path": "src/a.py"}}
                    ]
                },
            }
        )
    )
    assert [(e.kind, e.tool, e.paths) for e in events] == [("tool_use", "Edit", ["src/a.py"])]


def test_reads_are_not_recorded_as_edits(adapter):
    events = adapter.parse_stream(
        line(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "src/a.py"}}
                    ]
                },
            }
        )
    )
    assert events[0].paths == []


def test_bash_is_captured_as_a_command(adapter):
    events = adapter.parse_stream(
        line(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q"}}
                    ]
                },
            }
        )
    )
    assert events[0].command == "pytest -q"


def test_usage_is_extracted_from_the_assistant_message(adapter):
    events = adapter.parse_stream(
        line(
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": "hi"}],
                    "usage": {"input_tokens": 300, "output_tokens": 90},
                },
            }
        )
    )
    usage = next(e for e in events if e.kind == "usage")
    assert (usage.input_tokens, usage.output_tokens) == (300, 90)


def test_failed_tool_results_are_flagged(adapter):
    events = adapter.parse_stream(
        line(
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "is_error": True, "content": "denied"}
                    ]
                },
            }
        )
    )
    assert events[0].kind == "tool_result" and events[0].is_error


def test_result_carries_cost_and_usage(adapter):
    events = adapter.parse_stream(
        line(
            {
                "type": "result",
                "subtype": "success",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "total_cost_usd": 0.02,
            }
        )
    )
    assert events[0].cost == 0.02 and events[0].input_tokens == 10


def test_a_successful_result_carries_the_final_answer(adapter):
    events = adapter.parse_stream(
        line({"type": "result", "subtype": "success", "is_error": False, "result": "## Done"})
    )
    assert events[0].output == "## Done"


def test_an_error_result_is_not_mistaken_for_an_answer(adapter):
    """On an error the CLI puts the error text in `result`; that is not output."""
    events = adapter.parse_stream(
        line({"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": "something went wrong"})
    )
    assert events[0].output is None


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "not json", "{ broken", "[]", '{"type": "something_new_in_v9"}'],
)
def test_unparseable_and_unknown_lines_are_ignored(adapter, raw):
    """A newer version emitting shapes we do not know must not crash the run."""
    assert adapter.parse_stream(raw) == []


# --- exit classification: the brittle surface ------------------------------


def test_structured_result_beats_pattern_matching(adapter):
    """The stream says what happened; reading it is better than guessing from prose."""
    stdout = line({"type": "result", "subtype": "success", "is_error": False})
    exit_class, detail = adapter.classify_exit(0, "", stdout)
    assert exit_class is ExitClass.SUCCESS
    assert "result" in detail


def test_structured_error_result_is_not_a_success(adapter):
    stdout = line({"type": "result", "subtype": "error_during_execution", "is_error": True})
    assert adapter.classify_exit(1, "", stdout)[0] is ExitClass.CRASH


def test_max_turns_is_a_timeout_not_a_crash(adapter):
    """It ran out of room, which is resumable - unlike a crash."""
    stdout = line({"type": "result", "subtype": "error_max_turns", "is_error": True})
    assert adapter.classify_exit(1, "", stdout)[0] is ExitClass.TIMEOUT


def test_a_structured_result_wins_over_a_nonzero_code(adapter):
    stdout = line({"type": "result", "subtype": "success", "is_error": False})
    assert adapter.classify_exit(1, "some warning", stdout)[0] is ExitClass.SUCCESS


@pytest.mark.parametrize(
    "stderr,expected",
    [
        ("Claude usage limit reached", ExitClass.QUOTA_LIMIT),
        ("Error: 429 Too Many Requests", ExitClass.QUOTA_LIMIT),
        ("Your credit balance is too low", ExitClass.QUOTA_LIMIT),
        ("Invalid API key", ExitClass.AUTH_ERROR),
        ("Unauthorized (401)", ExitClass.AUTH_ERROR),
        ("Please run /login", ExitClass.AUTH_ERROR),
        # CLI 2.1.267, signed out; matched nothing before and read as a CRASH.
        ("Failed to authenticate: OAuth session expired and could not be refreshed", ExitClass.AUTH_ERROR),
        ("request timed out", ExitClass.TIMEOUT),
        ("Interrupted by user", ExitClass.CANCELLED),
    ],
)
def test_prose_fallback_when_no_result_was_emitted(adapter, stderr, expected):
    """A process that died before producing a result still has to be classified,
    because quota and auth failures route completely differently."""
    assert adapter.classify_exit(1, stderr, "")[0] is expected


def test_quota_and_auth_are_never_confused(adapter):
    """Quota hands off to another provider; auth stops and asks a human. Collapsing
    them would either spin forever or stop unnecessarily."""
    quota = adapter.classify_exit(1, "usage limit reached", "")[0]
    auth = adapter.classify_exit(1, "invalid api key", "")[0]
    assert quota is ExitClass.QUOTA_LIMIT and auth is ExitClass.AUTH_ERROR


def test_unrecognized_failure_is_a_crash_not_a_success(adapter):
    """Wrong-but-visible beats wrong-and-quiet: a missed pattern must surface as
    something to investigate."""
    exit_class, detail = adapter.classify_exit(7, "something nobody has seen before", "")
    assert exit_class is ExitClass.CRASH
    assert "something nobody" in detail


def test_clean_exit_without_a_result_is_success(adapter):
    assert adapter.classify_exit(0, "", "")[0] is ExitClass.SUCCESS


def test_signal_termination_reads_as_cancelled(adapter):
    exit_class, detail = adapter.classify_exit(-15, "", "")
    assert exit_class is ExitClass.CANCELLED
    assert "signal 15" in detail


def test_classification_returns_the_evidence_it_used(adapter):
    """A wrong guess must be diagnosable without re-running the agent."""
    _, detail = adapter.classify_exit(1, "Claude usage limit reached", "")
    assert "usage limit" in detail


# --- account isolation -----------------------------------------------------
#
# One machine can hold several Claude accounts. These tests pin the property
# that makes two registered agents two *identities* rather than two names for
# one: the account is a property of the agent, and it must survive discovery,
# re-discovery, and the trip into the subprocess environment.


def account_dir(tmp_path, name: str, email: str):
    """A config directory holding a signed-in account, shaped like the real one."""
    directory = tmp_path / name
    directory.mkdir()
    (directory / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"emailAddress": email, "organizationName": f"{name} org"}}),
        encoding="utf-8",
    )
    return directory


def test_discovery_reads_the_account_it_is_pointed_at(tmp_path, monkeypatch):
    """The configured directory decides the identity, not the caller's shell.

    Reading `CLAUDE_CONFIG_DIR` from os.environ first was the bug: an agent
    registered against one account was probed against whichever account the
    orchestrator happened to be signed in to.
    """
    mine = account_dir(tmp_path, "mine", "me@example.com")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "somebody-elses"))

    caps = ClaudeCodeAdapter.discover(config_dir=str(mine))

    assert caps.account_email == "me@example.com"
    assert caps.config_dir == str(mine)


def test_two_agents_resolve_to_two_identities(tmp_path):
    """The acceptance criterion: two config dirs, two accounts, no crosstalk."""
    first = account_dir(tmp_path, "first", "one@example.com")
    second = account_dir(tmp_path, "second", "two@example.com")

    caps_one = ClaudeCodeAdapter.discover(config_dir=str(first))
    caps_two = ClaudeCodeAdapter.discover(config_dir=str(second))

    assert caps_one.account_email == "one@example.com"
    assert caps_two.account_email == "two@example.com"
    assert caps_one.config_dir != caps_two.config_dir


def test_the_configured_account_reaches_the_subprocess(tmp_path, adapter):
    """Identity that stops at the database is not isolation.

    `environment()` is the only thing standing between a stored config dir and
    the account the agent actually authenticates as.
    """
    mine = account_dir(tmp_path, "mine", "me@example.com")
    adapter.capabilities.config_dir = str(mine)
    ctx = make_ctx(adapter, tmp_path)

    env = adapter.environment(ctx, {"PATH": "/usr/bin"})

    assert env["CLAUDE_CONFIG_DIR"] == str(mine)


def test_an_agent_without_a_config_dir_does_not_pin_one(tmp_path, adapter):
    """The single-account case must keep inheriting the ambient environment."""
    adapter.capabilities.config_dir = None
    ctx = make_ctx(adapter, tmp_path)

    env = adapter.environment(ctx, {"PATH": "/usr/bin"})

    assert "CLAUDE_CONFIG_DIR" not in env


def test_config_dir_is_a_credential_and_is_passed_through():
    """It selects the credential store, so stripping it would strand the agent."""
    assert "CLAUDE_CONFIG_DIR" in ClaudeCodeAdapter.credential_env


def test_a_directory_with_no_signed_in_account_says_so(tmp_path):
    """A prepared-but-not-logged-in directory is legitimate, and must be visible.

    Silently reporting no account would look identical to a working setup right
    up until the run failed on auth.
    """
    empty = tmp_path / "prepared"
    empty.mkdir()

    caps = ClaudeCodeAdapter.discover(config_dir=str(empty))

    assert caps.account_email is None
    assert caps.config_dir == str(empty)
    assert any("no signed-in account" in note for note in caps.notes)
