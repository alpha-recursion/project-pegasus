from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pegasus import config
from pegasus.adapters import Capabilities, ClaudeCodeAdapter
from pegasus.checkpoint import fold
from pegasus.cli import app
from pegasus.db.store import Store
from pegasus.enums import EventKind, ExitClass, ScopeMode
from pegasus.worktree import WorktreeManager

runner = CliRunner()


@pytest.fixture
def initialized(pegasus_home: Path, git_repo: Path):
    result = runner.invoke(app, ["init", str(git_repo)])
    assert result.exit_code == 0, result.output
    return git_repo


def test_init_registers_the_repo_without_touching_it(pegasus_home: Path, git_repo: Path):
    before = {p.name for p in git_repo.iterdir()}
    result = runner.invoke(app, ["init", str(git_repo)])
    assert result.exit_code == 0, result.output
    assert "registered" in result.output
    # Nothing was written into the target repository.
    assert {p.name for p in git_repo.iterdir()} == before

    store = Store.open(config.db_path())
    project = store.get_project("target")
    assert project.default_branch == "main"
    store.close()


def test_init_refuses_a_non_repository(pegasus_home: Path, tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    result = runner.invoke(app, ["init", str(plain)])
    assert result.exit_code == 1
    assert "not a Git repository" in result.output


def test_init_is_not_repeatable_for_one_repo(initialized: Path):
    result = runner.invoke(app, ["init", str(initialized)])
    assert result.exit_code == 1
    assert "already registered" in result.output


def test_init_records_detected_and_overridden_commands(pegasus_home: Path, git_repo: Path):
    (git_repo / "package.json").write_text(
        json.dumps({"scripts": {"test": "jest"}}), encoding="utf-8"
    )
    result = runner.invoke(app, ["init", str(git_repo), "--lint-cmd", "eslint --max-warnings 0"])
    assert result.exit_code == 0, result.output

    store = Store.open(config.db_path())
    project = store.get_project("target")
    commands = {c.kind.value: (c.command, c.source.value) for c in store.list_verification_commands(project.id)}
    assert commands["TEST"] == ("npm run test", "DETECTED")
    assert commands["LINT"] == ("eslint --max-warnings 0", "CONFIGURED")
    store.close()


def test_task_create_and_list(initialized: Path):
    created = runner.invoke(
        app,
        ["task", "create", "Fix Reports page", "--scope", "src/reports/**", "--max-runtime", "1800"],
    )
    assert created.exit_code == 0, created.output
    assert "T-001" in created.output

    listed = runner.invoke(app, ["task", "list"])
    assert listed.exit_code == 0
    assert "T-001" in listed.output and "DISCOVERED" in listed.output


def test_dependent_task_is_created_blocked(initialized: Path):
    runner.invoke(app, ["task", "create", "backend"])
    runner.invoke(app, ["task", "create", "frontend"])
    result = runner.invoke(
        app,
        ["task", "create", "integration", "--depends-on", "T-001", "--depends-on", "T-002"],
    )
    assert result.exit_code == 0, result.output
    assert "BLOCKED" in result.output

    shown = runner.invoke(app, ["task", "show", "T-003"])
    assert "blocked by: T-001, T-002" in shown.output


def test_task_show_reports_budget_and_scope(initialized: Path):
    runner.invoke(
        app,
        [
            "task",
            "create",
            "budgeted",
            "--scope",
            "src/api/**",
            "--read",
            "src/shared/**",
            "--max-runtime",
            "600",
            "--max-tokens",
            "50000",
        ],
    )
    result = runner.invoke(app, ["task", "show", "T-001"])
    assert result.exit_code == 0, result.output
    assert "600s" in result.output and "50000 tokens" in result.output
    assert "write src/api/**" in result.output
    assert "read  src/shared/**" in result.output


def test_unknown_task_ref_fails(initialized: Path):
    result = runner.invoke(app, ["task", "show", "T-404"])
    assert result.exit_code == 1
    assert "no task" in result.output


def test_agent_registration_records_provider_capacity(initialized: Path):
    result = runner.invoke(
        app,
        ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic",
         "--max-concurrent", "2"],
    )
    assert result.exit_code == 0, result.output
    listed = runner.invoke(app, ["agent", "list"])
    assert "claude" in listed.output and "anthropic/default" in listed.output


# --- the lifecycle commands ------------------------------------------------


def test_checkpoint_refuses_a_task_that_has_never_run(initialized: Path):
    runner.invoke(app, ["task", "create", "reports", "--scope", "src"])
    result = runner.invoke(app, ["checkpoint", "T-001"])
    assert result.exit_code == 1
    assert "no runs to checkpoint" in result.output


def test_checkpoint_recovers_a_task_whose_agent_vanished(initialized: Path):
    """A run left open with no process behind it is the case checkpoints exist for.
    The command notices, says so, and leaves the task resumable."""
    from datetime import datetime, timedelta

    runner.invoke(app, ["task", "create", "reports", "--scope", "src"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    runner.invoke(app, ["workspace", "provision", "T-001", "--no-install"])

    store = Store.open(config.db_path())
    project = store.get_project("target")
    task = store.get_task(project.id, "T-001")
    agent_row = store.get_agent("claude")
    workspace = store.workspace_for_task(task.id)
    run = store.start_run(task.id, agent_row.id, workspace_id=workspace.id)
    store.mark_run_running(run.id, pid=999999)
    stale = (datetime.now().astimezone() - timedelta(hours=1)).isoformat()
    store.conn.execute("UPDATE run SET heartbeat_at = ? WHERE id = ?", (stale, run.id))
    store.close()

    result = runner.invoke(app, ["checkpoint", "T-001"])

    assert result.exit_code == 0, result.output
    assert "no live agent behind it" in result.output
    assert "INTERRUPTED" in result.output


def test_verify_reports_a_project_with_no_checks_rather_than_passing_it(
    pegasus_home: Path, git_repo: Path
):
    """An unconfigured project must not auto-pass every task."""
    runner.invoke(app, ["init", str(git_repo)])
    runner.invoke(app, ["task", "create", "reports", "--scope", "src"])
    runner.invoke(app, ["workspace", "provision", "T-001", "--no-install"])

    result = runner.invoke(app, ["verify", "T-001"])

    assert result.exit_code == 1
    assert "no verification commands" in result.output


def test_baseline_capture_measures_and_records(pegasus_home: Path, git_repo: Path):
    """Capturing is what stops a task being blamed for failures already there."""
    (git_repo / "check.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(git_repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(git_repo), "commit", "-m", "checks"], check=True, capture_output=True
    )
    runner.invoke(app, ["init", str(git_repo), "--test-cmd", f'"{sys.executable}" check.py'])

    result = runner.invoke(app, ["repo", "baseline", "--capture"])

    assert result.exit_code == 0, result.output
    assert "baseline captured" in result.output


def test_approve_refuses_a_task_with_nothing_to_approve(initialized: Path):
    runner.invoke(app, ["task", "create", "reports", "--scope", "src"])
    result = runner.invoke(app, ["task", "approve", "T-001", "--by", "sam"])
    assert result.exit_code == 1
    assert "no review to approve" in result.output


# --- repo inspection -------------------------------------------------------


def test_repo_status_on_a_clean_checkout(initialized: Path):
    result = runner.invoke(app, ["repo", "status"])
    assert result.exit_code == 0, result.output
    assert "main" in result.output and "clean" in result.output


def test_repo_status_reports_dirty_work(initialized: Path):
    (initialized / "scratch.txt").write_text("wip", encoding="utf-8")
    result = runner.invoke(app, ["repo", "status"])
    assert "dirty" in result.output and "scratch.txt" in result.output


def test_repo_log_lists_commits(initialized: Path):
    result = runner.invoke(app, ["repo", "log", "-n", "5"])
    assert result.exit_code == 0, result.output
    assert "initial" in result.output


def test_repo_worktrees_lists_the_main_checkout(initialized: Path):
    result = runner.invoke(app, ["repo", "worktrees"])
    assert result.exit_code == 0, result.output
    assert "main" in result.output


def test_repo_baseline_is_honest_about_being_absent(initialized: Path):
    result = runner.invoke(app, ["repo", "baseline"])
    assert result.exit_code == 1
    assert "no baseline recorded" in result.output
    # Rich wraps long lines, so compare with the wrapping undone.
    assert "pegasus repo baseline --capture" in " ".join(result.output.split())


def test_repo_baseline_reports_a_recorded_one_and_flags_staleness(initialized: Path):
    from pegasus import gitutil

    store = Store.open(config.db_path())
    proj = store.get_project("target")
    store.record_baseline(proj.id, gitutil.head_sha(initialized), failing=["test_legacy"])
    store.close()

    result = runner.invoke(app, ["repo", "baseline"])
    assert result.exit_code == 0, result.output
    assert "1 known-red checks" in result.output
    assert "stale" not in result.output

    # Move the repo on; the baseline no longer describes HEAD.
    (initialized / "later.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "-C", str(initialized), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(initialized), "commit", "-m", "later"], check=True, capture_output=True
    )
    assert "stale" in runner.invoke(app, ["repo", "baseline"]).output


# --- scope enforcement -----------------------------------------------------


def scoped_project(initialized: Path):
    runner.invoke(app, ["task", "create", "backend", "--scope", "src/api"])
    runner.invoke(app, ["task", "create", "frontend", "--scope", "src/ui"])


def test_scope_show_lists_rules(initialized: Path):
    scoped_project(initialized)
    result = runner.invoke(app, ["scope", "show", "T-001"])
    assert result.exit_code == 0, result.output
    assert "src/api" in result.output and "predicted" in result.output


def test_scope_show_warns_when_nothing_is_declared(initialized: Path):
    runner.invoke(app, ["task", "create", "unscoped"])
    result = runner.invoke(app, ["scope", "show", "T-001"])
    assert "no scope declared" in result.output


def test_scope_check_allows_and_denies(initialized: Path):
    scoped_project(initialized)
    allowed = runner.invoke(app, ["scope", "check", "T-001", "src/api/handlers.py"])
    assert allowed.exit_code == 0
    assert "allow" in allowed.output

    denied = runner.invoke(app, ["scope", "check", "T-001", "src/ui/page.tsx"])
    assert denied.exit_code == 1
    assert "deny" in denied.output
    # The useful half: say who does own it.
    assert "owned by T-002" in denied.output


def test_scope_check_records_nothing(initialized: Path):
    scoped_project(initialized)
    runner.invoke(app, ["scope", "check", "T-001", "src/ui/page.tsx"])
    assert "no denied tool calls" in runner.invoke(app, ["scope", "denials"]).output


def _write_scope(title: str) -> list[str]:
    store = Store.open(config.db_path())
    project = store.get_project("target")
    task = next(t for t in store.list_tasks(project.id) if t.title == title)
    globs = sorted(s.path_glob for s in store.list_scope(task.id) if s.mode is ScopeMode.WRITE)
    store.close()
    return globs


def test_a_scope_glob_arrives_literally_from_the_real_command_line(initialized: Path):
    """CliRunner passes arguments directly and never globs them, so only a real
    process exercises the path Windows used to narrow. `notes/*` matches exactly
    one file here - the case that narrowed a scope silently instead of failing."""
    (initialized / "notes").mkdir()
    (initialized / "notes" / "only.txt").write_text("x\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-m", "pegasus", "task", "create", "globbed", "-p", "target",
         "--scope", "notes/*", "--scope", "notes/**"],
        cwd=initialized, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=120,
    )

    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert _write_scope("globbed") == ["notes/*", "notes/**"]


@pytest.mark.skipif(os.name != "nt", reason="POSIX shells expand ~ themselves")
def test_home_still_expands_on_windows_when_globbing_does_not(pegasus_home: Path, monkeypatch, capsys):
    """Switching Click's globbing off also switched off its `~` expansion, which
    Windows shells never do - so `pegasus init ~/repo` stopped working."""
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(sys, "argv", ["pegasus", "init", "~/definitely-not-a-repo-xyz"])

    assert app(standalone_mode=False) == 1
    said = " ".join(capsys.readouterr().err.split())
    assert "definitely-not-a-repo-xyz" in said
    assert "~" not in said


class _PretendWindows:
    """`os` as typer.core sees it, reporting Windows so Click's globbing runs anywhere."""

    name = "nt"

    def __getattr__(self, attr: str):
        return getattr(os, attr)


def test_the_cli_never_globs_its_arguments_on_windows(initialized: Path, monkeypatch):
    (initialized / "notes").mkdir()
    (initialized / "notes" / "only.txt").write_text("x\n", encoding="utf-8")
    monkeypatch.chdir(initialized)
    monkeypatch.setattr("typer.core.os", _PretendWindows())
    # Typer installs its own excepthook process-wide; put pytest's back afterwards.
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)

    argv = ["pegasus", "task", "create", "{}", "-p", "target", "--scope", "notes/*"]
    monkeypatch.setattr(sys, "argv", [a.format("guarded") for a in argv])
    assert app(standalone_mode=False) in (None, 0)

    # The harness genuinely reproduces the bug when globbing is left on, so the
    # assertion below it cannot pass by accident.
    monkeypatch.setattr(sys, "argv", [a.format("unguarded") for a in argv])
    assert app(standalone_mode=False, windows_expand_args=True) in (None, 0)

    assert _write_scope("guarded") == ["notes/*"]
    assert [Path(g).as_posix() for g in _write_scope("unguarded")] == ["notes/only.txt"]


def test_scope_hook_allows_an_in_scope_write(initialized: Path):
    scoped_project(initialized)
    request = json.dumps({"task": "T-001", "intent": "write", "paths": ["src/api/a.py"]})
    result = runner.invoke(app, ["scope", "hook"], input=request)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["decision"] == "allow"
    assert payload["results"][0]["matched"] == "src/api"


def test_scope_hook_denies_and_names_the_owner(initialized: Path):
    scoped_project(initialized)
    request = json.dumps({"task": "T-001", "intent": "write", "paths": ["src/ui/page.tsx"]})
    result = runner.invoke(app, ["scope", "hook"], input=request)

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["decision"] == "deny"
    assert payload["owners"][0]["task"] == "T-002"


def test_scope_hook_denies_the_whole_call_for_one_bad_path(initialized: Path):
    scoped_project(initialized)
    request = json.dumps(
        {"task": "T-001", "paths": ["src/api/ok.py", "src/ui/bad.tsx"], "intent": "write"}
    )
    result = runner.invoke(app, ["scope", "hook"], input=request)

    payload = json.loads(result.output)
    assert result.exit_code == 1
    assert payload["decision"] == "deny"
    assert [r["allowed"] for r in payload["results"]] == [True, False]


def test_scope_hook_rejects_malformed_requests(initialized: Path):
    for body in ["not json at all", json.dumps({"paths": ["a.py"]}), json.dumps({"task": "T-001"})]:
        result = runner.invoke(app, ["scope", "hook"], input=body)
        assert result.exit_code == 1
        assert json.loads(result.output)["decision"] == "deny"


def test_scope_hook_denies_an_unknown_task(initialized: Path):
    result = runner.invoke(
        app, ["scope", "hook"], input=json.dumps({"task": "T-404", "paths": ["a.py"]})
    )
    assert result.exit_code == 1
    assert json.loads(result.output)["decision"] == "deny"


def test_denials_report_surfaces_the_decomposition_signal(initialized: Path):
    scoped_project(initialized)
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )

    store = Store.open(config.db_path())
    proj = store.get_project("target")
    task = store.get_task(proj.id, "T-001")
    run = store.start_run(task.id, store.get_agent("claude").id)
    store.close()

    for path in ("src/ui/page.tsx", "src/ui/table.tsx"):
        runner.invoke(
            app,
            ["scope", "hook"],
            input=json.dumps({"task": "T-001", "paths": [path], "run": run.id}),
        )

    result = runner.invoke(app, ["scope", "denials"])
    assert result.exit_code == 0, result.output
    assert "src/ui/page.tsx" in result.output
    assert "T-001 reached into T-002's scope 2x" in result.output


# --- run log and budgets ---------------------------------------------------


def seeded_run(initialized: Path):
    """A task with one run that recorded a little of everything."""
    from pegasus.events import RunRecorder

    runner.invoke(app, ["task", "create", "reports", "--max-tokens", "1000"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    store = Store.open(config.db_path())
    proj = store.get_project("target")
    task = store.get_task(proj.id, "T-001")
    run = store.start_run(task.id, store.get_agent("claude").id, pid=99)

    recorder = RunRecorder(store, run)
    recorder.file_edited("src/api.py", insertions=10, deletions=2)
    recorder.decision("kept the legacy column", rationale="reports read it", rejected=["drop it"])
    recorder.blocker("needs a live key")
    recorder.usage(input_tokens=300, output_tokens=100, cost=0.01)
    store.close()
    return run


def test_task_events_reads_as_a_narrative(initialized: Path):
    seeded_run(initialized)
    result = runner.invoke(app, ["task", "events", "T-001"])

    assert result.exit_code == 0, result.output
    assert "FILE_EDITED" in result.output and "src/api.py" in result.output
    assert "kept the legacy column" in result.output
    assert "1 decisions" in result.output and "1 blockers" in result.output


def test_task_events_is_honest_about_a_task_with_no_runs(initialized: Path):
    runner.invoke(app, ["task", "create", "untouched"])
    result = runner.invoke(app, ["task", "events", "T-001"])
    assert "no runs yet" in result.output


def test_handoff_and_continue_refuse_a_task_without_a_checkpoint(initialized: Path):
    """Run N+1 must never be started from an invented handoff."""
    runner.invoke(app, ["task", "create", "untouched", "--scope", "src/**"])

    handoff = runner.invoke(app, ["handoff", "T-001"])
    continued = runner.invoke(app, ["continue", "T-001", "--agent", "missing"])

    assert handoff.exit_code == 1
    assert continued.exit_code == 1
    assert "no checkpoint" in handoff.output
    assert "no checkpoint" in continued.output


def test_continue_starts_run_n_plus_one_with_a_different_agent(initialized: Path, monkeypatch):
    """A handoff is the same task's next run, not a second task or subsystem."""
    from pegasus import cli

    class FakeContinuationAdapter(ClaudeCodeAdapter):
        def __init__(self):
            super().__init__(
                Capabilities(
                    executable=sys.executable,
                    flags={"print": "--print"},
                    non_interactive=True,
                    stream_json=True,
                    permission_hook=True,
                )
            )

        def build_command(self, ctx):
            return [
                sys.executable,
                str(Path(__file__).with_name("fake_agent.py")),
                "--script",
                "real_edit",
                ctx.prompt,
            ]

    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    runner.invoke(
        app, ["agent", "register", "antigravity", "--adapter", "antigravity", "--provider", "google"]
    )
    store = Store.open(config.db_path())
    project = store.get_project("target")
    task = store.create_task(project.id, "reports", scope=[("src/**", ScopeMode.WRITE)])
    workspace = WorktreeManager(store, project).acquire(task, install=False).workspace
    first = store.start_run(task.id, store.get_agent("claude").id, workspace_id=workspace.id)
    store.finish_run(first.id, ExitClass.QUOTA_LIMIT, "quota exhausted")
    fold(store, store.get_task_by_id(task.id), store.get_run(first.id))
    store.close()

    monkeypatch.setattr(cli, "_adapter_for", lambda _store, _agent: FakeContinuationAdapter())
    result = runner.invoke(app, ["continue", "T-001", "--agent", "antigravity", "--no-install"])

    store = Store.open(config.db_path())
    runs = store.list_runs(task.id)
    store.close()
    # There are no configured verification commands in `initialized`, so the
    # command correctly stops at TEST_FAILURE after the successful fake run.
    assert result.exit_code == 1, result.output
    assert "inspected T-001" in result.output
    assert [run.attempt for run in runs] == [1, 2]
    assert runs[1].agent_id != runs[0].agent_id


def test_budget_show_reports_the_effective_budget(initialized: Path):
    seeded_run(initialized)
    result = runner.invoke(app, ["budget", "show", "T-001"])

    assert result.exit_code == 0, result.output
    assert "tokens     : 1000" in result.output
    assert "400" in result.output  # spent by the seeded run


def test_budget_show_flags_exhausted_retries(initialized: Path):
    from pegasus.enums import ExitClass

    runner.invoke(app, ["task", "create", "looping", "--max-retries", "0"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    store = Store.open(config.db_path())
    proj = store.get_project("target")
    task = store.get_task(proj.id, "T-001")
    run = store.start_run(task.id, store.get_agent("claude").id)
    store.finish_run(run.id, ExitClass.CRASH)
    store.close()

    assert "cap is 0" in runner.invoke(app, ["budget", "show", "T-001"]).output


def test_budget_status_shows_a_live_scheduler(initialized: Path):
    seeded_run(initialized)
    result = runner.invoke(app, ["budget", "status"])

    assert result.exit_code == 0, result.output
    assert "scheduling live" in result.output
    assert "anthropic/default" in result.output


def test_budget_status_explains_a_halt(initialized: Path):
    from pegasus.enums import ExitClass

    runner.invoke(app, ["task", "create", "broken"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    store = Store.open(config.db_path())
    proj = store.get_project("target")
    store.set_setting("max_consecutive_failures", 1)
    task = store.get_task(proj.id, "T-001")
    run = store.start_run(task.id, store.get_agent("claude").id)
    store.finish_run(run.id, ExitClass.AUTH_ERROR)
    store.close()

    result = runner.invoke(app, ["budget", "status"])
    assert "scheduling halted" in result.output


# --- adapters and running --------------------------------------------------


def test_agent_adapters_lists_registered_keys(initialized: Path):
    result = runner.invoke(app, ["agent", "adapters"])
    assert result.exit_code == 0
    assert "claude_code" in result.output


def test_agent_register_rejects_an_unknown_adapter(initialized: Path):
    result = runner.invoke(
        app, ["agent", "register", "x", "--adapter", "nope", "--provider", "anthropic"]
    )
    assert result.exit_code == 1
    assert "unknown adapter" in result.output


def test_agent_register_records_discovered_capabilities(initialized: Path):
    result = runner.invoke(
        app,
        ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"],
    )
    assert result.exit_code == 0, result.output

    store = Store.open(config.db_path())
    caps = store.get_agent("claude").capabilities
    store.close()
    # Probed, not assumed: either the flags were found or they are explicitly absent.
    assert "flags" in caps and "discovered_at" in caps


def test_agent_discover_refreshes_capabilities(initialized: Path):
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    result = runner.invoke(app, ["agent", "discover", "claude"])
    assert result.exit_code == 0, result.output
    assert "discovered" in result.output


def test_run_provisions_a_worktree_for_a_task_that_has_none(initialized: Path):
    """Provisioning is a prerequisite the orchestrator owns, not a step the user
    has to remember. Whatever happens to the run afterwards, the worktree exists."""
    runner.invoke(app, ["task", "create", "reports", "--scope", "src"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )

    # --dry-run: provisioning happens in `prepare`, before the launch, so this
    # exercises the new behaviour without spawning a real agent. A test that
    # launched the installed Claude Code would make live API calls and took 98
    # seconds when it did.
    result = runner.invoke(app, ["run", "T-001", "--no-install", "--dry-run"])

    store = Store.open(config.db_path())
    task = store.get_task(store.get_project("target").id, "T-001")
    assert store.workspace_for_task(task.id) is not None, result.output
    store.close()


def test_run_can_be_told_not_to_provision(initialized: Path):
    """Kept as an option: creating a branch, a checkout and running installs is a
    side effect somebody may want to withhold."""
    runner.invoke(app, ["task", "create", "reports", "--scope", "src"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )

    result = runner.invoke(app, ["run", "T-001", "--no-provision"])

    assert result.exit_code == 1
    assert "no workspace" in result.output


def test_run_refuses_an_unscoped_task(initialized: Path):
    runner.invoke(app, ["task", "create", "unscoped"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    runner.invoke(app, ["workspace", "provision", "T-001", "--no-install"])
    result = runner.invoke(app, ["run", "T-001"])
    assert result.exit_code == 1
    assert "no file scope" in result.output


def test_run_dry_run_shows_the_command_and_prompt(initialized: Path):
    runner.invoke(app, ["task", "create", "reports", "--scope", "src"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    runner.invoke(app, ["workspace", "provision", "T-001", "--no-install"])

    result = runner.invoke(app, ["run", "T-001", "--dry-run"])
    if result.exit_code == 1 and "cannot enforce" in result.output:
        pytest.skip("installed Claude Code cannot enforce scope; nothing to dry-run")

    assert result.exit_code == 0, result.output
    # Rich wraps long lines (the CLI path alone can fill one), so undo the wrapping.
    assert "scope hook" in " ".join(result.output.split())  # enforcement is wired into the launch
    # Argument-free: the hook reads its context from the environment, so a
    # project name with a space cannot split into two arguments.
    assert "--project" not in result.output.split("prompt")[0]
    assert "You may edit only these paths" in result.output
    assert "src" in result.output


def test_scope_hook_takes_its_context_from_the_environment(initialized: Path, monkeypatch):
    """A vendor hook format has nowhere to put the run id, so the runner exports it
    and the hook reads it back - otherwise denials attach to no run at all."""
    from pegasus.enums import ScopeMode

    runner.invoke(app, ["task", "create", "backend", "--scope", "src"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    store = Store.open(config.db_path())
    proj = store.get_project("target")
    task = store.get_task(proj.id, "T-001")
    run = store.start_run(task.id, store.get_agent("claude").id)
    store.close()

    monkeypatch.setenv("PEGASUS_PROJECT", "target")
    monkeypatch.setenv("PEGASUS_TASK", "T-001")
    monkeypatch.setenv("PEGASUS_RUN", str(run.id))

    result = runner.invoke(app, ["scope", "hook"], input=json.dumps({"paths": ["docs/x.md"]}))
    assert result.exit_code == 1
    assert json.loads(result.output)["decision"] == "deny"

    store = Store.open(config.db_path())
    denials = store.scope_denials(store.get_project("target").id)
    store.close()
    # Attributed to the run, which is what makes it foldable into a checkpoint.
    assert len(denials) == 1 and denials[0].run_id == run.id


def test_a_decision_made_inside_a_run_is_recorded_once(initialized: Path, monkeypatch):
    """`RunRecorder.decision` writes the `decision` row itself. The command used
    to insert one as well, so every decision an agent recorded was stored twice -
    and harvest turned both into memory."""
    runner.invoke(app, ["task", "create", "backend", "--scope", "src"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    store = Store.open(config.db_path())
    task = store.get_task(store.get_project("target").id, "T-001")
    run = store.start_run(task.id, store.get_agent("claude").id)
    store.close()

    monkeypatch.setenv("PEGASUS_PROJECT", "target")
    monkeypatch.setenv("PEGASUS_TASK", "T-001")
    monkeypatch.setenv("PEGASUS_RUN", str(run.id))

    result = runner.invoke(app, ["task", "decide", "used a cursor", "--why", "40M rows"])
    assert result.exit_code == 0, result.output

    store = Store.open(config.db_path())
    decisions = store.list_decisions(task.id)
    events = [e for e in store.list_events(run.id) if e.kind == EventKind.DECISION.value]
    store.close()
    assert [(d.statement, d.run_id) for d in decisions] == [("used a cursor", run.id)]
    assert len(events) == 1


def test_a_decision_made_outside_a_run_is_recorded_once(initialized: Path, monkeypatch):
    runner.invoke(app, ["task", "create", "backend", "--scope", "src"])
    monkeypatch.delenv("PEGASUS_RUN", raising=False)

    result = runner.invoke(app, ["task", "decide", "used a cursor", "--task", "T-001"])
    assert result.exit_code == 0, result.output

    store = Store.open(config.db_path())
    task = store.get_task(store.get_project("target").id, "T-001")
    decisions = store.list_decisions(task.id)
    store.close()
    assert [(d.statement, d.run_id) for d in decisions] == [("used a cursor", None)]


# ---------------------------------------------------------------------------
# graph: dependencies and conflicts in one structure
# ---------------------------------------------------------------------------


def test_creating_a_task_reports_the_conflict_it_introduces(initialized: Path):
    """Inserting a node re-runs conflict analysis against everything in flight."""
    runner.invoke(app, ["task", "create", "backend", "--scope", "src/api/**"])
    created = runner.invoke(app, ["task", "create", "refactor", "--scope", "src/api/handlers.py"])
    assert created.exit_code == 0, created.output
    assert "conflicts with T-001" in created.output


def test_graph_conflicts_reports_the_overlapping_globs(initialized: Path):
    runner.invoke(app, ["task", "create", "backend", "--scope", "src/api/**"])
    runner.invoke(app, ["task", "create", "refactor", "--scope", "src/api/handlers.py"])

    result = runner.invoke(app, ["graph", "conflicts"])
    assert result.exit_code == 1  # unresolved conflicts are a non-zero answer
    assert "T-001 <-> T-002" in result.output
    assert "src/api/**" in result.output and "src/api/handlers.py" in result.output


def test_graph_resolve_orders_the_pair_without_touching_scope(initialized: Path):
    runner.invoke(app, ["task", "create", "backend", "--scope", "src/api/**"])
    runner.invoke(app, ["task", "create", "refactor", "--scope", "src/api/handlers.py"])

    resolved = runner.invoke(app, ["graph", "resolve", "T-001", "T-002"])
    assert resolved.exit_code == 0, resolved.output

    shown = runner.invoke(app, ["task", "show", "T-002"])
    assert "blocked by: T-001" in shown.output
    # The declared scope is exactly what was typed; resolving widened nothing.
    assert "write src/api/handlers.py" in shown.output.replace("  ", " ")

    after = runner.invoke(app, ["graph", "conflicts"])
    assert after.exit_code == 0
    assert "serialized" in after.output


def test_task_depend_refuses_a_cycle_and_names_the_path(initialized: Path):
    runner.invoke(app, ["task", "create", "a", "--scope", "src/a.py"])
    runner.invoke(app, ["task", "create", "b", "--scope", "src/b.py"])
    assert runner.invoke(app, ["task", "depend", "T-001", "T-002"]).exit_code == 0

    result = runner.invoke(app, ["task", "depend", "T-002", "T-001"])
    assert result.exit_code == 1
    assert "cycle" in result.output
    assert "T-001" in result.output and "T-002" in result.output


def test_graph_show_lists_dependencies_and_conflicts(initialized: Path):
    runner.invoke(app, ["task", "create", "a", "--scope", "src/a.py"])
    runner.invoke(app, ["task", "create", "b", "--scope", "src/b.py", "--depends-on", "T-001"])
    result = runner.invoke(app, ["graph", "show"])
    assert result.exit_code == 0, result.output
    assert "T-001" in result.output and "T-002" in result.output


def test_propose_enters_discovered_and_needs_promotion(initialized: Path):
    runner.invoke(app, ["task", "create", "parent", "--scope", "src/a.py"])
    proposed = runner.invoke(
        app, ["task", "propose", "found a bug", "--from", "T-001", "--scope", "src/bug.py"]
    )
    assert proposed.exit_code == 0, proposed.output
    assert "spawned by: T-001" in proposed.output

    shown = runner.invoke(app, ["task", "show", "T-002"])
    assert "DISCOVERED" in shown.output

    promoted = runner.invoke(app, ["task", "promote", "T-002"])
    assert promoted.exit_code == 0, promoted.output
    assert "READY" in promoted.output


def test_a_proposal_without_scope_cannot_be_promoted(initialized: Path):
    runner.invoke(app, ["task", "create", "parent", "--scope", "src/a.py"])
    runner.invoke(app, ["task", "propose", "vague", "--from", "T-001"])
    result = runner.invoke(app, ["task", "promote", "T-002"])
    assert result.exit_code == 1
    assert "no file scope" in result.output


# ---------------------------------------------------------------------------
# reconcile: the database against reality
# ---------------------------------------------------------------------------


def test_reconcile_closes_an_abandoned_run_and_reports_it(initialized: Path):
    from datetime import datetime, timedelta

    from pegasus.enums import RunState, TaskState

    runner.invoke(app, ["task", "create", "backend", "--scope", "src/**"])
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )

    store = Store.open(config.db_path())
    proj = store.get_project("target")
    task = store.get_task(proj.id, "T-001")
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, store.get_agent("claude").id)
    store.mark_run_running(run.id, pid=999999)
    store.set_task_state(task.id, TaskState.RUNNING)
    when = (datetime.now().astimezone() - timedelta(hours=1)).isoformat(timespec="seconds")
    store.conn.execute("UPDATE run SET heartbeat_at = ? WHERE id = ?", (when, run.id))
    store.close()

    result = runner.invoke(app, ["reconcile"])
    assert result.exit_code == 0, result.output
    assert "closed as CRASH" in result.output

    store = Store.open(config.db_path())
    proj = store.get_project("target")
    reconciled = store.get_task(proj.id, "T-001")
    assert reconciled.state is TaskState.INTERRUPTED
    assert store.get_run(run.id).state is RunState.FINISHED
    store.close()


def test_reconcile_says_so_when_there_is_nothing_to_repair(initialized: Path):
    runner.invoke(app, ["task", "create", "backend", "--scope", "src/**"])
    result = runner.invoke(app, ["reconcile"])
    assert result.exit_code == 0, result.output
    assert "nothing to repair" in result.output


# ---------------------------------------------------------------------------
# integrate: the second gate
# ---------------------------------------------------------------------------


def test_integrate_status_reports_an_untouched_branch(initialized: Path):
    result = runner.invoke(app, ["integrate", "--status"])
    assert result.exit_code == 0, result.output
    assert "pegasus/integration" in result.output
    assert "not created yet" in result.output


def test_integrate_refuses_a_task_with_no_branch(initialized: Path):
    runner.invoke(app, ["task", "create", "reports", "--scope", "src/**"])
    result = runner.invoke(app, ["integrate", "T-001"])
    assert result.exit_code == 1
    assert "no branch" in result.output


# ---------------------------------------------------------------------------
# memory: what the repository cannot answer
# ---------------------------------------------------------------------------


def test_memory_add_and_search(initialized: Path):
    added = runner.invoke(
        app,
        ["memory", "add", "report totals are computed asynchronously",
         "--kind", "DECISION", "--detail", "the synchronous version timed out"],
    )
    assert added.exit_code == 0, added.output

    found = runner.invoke(app, ["memory", "search", "report totals"])
    assert found.exit_code == 0, found.output
    assert "computed asynchronously" in found.output


def test_memory_add_surfaces_a_contradiction_rather_than_resolving_it(initialized: Path):
    runner.invoke(app, ["memory", "add", "report totals are computed synchronously in the handler"])
    second = runner.invoke(
        app, ["memory", "add", "report totals are computed asynchronously in the handler"]
    )
    assert second.exit_code == 0, second.output
    assert "contradicts" in second.output

    conflicts = runner.invoke(app, ["memory", "conflicts"])
    assert conflicts.exit_code == 1  # an unresolved contradiction is a non-zero answer
    assert "synchronously" in conflicts.output and "asynchronously" in conflicts.output


def test_memory_cannot_be_attributed_to_an_unverified_task(initialized: Path):
    runner.invoke(app, ["task", "create", "reports", "--scope", "src/**"])
    result = runner.invoke(
        app, ["memory", "add", "chose async jobs", "--task", "T-001"]
    )
    assert result.exit_code == 1
    assert "never mid-run" in result.output


def test_a_revoked_memory_leaves_the_live_listing(initialized: Path):
    runner.invoke(app, ["memory", "add", "the CSV export writes CRLF"])
    revoked = runner.invoke(app, ["memory", "revoke", "1", "--reason", "fixed at the source"])
    assert revoked.exit_code == 0, revoked.output

    live = runner.invoke(app, ["memory", "list"])
    assert "no memory recorded" in live.output
    # Revoked, never deleted: the belief and why it was dropped are both facts.
    everything = runner.invoke(app, ["memory", "list", "--revoked"])
    assert "CRLF" in everything.output and "fixed at the source" in everything.output


# ---------------------------------------------------------------------------
# plan and schedule
# ---------------------------------------------------------------------------


def test_schedule_shows_the_frontier_and_why_the_rest_waits(initialized: Path):
    """"Nothing started" with no explanation is what makes an orchestrator
    impossible to trust."""
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    runner.invoke(app, ["task", "create", "backend", "--scope", "src/backend.py"])
    runner.invoke(
        app, ["task", "create", "integration", "--scope", "src/int.py", "--depends-on", "T-001"]
    )
    runner.invoke(app, ["task", "promote", "T-001"])

    result = runner.invoke(app, ["schedule"])
    assert result.exit_code == 0, result.output
    assert "T-001" in result.output
    assert "T-002" in result.output and "waits for T-001" in result.output


def test_schedule_refuses_while_the_breaker_is_tripped(initialized: Path):
    store = Store.open(config.db_path())
    store.set_setting("max_consecutive_failures", 0)
    store.close()
    result = runner.invoke(app, ["schedule"])
    assert result.exit_code == 1
    assert "halted" in result.output


def test_an_unpromoted_task_never_schedules_itself(initialized: Path):
    """Promotion is the boundary: work a person has not accepted does not run."""
    runner.invoke(
        app, ["agent", "register", "claude", "--adapter", "claude_code", "--provider", "anthropic"]
    )
    runner.invoke(app, ["task", "create", "backend", "--scope", "src/backend.py"])
    result = runner.invoke(app, ["schedule"])
    assert result.exit_code == 1
    assert "nothing can start" in result.output
