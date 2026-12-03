"""The tool boundary, as the vendors actually speak it.

`pegasus scope hook` has one agent-neutral protocol, and no vendor speaks it. That
gap silently denied every write Claude Code ever attempted: the hook looked for
`paths`, Claude sent `tool_input.file_path`, and the hook fell through to "request
needs a task and at least one path" - a deny, every time, for every task.

Two things this file pins down, both established by running the real CLI 2.1.236
rather than by reading documentation:

  * **the request shape** - Claude sends `tool_name` and `tool_input`, and carries
    no task ref at all, so the orchestrator's context still has to come from the
    environment;
  * **the response contract** - permission is granted only by an explicit
    `permissionDecision`. Exiting 0 with no body means "no opinion", which in
    `--print` mode falls through to the default rules and refuses the edit. So a
    denial must also exit 0, or it reads as the hook itself malfunctioning.

The decision itself is computed once by `ScopeEnforcer` for every dialect. A
vendor format changes how a request is read and how an answer is written, never
what is allowed - and `test_a_dialect_cannot_change_the_decision` is that claim.
"""

from __future__ import annotations

import json

import pytest

from pegasus.adapters import AntigravityAdapter, ClaudeCodeAdapter
from pegasus.enums import Intent
from pegasus.scope import ClaudeCodeHookDialect, HookDialect, ScopeError, dialect

# The payload below is copied verbatim from a real Claude Code 2.1.236 PreToolUse
# invocation, minus the identifiers. If a future version changes shape, this is
# the test that should fail first.
REAL_CLAUDE_PRETOOLUSE = {
    "session_id": "6148efc7-32d9-415c-9404-e700b413d9b4",
    "transcript_path": "C:\\Users\\dev\\.claude\\projects\\x\\y.jsonl",
    "cwd": "C:\\workspace\\T-001",
    "prompt_id": "c8cad567-a53a-4dbd-b825-3186aa6c0db2",
    "permission_mode": "default",
    "effort": {"level": "medium"},
    "hook_event_name": "PreToolUse",
    "tool_name": "Edit",
    "tool_input": {
        "file_path": "C:\\workspace\\T-001\\src\\hello.py",
        "old_string": "def hello():",
        "new_string": "def hello():\n    pass",
        "replace_all": False,
    },
    "tool_use_id": "toolu_01N2bsSuEMHEF8Pr49eJrYar",
}


# --- the request half ------------------------------------------------------


def test_the_claude_dialect_finds_the_path_the_native_one_cannot():
    """The bug, stated directly.

    The native dialect reads nothing out of a real Claude request - which is why
    every write was denied for "no paths" before this existed.
    """
    assert HookDialect().parse(REAL_CLAUDE_PRETOOLUSE).paths == []
    assert ClaudeCodeHookDialect().parse(REAL_CLAUDE_PRETOOLUSE).paths == [
        "C:\\workspace\\T-001\\src\\hello.py"
    ]


def test_a_claude_request_carries_no_task_so_the_environment_must():
    """Claude has nowhere to put an orchestrator's task ref.

    The dialect must report that honestly rather than inventing one, so the hook
    falls back to PEGASUS_TASK exactly as it always did.
    """
    parsed = ClaudeCodeHookDialect().parse(REAL_CLAUDE_PRETOOLUSE)
    assert parsed.ref is None
    assert parsed.run_id is None
    # `cwd` is the one piece of location it does send, and it is what lets an
    # absolute tool path be resolved against the task's worktree.
    assert parsed.workspace == "C:\\workspace\\T-001"


def test_write_tools_are_write_and_read_tools_are_read():
    d = ClaudeCodeHookDialect()
    for tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        request = {**REAL_CLAUDE_PRETOOLUSE, "tool_name": tool}
        assert d.parse(request).intent is Intent.WRITE, tool
    for tool in ("Read", "Glob", "Grep", "NotebookRead"):
        request = {**REAL_CLAUDE_PRETOOLUSE, "tool_name": tool}
        assert d.parse(request).intent is Intent.READ, tool


def test_a_notebook_edit_names_its_notebook():
    request = {
        **REAL_CLAUDE_PRETOOLUSE,
        "tool_name": "NotebookEdit",
        "tool_input": {"notebook_path": "analysis.ipynb", "new_source": "x = 1"},
    }
    assert ClaudeCodeHookDialect().parse(request).paths == ["analysis.ipynb"]


# --- the response half -----------------------------------------------------


def test_claude_is_answered_with_an_explicit_permission_decision():
    """Exit 0 with no decision means "no opinion", which refuses the edit.

    This is the half that made the first fix attempt look like it worked while
    still writing nothing: the hook must *say* allow, not merely not object.
    """
    payload, code = ClaudeCodeHookDialect().render(True, "in scope", [], [])
    assert code == 0
    out = payload["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse"
    assert out["permissionDecision"] == "allow"
    assert out["permissionDecisionReason"] == "in scope"


def test_a_denial_still_exits_zero_so_the_reason_survives():
    """A non-zero status is read as the hook failing, which loses the reason."""
    payload, code = ClaudeCodeHookDialect().render(
        False, "outside this task's scope", [], [{"task": "T-002", "title": "ui", "matched": "src/ui"}]
    )
    assert code == 0, "a refused write is a decision, not a hook malfunction"
    out = payload["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny"
    # The owning task is named, because a denial landing in another task's scope
    # is the signal the decomposition was wrong - not that the agent misbehaved.
    assert "T-002" in out["permissionDecisionReason"]


def test_the_native_dialect_still_mirrors_its_decision_in_the_exit_code():
    """Unchanged for anything already speaking the orchestrator's own protocol."""
    allow, allow_code = HookDialect().render(True, "in scope", [], [])
    deny, deny_code = HookDialect().render(False, "nope", [], [])
    assert (allow["decision"], allow_code) == ("allow", 0)
    assert (deny["decision"], deny_code) == ("deny", 1)


# --- selection -------------------------------------------------------------


def test_an_unknown_dialect_is_refused_rather_than_defaulted():
    """Falling back to the native protocol is what caused the original bug.

    A vendor that does not speak it would have every call denied, silently. An
    error names the problem instead.
    """
    with pytest.raises(ScopeError) as exc:
        dialect("some-future-agent")
    assert "claude-code" in str(exc.value)


def test_adapters_declare_which_dialect_they_speak():
    assert ClaudeCodeAdapter.scope_hook_dialect == "claude-code"
    # Antigravity cannot enforce scope at all, so it stays on the native protocol
    # rather than pretending to a dialect it never uses.
    assert AntigravityAdapter.scope_hook_dialect == "pegasus"


def test_the_runner_passes_the_dialect_to_the_boundary(store, project, agent):
    """The adapter knows the format; the shared boundary has to be told.

    Sniffing the payload instead would put vendor branching back into the one
    command the design keeps free of it.
    """
    from pegasus.adapters import AgentRunner, Capabilities

    import sys

    caps = Capabilities(executable="claude", non_interactive=True, permission_hook=True)
    runner = AgentRunner(store, project, ClaudeCodeAdapter(caps), agent)
    assert runner.scope_hook_command() == [
        # Through this interpreter rather than a bare `pegasus`, which resolves
        # only inside an activated virtualenv. A hook that cannot launch is not a
        # safe failure: for Claude Code, no answer means "no opinion", and the
        # tool call falls through to the default permission rules.
        sys.executable,
        "-m",
        "pegasus",
        "scope",
        "hook",
        "--format",
        "claude-code",
    ]


def test_a_dialect_cannot_change_the_decision():
    """Format is presentation. Both dialects render the same verdict.

    If a vendor format could decide what is allowed, the scope rules would live in
    vendor code - which is the one place they must never be.
    """
    for allowed in (True, False):
        native, _ = HookDialect().render(allowed, "why", [], [])
        claude, _ = ClaudeCodeHookDialect().render(allowed, "why", [], [])
        native_says = native["decision"] == "allow"
        claude_says = claude["hookSpecificOutput"]["permissionDecision"] == "allow"
        assert native_says == claude_says == allowed


# --- the boundary command, end to end --------------------------------------


def test_the_hook_command_speaks_claude_when_told_to(monkeypatch, tmp_path):
    """The whole path: real Claude payload in, a permission decision out."""
    from typer.testing import CliRunner

    from pegasus.cli import app
    from pegasus.db.store import Store
    from pegasus.enums import ScopeMode

    home = tmp_path / "home"
    monkeypatch.setenv("PEGASUS_HOME", str(home))
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)

    store = Store.open(home / "pegasus.db")
    proj = store.create_project("target", repo, "main")
    task = store.create_task(proj.id, "scoped", scope=[("src/**", ScopeMode.WRITE)])
    store.close()

    monkeypatch.setenv("PEGASUS_PROJECT", "target")
    monkeypatch.setenv("PEGASUS_TASK", task.ref)

    request = {
        **REAL_CLAUDE_PRETOOLUSE,
        "cwd": str(repo),
        "tool_input": {"file_path": str(repo / "src" / "in_scope.py")},
    }
    result = CliRunner().invoke(
        app, ["scope", "hook", "--format", "claude-code"], input=json.dumps(request)
    )

    assert result.exit_code == 0, result.output
    decision = json.loads(result.output)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "allow"

    outside = {
        **request,
        "tool_input": {"file_path": str(repo / "docs" / "out_of_scope.md")},
    }
    refused = CliRunner().invoke(
        app, ["scope", "hook", "--format", "claude-code"], input=json.dumps(outside)
    )
    assert refused.exit_code == 0, "a denial is a decision, not a failure"
    assert json.loads(refused.output)["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- who owns a denial -----------------------------------------------------


def _two_tasks(monkeypatch, tmp_path):
    """T-001 may write everything; T-002 may only read. The shape of T-002 on the
    real project, where an analysis task sat beside a task scoped to `**`."""
    from pegasus.db.store import Store
    from pegasus.enums import ScopeMode

    home = tmp_path / "home"
    monkeypatch.setenv("PEGASUS_HOME", str(home))
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    store = Store.open(home / "pegasus.db")
    proj = store.create_project("target", repo, "main")
    store.create_task(proj.id, "writes everything", scope=[("**", ScopeMode.WRITE)])
    reader = store.create_task(proj.id, "analysis", scope=[("**", ScopeMode.READ)])
    store.close()
    monkeypatch.setenv("PEGASUS_PROJECT", "target")
    monkeypatch.setenv("PEGASUS_TASK", reader.ref)
    return repo


def _hook(request: dict) -> dict:
    from typer.testing import CliRunner

    from pegasus.cli import app

    result = CliRunner().invoke(
        app, ["scope", "hook", "--format", "claude-code"], input=json.dumps(request)
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["hookSpecificOutput"]


@pytest.mark.parametrize(
    "command",
    [
        "grep -rc x tests | awk -F: '{s+=$2} END {print s}'",
        'python -c "import fastapi"',
    ],
)
def test_a_refused_command_is_attributed_to_nobody(monkeypatch, tmp_path, command):
    """An opaque escape is refused for what it is, not for where it writes, so no
    task owns it. Matching the command text against `**` named T-001 - a sentence
    matched as if it were a path."""
    repo = _two_tasks(monkeypatch, tmp_path)
    decision = _hook(
        {**REAL_CLAUDE_PRETOOLUSE, "cwd": str(repo), "tool_name": "Bash",
         "tool_input": {"command": command}}
    )

    assert decision["permissionDecision"] == "deny"
    assert "owned by" not in decision["permissionDecisionReason"]


def test_a_denied_path_is_still_attributed_to_its_owner(monkeypatch, tmp_path):
    """The fix narrows attribution to paths; it must not switch it off."""
    repo = _two_tasks(monkeypatch, tmp_path)
    decision = _hook(
        {**REAL_CLAUDE_PRETOOLUSE, "cwd": str(repo),
         "tool_input": {"file_path": str(repo / "src" / "x.py")}}
    )

    assert decision["permissionDecision"] == "deny"
    assert "(owned by T-001)" in decision["permissionDecisionReason"]


def test_a_shell_write_to_a_named_path_is_still_attributed(monkeypatch, tmp_path):
    repo = _two_tasks(monkeypatch, tmp_path)
    decision = _hook(
        {**REAL_CLAUDE_PRETOOLUSE, "cwd": str(repo), "tool_name": "Bash",
         "tool_input": {"command": "echo x > src/x.py"}}
    )

    assert decision["permissionDecision"] == "deny"
    assert "(owned by T-001)" in decision["permissionDecisionReason"]


def test_names_a_path_tells_a_command_from_a_path():
    from pegasus.scope import names_a_path

    assert names_a_path("src/x.py", None)
    assert names_a_path("src/x.py", "echo x > src/x.py")
    assert not names_a_path("awk '{print}'", "awk '{print}'")
    assert not names_a_path("", None)
