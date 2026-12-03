"""The tool gateway: the boundary a conversation's tool calls pass through.

This is the file that decides whether the chat layer is a differentiator or a
liability, so the tests here are mostly about what is *refused*.

Two rules are asserted more than once on purpose, because both have to survive
someone later adding a tool in a hurry:

- **the decision is the one tasks already use** - not a chat-specific copy
- **a denial is an answer, not an exception** - the model has to be able to read
  it and adapt
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from pegasus.db.store import Store
from pegasus.enums import Intent, ScopeMode
from pegasus.scope import ScopePolicy, decide_command
from pegasus.shellscope import ShellPolicy
from pegasus.tools import MAX_RESULT_CHARS, ToolGateway, granted_scope


@pytest.fixture
def thread(store: Store, project):
    return store.create_thread(project.id)


@pytest.fixture
def gateway(store: Store, project, thread, pegasus_home):
    return ToolGateway.for_thread(store, project, thread)


def grant(store: Store, thread, glob: str = "src/**"):
    store.grant_thread_scope(thread.id, glob, ScopeMode.WRITE, granted_by="test")


# ---------------------------------------------------------------------------
# The default posture
# ---------------------------------------------------------------------------


def test_a_new_conversation_can_read_and_cannot_write(gateway, project):
    """The same floor an unscoped task has. Defaulting to allowed would make
    every conversation a repo-wide writer; defaulting reads closed would stop a
    model saying anything useful about code it is not allowed to look at."""
    Path(project.repo_path, "README.md").write_text("hello", encoding="utf-8")

    assert gateway.execute("read_file", {"path": "README.md"}).is_error is False
    assert gateway.execute("write_file", {"path": "README.md", "content": "x"}).denied


def test_write_tools_are_offered_even_with_no_write_scope(gateway):
    """Deliberate. The model tries, scope refuses with a reason, and the model
    can tell the person what it needs. Hiding the tool produces a model that
    quietly says it cannot help, and nobody learns a grant was all that was
    missing."""
    assert "write_file" in {spec.name for spec in gateway.specs()}


def test_a_denial_names_what_would_unblock_it(gateway, project):
    Path(project.repo_path, "a.py").write_text("x", encoding="utf-8")
    outcome = gateway.execute("write_file", {"path": "a.py", "content": "y"})

    assert outcome.denied
    assert outcome.is_error
    assert "grant" in outcome.content.lower()


def test_a_denied_write_does_not_happen(gateway, project):
    """The assertion that matters. A refusal that still writes the file is
    theatre."""
    target = Path(project.repo_path, "untouched.py")
    target.write_text("original", encoding="utf-8")

    gateway.execute("write_file", {"path": "untouched.py", "content": "overwritten"})

    assert target.read_text(encoding="utf-8") == "original"


# ---------------------------------------------------------------------------
# Granting
# ---------------------------------------------------------------------------


def test_a_grant_opens_exactly_what_it_names(store, project, thread, pegasus_home):
    grant(store, thread, "src/**")
    gateway = ToolGateway.for_thread(store, project, thread)
    Path(project.repo_path, "src").mkdir(exist_ok=True)

    allowed = gateway.execute("write_file", {"path": "src/new.py", "content": "print(1)"})
    refused = gateway.execute("write_file", {"path": "secrets.env", "content": "x"})

    assert allowed.is_error is False
    assert Path(project.repo_path, "src", "new.py").exists()
    assert refused.denied


def test_a_grant_is_attributable(store, thread):
    """A record of "the model may edit src/" with nobody's name on it is not a
    record of a decision."""
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE, granted_by="dev")

    row = store.list_thread_scope(thread.id)[0]
    assert row.granted_by == "dev"
    assert row.mode is ScopeMode.WRITE


def test_granted_scope_is_visible(store, project, thread):
    """A boundary nobody can see is one nobody can check."""
    grant(store, thread, "src/**")
    grant(store, thread, "tests/**")

    assert sorted(granted_scope(store, thread)) == ["src/**", "tests/**"]


def test_attaching_context_does_not_grant_a_write(store, project, thread, pegasus_home):
    """The reason `thread_file` and `thread_context` are separate tables.
    "@ Context" must never quietly mean "and you may edit this"."""
    from pegasus.enums import ContextKind

    Path(project.repo_path, "app.py").write_text("x", encoding="utf-8")
    store.add_thread_context(thread.id, ContextKind.FILE, "app.py")
    gateway = ToolGateway.for_thread(store, project, thread)

    assert gateway.execute("write_file", {"path": "app.py", "content": "y"}).denied


# ---------------------------------------------------------------------------
# One decision engine, not two
# ---------------------------------------------------------------------------


def test_the_gateway_and_a_task_reach_the_same_verdict(store, project, thread):
    """The audit's conclusion, asserted rather than asserted-in-a-comment.

    The gateway composes `ScopePolicy`; a task's `ScopeEnforcer` composes the
    same class. If these ever disagree, one of the two boundaries has grown its
    own rules.
    """
    grant(store, thread, "src/**")
    thread_policy = ScopePolicy.from_scope(store.list_thread_scope(thread.id))

    task = store.create_task(project.id, "t", scope=[("src/**", ScopeMode.WRITE)])
    task_policy = ScopePolicy.from_scope(store.list_scope(task.id))

    for path in ["src/a.py", "src/deep/b.py", "other.py", "../escape.py"]:
        assert (
            thread_policy.decide(path, Intent.WRITE).allowed
            == task_policy.decide(path, Intent.WRITE).allowed
        ), path


def test_the_shell_decision_is_the_shared_function(store, project, thread):
    """`decide_command` is what `ScopeEnforcer.check_command` calls. The gateway
    calling anything else would be the duplication this design exists to avoid."""
    grant(store, thread, "src/**")
    policy = ScopePolicy.from_scope(store.list_thread_scope(thread.id))

    assert decide_command(policy, ShellPolicy.GUARDED, "echo x > src/a.txt").allowed
    assert not decide_command(policy, ShellPolicy.GUARDED, "echo x > ../out.txt").allowed


# ---------------------------------------------------------------------------
# The shell
# ---------------------------------------------------------------------------


def test_a_shell_write_inside_scope_runs(store, project, thread, pegasus_home):
    grant(store, thread, "src/**")
    gateway = ToolGateway.for_thread(store, project, thread)
    Path(project.repo_path, "src").mkdir(exist_ok=True)

    outcome = gateway.execute("terminal", {"command": "echo hello > src/out.txt"})

    assert outcome.is_error is False
    assert Path(project.repo_path, "src", "out.txt").exists()


def test_a_shell_write_escaping_the_repo_is_refused_and_does_not_happen(
    store, project, thread, pegasus_home
):
    """The hole that was found open against the real Claude binary, closed on
    this path too. Asserted on the filesystem, not on the verdict."""
    grant(store, thread, "src/**")
    gateway = ToolGateway.for_thread(store, project, thread)
    escaped = Path(project.repo_path).parent / "ESCAPED.txt"

    outcome = gateway.execute("terminal", {"command": "echo x > ../ESCAPED.txt"})

    assert outcome.denied
    assert not escaped.exists()


def test_code_smuggled_through_an_argument_is_refused(gateway):
    """An opaque escape is arbitrary code in an argument; nothing in the command
    text says where it writes, which is its purpose."""
    assert gateway.execute("terminal", {"command": "python -c \"open('x','w')\""}).denied


def test_a_git_mutation_is_refused(gateway):
    assert gateway.execute("terminal", {"command": "git commit -am hack"}).denied


def test_read_only_git_is_allowed(gateway):
    assert gateway.execute("terminal", {"command": "git log --oneline"}).is_error is False


def test_running_the_projects_tests_is_not_refused(store, project, thread, pegasus_home):
    """`guarded` allows an unbounded program on purpose: refusing it would mean
    the model cannot run the project's tests, which is most of the value. The
    gap is documented in pegasus/shellscope.py, not accidental."""
    gateway = ToolGateway.for_thread(store, project, thread)
    assert gateway.execute("terminal", {"command": "echo pretend-tests"}).is_error is False


# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------


def test_a_huge_file_is_truncated_and_says_so(gateway, project):
    """A model that believes it read the whole file will reason confidently
    about the half it did not see."""
    Path(project.repo_path, "big.txt").write_text("x" * (MAX_RESULT_CHARS * 3), encoding="utf-8")

    outcome = gateway.execute("read_file", {"path": "big.txt"})

    assert len(outcome.content) < MAX_RESULT_CHARS * 2
    assert "truncated" in outcome.content


def test_a_failing_tool_returns_an_error_rather_than_raising(gateway):
    """A raise would abort the turn. The model should see what went wrong and
    carry on, as it would with a compiler error."""
    outcome = gateway.execute("read_file", {"path": "does/not/exist.py"})

    assert outcome.is_error
    assert outcome.denied is False


def test_an_unknown_tool_is_reported_not_raised(gateway):
    assert gateway.execute("no_such_tool", {}).is_error


# ---------------------------------------------------------------------------
# Editing
# ---------------------------------------------------------------------------


def test_an_ambiguous_edit_is_refused_rather_than_guessed(store, project, thread, pegasus_home):
    """Replacing the first of several matches is how the wrong line gets
    changed, silently."""
    grant(store, thread, "**")
    gateway = ToolGateway.for_thread(store, project, thread)
    target = Path(project.repo_path, "dup.py")
    target.write_text("x = 1\nx = 1\n", encoding="utf-8")

    outcome = gateway.execute(
        "edit_file", {"path": "dup.py", "old_text": "x = 1", "new_text": "x = 2"}
    )

    assert outcome.is_error
    assert "appears 2 times" in outcome.content
    assert target.read_text(encoding="utf-8") == "x = 1\nx = 1\n"


def test_a_unique_edit_applies(store, project, thread, pegasus_home):
    grant(store, thread, "**")
    gateway = ToolGateway.for_thread(store, project, thread)
    target = Path(project.repo_path, "one.py")
    target.write_text("value = 1\n", encoding="utf-8")

    outcome = gateway.execute(
        "edit_file", {"path": "one.py", "old_text": "value = 1", "new_text": "value = 2"}
    )

    assert outcome.is_error is False
    assert target.read_text(encoding="utf-8") == "value = 2\n"


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def test_a_project_with_no_checks_says_so_rather_than_passing(store, project, thread, pegasus_home):
    """"Nothing to check" is not a pass. This is the rule the task lifecycle
    already enforces, and the chat surface must not be the place it is
    quietly relaxed."""
    for command in store.list_verification_commands(project.id):
        store.set_verification_command_enabled(command.id, False)
    gateway = ToolGateway.for_thread(store, project, thread)

    outcome = gateway.execute("run_checks", {})

    assert outcome.is_error
    assert "no verification commands" in outcome.content.lower()


def test_run_checks_takes_no_command_from_the_model(gateway):
    """The whole value of this tool over `terminal` is that it cannot be talked
    into running something else."""
    schema = next(s for s in gateway.specs() if s.name == "run_checks")
    assert schema.input_schema.get("properties") == {}
