"""The shell boundary: what an agent can and cannot do by running a command.

Before this existed, `Edit|MultiEdit|NotebookEdit|Write` were the only tools the
scope hook was asked about, and `Bash` was not among them. That is not a gap in
coverage, it is a gap in the boundary: `echo x > ../outside` writes a file exactly
as an Edit does, and nothing consulted `ScopeEnforcer` about it. It was verified
open against the real Claude Code 2.1.236 - with the old matcher, an agent asked
to write outside its workspace did so, and the hook was never called.

What these tests pin down is deliberately in two halves, because the guarantee is
in two halves:

  * **what the boundary now refuses** - a write whose target is visible in the
    command text, in scope terms rather than in string terms;
  * **what it explicitly does not claim** - a program's internal writes are not
    visible to any amount of shell parsing, and a test that asserted otherwise
    would be encoding a promise the code cannot keep.

The second half matters as much as the first. `test_an_unbounded_program_is_not
_claimed_to_be_safe` exists so that nobody reads this file and concludes the
worktree is sandboxed.
"""

from __future__ import annotations

import pytest

from pegasus import shellscope
from pegasus.enums import EventKind, ScopeMode
from pegasus.scope import ScopeEnforcer
from pegasus.shellscope import ShellPolicy

W = ScopeMode.WRITE


# ---------------------------------------------------------------------------
# The analysis: what a command was seen to do
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command,expected",
    [
        # A redirect is a write whatever ran in front of it.
        ("echo hello > src/new.py", ["src/new.py"]),
        ("echo hello >> src/new.py", ["src/new.py"]),
        ("cat a.py > ../escaped.py", ["../escaped.py"]),
        # Copy and move write to their destination, not their source.
        ("cp src/a.py /tmp/b.py", ["/tmp/b.py"]),
        ("mv src/a.py ../b.py", ["../b.py"]),
        # Remove writes to everything it names.
        ("rm -rf src docs", ["src", "docs"]),
        # In-place editing is a write; streaming is not.
        ("sed -i s/a/b/ src/x.py", ["src/x.py"]),
        ("sed s/a/b/ src/x.py", []),
    ],
)
def test_a_visible_write_target_is_found(command, expected):
    assert shellscope.analyze(command).writes == expected


def test_a_file_descriptor_redirect_is_not_a_file():
    """`2>&1` redirects a descriptor, not a path.

    Reading `1` as a filename would deny every command that merges stderr into
    stdout, which is most commands an agent runs.
    """
    analysis = shellscope.analyze("pytest -q 2>&1")
    assert analysis.writes == []


@pytest.mark.parametrize(
    "command",
    [
        "find frontend -maxdepth 2 -type d 2>/dev/null",
        "pytest -q > /dev/null 2>&1",
        "dir > NUL",
        "dir > nul",
    ],
)
def test_a_redirect_to_the_null_device_is_not_a_write(command):
    """Discarding output can never leak or damage anything regardless of the
    task's scope, so `2>/dev/null` - one of the most common shell idioms there
    is - must not be judged as a write. This shipped once: it denied an agent's
    entire command over a redirect that wrote nothing real anywhere."""
    assert shellscope.analyze(command).writes == []


def test_each_command_in_a_chain_is_judged_separately():
    """A separator starts a new command; the whole line is not one program."""
    analysis = shellscope.analyze("ls -la && echo x > out.txt && rm y.txt")
    assert analysis.writes == ["out.txt", "y.txt"]


def test_a_read_only_line_is_the_only_positive_claim():
    assert shellscope.analyze("ls -la && cat src/a.py | grep foo").read_only
    assert shellscope.analyze("git status").read_only
    assert not shellscope.analyze("pytest -q").read_only


@pytest.mark.parametrize(
    "command",
    [
        'python -c "import os; open(\'/etc/x\', \'w\')"',
        'python3 -c "print(1)"',
        'node -e "require(\'fs\').writeFileSync(\'/x\', \'\')"',
        'bash -c "echo x > /y"',
        'sh -c "echo x"',
        'powershell -Command "rm x"',
        'perl -e "unlink q(x)"',
        "awk 'BEGIN{print > \"/tmp/x\"}'",
        "eval something",
        "xargs rm",
    ],
)
def test_an_interpreter_given_inline_code_is_opaque(command):
    """The escape hatch, named as one.

    These are the commands whose entire purpose is that the shell text does not
    say what they do. Nothing static can bound them, so they are reported as
    opaque rather than guessed at.
    """
    assert shellscope.analyze(command).of("opaque")


def test_an_interpreter_running_a_script_is_not_opaque():
    """`python -c` and `python script.py` are different questions.

    Refusing both would refuse running the project's own tooling, and the flag is
    the only thing that distinguishes an argument-borne program from a file.
    """
    analysis = shellscope.analyze("python manage.py migrate")
    assert not analysis.of("opaque")
    assert analysis.of("unbounded")


def test_a_program_name_cannot_hide_behind_a_path():
    """`/usr/bin/python -c` is still `python -c`.

    A table keyed on bare names is trivially defeated by an absolute path, so the
    lookup reduces the name first, and drops a Windows executable suffix.

    The Windows forms tested are the ones that actually *run*: quoted, or with
    forward slashes. An unquoted `C:\\Python\\python.exe` is not a third form to
    handle - the tokenizer consumes those backslashes exactly as a POSIX shell
    does, so what reaches the boundary is what the shell would have tried to
    execute, and that is not a Python interpreter either.
    """
    assert shellscope.analyze('/usr/bin/python3 -c "x"').of("opaque")
    assert shellscope.analyze('"C:\\Python\\python.exe" -c "x"').of("opaque")
    assert shellscope.analyze('C:/Python/python.exe -c "x"').of("opaque")


def test_an_unparseable_command_is_opaque_rather_than_ignored():
    """We know that we know nothing about it, which is not the same as harmless."""
    analysis = shellscope.analyze('echo "unterminated')
    assert analysis.parse_error
    assert analysis.of("opaque")


def test_a_reading_git_subcommand_is_not_a_write():
    for command in ("git status", "git diff HEAD", "git log --oneline", "git show x"):
        assert not shellscope.analyze(command).of("git-write")


def test_a_mutating_git_subcommand_is_a_write():
    for command in ("git add .", "git commit -m x", "git checkout main", "git push"):
        assert shellscope.analyze(command).of("git-write")


# ---------------------------------------------------------------------------
# The decision: what the boundary does with the analysis
# ---------------------------------------------------------------------------


@pytest.fixture
def enforcer(store, tmp_path):
    """A task scoped to `src/**` and nothing else."""
    project = store.create_project("p", tmp_path, "main")
    task = store.create_task(project.id, "T", objective="o")
    store.add_scope(task.id, "src/**", W)
    return ScopeEnforcer(store, task, workspace_root=tmp_path, shell_policy=ShellPolicy.GUARDED)


def test_a_shell_write_inside_scope_is_allowed(enforcer):
    assert enforcer.check_command("echo hello > src/new.py").allowed


def test_a_shell_write_outside_scope_is_denied(enforcer):
    """Scenario 2: the case the boundary existed to prevent and did not."""
    decision = enforcer.check_command("echo hello > docs/new.md")
    assert not decision.allowed
    assert "docs/new.md" in decision.path


def test_a_shell_write_escaping_the_workspace_is_denied(enforcer):
    """Scenario 3/4: `..` is refused by ScopePolicy, not by a second rule here."""
    decision = enforcer.check_command("echo escaped > ../ESCAPED.txt")
    assert not decision.allowed
    assert "escapes the workspace" in decision.reason


def test_an_absolute_path_outside_the_workspace_is_denied(enforcer):
    decision = enforcer.check_command("cp src/a.py /etc/passwd")
    assert not decision.allowed


def test_an_absolute_path_inside_the_workspace_is_normalized_not_refused(enforcer, tmp_path):
    """An agent reporting its own worktree absolutely is in scope, not escaping.

    This is the same normalization an Edit gets; a shell path must not be judged
    by different rules than a tool path, or the boundary has two answers for one
    question.
    """
    target = str(tmp_path / "src" / "ok.py").replace("\\", "/")
    assert enforcer.check_command(f"echo x > {target}").allowed


def test_an_interpreter_escape_is_denied_under_the_default_policy(enforcer):
    """Scenario 5: the write is performed through Python/Node/PowerShell.

    Nothing can read where `python -c` writes, so the only honest answers are
    "refuse it" or "admit the boundary is advisory". The default refuses.
    """
    decision = enforcer.check_command('python -c "open(\'/tmp/x\',\'w\')"')
    assert not decision.allowed
    assert "supplied as an argument" in decision.reason


def test_mutating_git_is_denied_because_pegasus_commits(enforcer):
    """Scenario 6: git operations.

    Not a special case bolted on - it routes through `ScopePolicy` and lands on
    the `.git/**` floor in ALWAYS_DENY. The pipeline commits a task's in-scope
    work, and an agent committing for itself walks past the gate that decides
    what the task actually changed.
    """
    assert not enforcer.check_command("git add . && git commit -m x").allowed
    assert enforcer.check_command("git status --short").allowed


def test_an_unbounded_program_is_not_claimed_to_be_safe(enforcer):
    """The residual limitation, asserted so it cannot be forgotten.

    `pytest` may write anywhere; the command text does not say where, and no
    amount of parsing will make it say. Under the default policy it is allowed,
    because refusing it means the agent cannot run the project's tests - so this
    is a documented gap, not an oversight, and `strict` is the policy that closes
    it at that cost.
    """
    assert enforcer.check_command("pytest -q").allowed
    assert shellscope.analyze("pytest -q").of("unbounded")

    strict = ScopeEnforcer(
        enforcer.store,
        enforcer.task,
        workspace_root=enforcer.workspace_root,
        shell_policy=ShellPolicy.STRICT,
    )
    assert not strict.check_command("pytest -q").allowed


def test_turning_the_policy_off_restores_the_old_behaviour(enforcer):
    """`off` exists so the previous behaviour is a choice, not an accident."""
    off = ScopeEnforcer(
        enforcer.store,
        enforcer.task,
        workspace_root=enforcer.workspace_root,
        shell_policy=ShellPolicy.OFF,
    )
    assert off.check_command("echo x > ../anywhere.txt").allowed


def test_an_unreadable_policy_setting_does_not_widen_the_boundary(store, tmp_path):
    """A typo in a setting must fail closed.

    Falling back to `off` would mean one bad character in a settings row silently
    removed the shell boundary, which is the failure mode this whole module
    exists to prevent.
    """
    project = store.create_project("p", tmp_path, "main")
    task = store.create_task(project.id, "T", objective="o")
    store.add_scope(task.id, "src/**", W)
    store.set_setting("shell_policy", "nonsense")

    enforcer = ScopeEnforcer.for_task(store, task)
    assert enforcer.shell_policy is ShellPolicy.GUARDED


def test_a_shell_denial_is_recorded_like_any_other(store, tmp_path):
    """A denial reaches the run log, so a checkpoint and the decomposition report
    both see it. Where the agent reached from does not change what it means."""
    project = store.create_project("p", tmp_path, "main")
    task = store.create_task(project.id, "T", objective="o")
    store.add_scope(task.id, "src/**", W)
    agent = _an_agent(store)
    run = store.start_run(task.id, agent.id)

    enforcer = ScopeEnforcer(store, task, workspace_root=tmp_path, run_id=run.id)
    assert not enforcer.enforce_command("echo x > ../out.txt").allowed

    denials = [e for e in store.list_events(run.id) if e.kind == EventKind.SCOPE_DENIED.value]
    assert len(denials) == 1
    assert denials[0].payload["tool"] == "Bash"
    assert "echo x" in denials[0].payload["command"]


def test_a_command_is_truncated_before_it_is_recorded(store, tmp_path):
    """A checkpoint has to fit in a prompt, and a command line has no length limit."""
    project = store.create_project("p", tmp_path, "main")
    task = store.create_task(project.id, "T", objective="o")
    store.add_scope(task.id, "src/**", W)
    agent = _an_agent(store)
    run = store.start_run(task.id, agent.id)

    enforcer = ScopeEnforcer(store, task, workspace_root=tmp_path, run_id=run.id)
    enforcer.enforce_command("echo " + "x" * 5000 + " > ../out.txt")

    denial = [e for e in store.list_events(run.id) if e.kind == EventKind.SCOPE_DENIED.value][0]
    assert len(denial.payload["command"]) <= 500


def _an_agent(store):
    provider = store.upsert_provider("anthropic")
    return store.register_agent("claude", "claude_code", provider.id)


def test_a_denial_is_logged_with_enough_correlation_to_find_it(store, tmp_path):
    """A scope denial has to be findable the way an operator looks for it.

    The Logs view filters by project first — that is the surrounding context of
    every question an operator asks. A denial recorded without `project_id` is
    dropped by that filter and becomes invisible in the UI while sitting in the
    table, which is worse than not logging it: the operator concludes nothing
    was denied. Both real denials hit this before it was fixed.
    """
    from pegasus import obslog

    project = store.create_project("p", tmp_path, "main")
    task = store.create_task(project.id, "T", objective="o")
    store.add_scope(task.id, "src/**", W)

    obslog.configure(level="DEBUG", store=store, console=False, to_file=False)
    try:
        enforcer = ScopeEnforcer(store, task, workspace_root=tmp_path)
        enforcer.enforce_command("echo x > ../out.txt")
        enforcer.enforce("../out.txt")

        # Found by exactly the filters the Logs screen applies.
        rows = store.query_logs(project_id=project.id, level="WARNING")
        assert len(rows) == 2
        assert {r["event"] for r in rows} == {"SHELL_DENIED", "SCOPE_DENIED"}
        for row in rows:
            assert row["task_ref"] == task.ref
            assert row["task_id"] == task.id
    finally:
        obslog.configure(level="INFO", store=None, console=False, to_file=False)


def test_a_symlink_into_scope_cannot_point_out_of_it(enforcer):
    """The one write whose *source* matters as much as its target.

    `ln -s /etc/passwd src/link` writes only to `src/link`, which is in scope.
    Judging the destination alone allows it and leaves a durable alias through
    which a later in-scope write reaches an out-of-scope file — the boundary
    would hold on every individual command and still be walked around.
    """
    assert not enforcer.check_command("ln -s /etc/passwd src/link").allowed
    assert not enforcer.check_command("ln -s ../../secrets.env src/cfg").allowed
    # A link wholly inside scope is ordinary work and stays allowed.
    assert enforcer.check_command("ln -s src/a.py src/b.py").allowed
