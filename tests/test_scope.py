from __future__ import annotations

import pytest

from pegasus.enums import EventKind, ExitClass, Intent, ScopeMode
from pegasus.scope import (
    Rule,
    ScopeEnforcer,
    ScopePolicy,
    attribute,
    normalize,
)


def policy(*rules: tuple[str, ScopeMode], strict_reads: bool = False) -> ScopePolicy:
    return ScopePolicy([Rule(g, m) for g, m in rules], strict_reads=strict_reads)


W = ScopeMode.WRITE
R = ScopeMode.READ
D = ScopeMode.DENY


# --- glob semantics --------------------------------------------------------


@pytest.mark.parametrize(
    "pattern,path,expected",
    [
        # `*` stops at a separator, `**` crosses them. Conflating the two would
        # silently widen every task's scope.
        ("src/*.py", "src/api.py", True),
        ("src/*.py", "src/deep/api.py", False),
        ("src/**/*.py", "src/deep/nested/api.py", True),
        ("src/**", "src/anything/at/all.ts", True),
        ("src/**", "src", True),  # the directory itself
        ("src/**", "srcextra/file.py", False),  # not a prefix-string match
        ("**/*.test.ts", "app/components/x.test.ts", True),
        ("**/*.test.ts", "x.test.ts", True),
        ("*.md", "README.md", True),
        ("*.md", "docs/README.md", False),
        ("reports/api.py", "reports/api.py", True),
        # A rule with no glob characters is a path prefix, which is what
        # `--scope src/api` means to a developer.
        ("src/api", "src/api/handlers.py", True),
        ("src/api", "src/apiary/x.py", False),
        ("config.?s", "config.js", True),
    ],
)
def test_glob_matching(pattern, path, expected):
    assert Rule(pattern, W).matches(path) is expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("src\\api\\handlers.py", "src/api/handlers.py"),
        ("./src/api.py", "src/api.py"),
        ("src/./api.py", "src/api.py"),
    ],
)
def test_normalize_flattens_what_agents_report(raw, expected):
    assert normalize(raw) == expected


def test_normalize_makes_workspace_paths_relative(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    assert normalize(root / "src" / "api.py", root) == "src/api.py"


def test_normalize_keeps_outside_paths_absolute(tmp_path):
    """Kept absolute so the policy can refuse them rather than silently treating
    them as repo-relative."""
    root = tmp_path / "wt"
    root.mkdir()
    outside = tmp_path / "elsewhere" / "secrets.txt"
    assert normalize(outside, root).startswith("/") or ":" in normalize(outside, root)


# --- the decision procedure ------------------------------------------------


def test_write_inside_scope_is_allowed():
    decision = policy(("src/api/**", W)).decide("src/api/handlers.py", Intent.WRITE)
    assert decision.allowed and decision.matched == "src/api/**"
    assert bool(decision) is True


def test_write_outside_scope_is_denied():
    decision = policy(("src/api/**", W)).decide("src/ui/page.tsx", Intent.WRITE)
    assert not decision.allowed
    assert "outside" in decision.reason


def test_unscoped_task_cannot_write_anything():
    """An unscoped task is not implicitly allowed to edit the whole repository -
    that is exactly the collision this step exists to prevent."""
    decision = policy().decide("anything.py", Intent.WRITE)
    assert not decision.allowed
    assert "no write scope" in decision.reason


def test_explicit_deny_beats_a_write_grant():
    decision = policy(("src/**", W), ("src/migrations/**", D)).decide(
        "src/migrations/001.sql", Intent.WRITE
    )
    assert not decision.allowed
    assert decision.matched == "src/migrations/**"


def test_reads_are_open_by_default():
    """An agent has to read surrounding code to make a correct edit, and a read
    cannot collide with another task."""
    decision = policy(("src/api/**", W)).decide("src/ui/page.tsx", Intent.READ)
    assert decision.allowed and "unrestricted" in decision.reason


def test_strict_reads_closes_that_door():
    p = policy(("src/api/**", W), ("src/shared/**", R), strict_reads=True)
    assert p.decide("src/shared/util.ts", Intent.READ).allowed
    assert p.decide("src/api/x.py", Intent.READ).allowed  # write implies read
    assert not p.decide("src/secret/x.py", Intent.READ).allowed


def test_read_scope_does_not_grant_writes():
    p = policy(("src/shared/**", R))
    assert p.decide("src/shared/util.ts", Intent.READ).allowed
    assert not p.decide("src/shared/util.ts", Intent.WRITE).allowed


@pytest.mark.parametrize(
    "path",
    [".git/config", "src/../.git/HEAD", ".git/refs/heads/main", ".env", "sub/.git/config"],
)
def test_protected_paths_are_denied_even_with_a_matching_grant(path):
    """A floor beneath the allowlist: Git's database and credential files are not
    application code, and an agent editing them corrupts a source of truth."""
    decision = policy(("**", W)).decide(path, Intent.WRITE)
    assert not decision.allowed


def test_traversal_out_of_the_workspace_is_refused():
    decision = policy(("**", W)).decide("../other-task/src/api.py", Intent.WRITE)
    assert not decision.allowed
    assert "escapes" in decision.reason


def test_absolute_path_outside_the_workspace_is_refused(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    decision = policy(("**", W)).decide(tmp_path / "elsewhere.py", Intent.WRITE, root)
    assert not decision.allowed
    assert "outside the workspace" in decision.reason


# --- enforcement against a real task ---------------------------------------


@pytest.fixture
def scoped_task(store, project):
    return store.create_task(
        project.id,
        "backend",
        scope=[("src/api/**", ScopeMode.WRITE), ("src/shared/**", ScopeMode.READ)],
    )


def test_enforcer_allows_an_in_scope_write(store, project, scoped_task):
    enforcer = ScopeEnforcer.for_task(store, scoped_task)
    assert enforcer.enforce("src/api/handlers.py", Intent.WRITE).allowed


def test_denial_is_recorded_on_the_run(store, project, scoped_task, agent):
    run = store.start_run(scoped_task.id, agent.id)
    enforcer = ScopeEnforcer.for_task(store, scoped_task, run_id=run.id)

    assert not enforcer.enforce("src/ui/page.tsx", Intent.WRITE).allowed

    events = [e for e in store.list_events(run.id) if e.kind == EventKind.SCOPE_DENIED.value]
    assert len(events) == 1
    assert events[0].payload["path"] == "src/ui/page.tsx"
    assert events[0].payload["intent"] == "WRITE"


def test_allowed_writes_are_not_recorded_as_denials(store, project, scoped_task, agent):
    run = store.start_run(scoped_task.id, agent.id)
    enforcer = ScopeEnforcer.for_task(store, scoped_task, run_id=run.id)
    enforcer.enforce("src/api/a.py", Intent.WRITE)
    assert store.scope_denials(project.id) == []


def test_check_decides_without_recording(store, project, scoped_task, agent):
    run = store.start_run(scoped_task.id, agent.id)
    enforcer = ScopeEnforcer.for_task(store, scoped_task, run_id=run.id)
    assert not enforcer.check("src/ui/page.tsx", Intent.WRITE).allowed
    assert store.scope_denials(project.id) == []


def test_a_write_marks_its_rule_observed_rather_than_predicted(store, project, scoped_task):
    assert all(f.predicted for f in store.list_scope(scoped_task.id))
    ScopeEnforcer.for_task(store, scoped_task).enforce("src/api/handlers.py", Intent.WRITE)

    scope = {f.path_glob: f.predicted for f in store.list_scope(scoped_task.id)}
    assert scope["src/api/**"] is False  # observed
    assert scope["src/shared/**"] is True  # still only predicted


def test_one_denied_path_denies_the_whole_call(store, project, scoped_task, agent):
    run = store.start_run(scoped_task.id, agent.id)
    enforcer = ScopeEnforcer.for_task(store, scoped_task, run_id=run.id)
    decisions = enforcer.enforce_all(
        ["src/api/a.py", "src/ui/b.tsx"], Intent.WRITE
    )
    assert [d.allowed for d in decisions] == [True, False]


def test_enforcement_resolves_paths_against_the_task_workspace(
    store, project, scoped_task, pegasus_home
):
    from pegasus.worktree import WorktreeManager

    manager = WorktreeManager(store, project)
    workspace = manager.acquire(scoped_task, install=False).workspace
    enforcer = ScopeEnforcer.for_task(store, scoped_task)

    absolute = f"{workspace.path}/src/api/handlers.py"
    assert enforcer.check(absolute, Intent.WRITE).allowed


# --- the decomposition signal ----------------------------------------------


def test_denial_is_attributed_to_the_task_that_owns_the_path(store, project, scoped_task):
    ui = store.create_task(project.id, "frontend", scope=[("src/ui/**", ScopeMode.WRITE)])

    owners = attribute(store, project.id, "src/ui/page.tsx", exclude_task_id=scoped_task.id)
    assert [o.task_ref for o in owners] == [ui.ref]
    assert owners[0].matched == "src/ui/**"


def test_a_path_nobody_owns_has_no_attribution(store, project, scoped_task):
    assert attribute(store, project.id, "docs/readme.md") == []


def test_repeated_denials_surface_as_a_query(store, project, scoped_task, agent):
    """If T-001 keeps reaching for T-002's files, the planner mis-split the work -
    and that has to be visible, not silently blocked."""
    store.create_task(project.id, "frontend", scope=[("src/ui/**", ScopeMode.WRITE)])
    run = store.start_run(scoped_task.id, agent.id)
    enforcer = ScopeEnforcer.for_task(store, scoped_task, run_id=run.id)

    for path in ("src/ui/page.tsx", "src/ui/table.tsx", "src/ui/page.tsx"):
        enforcer.enforce(path, Intent.WRITE)

    denials = store.scope_denials(project.id)
    assert len(denials) == 3
    assert all(d.task_ref == scoped_task.ref for d in denials)
    owners = {
        o.task_ref
        for d in denials
        for o in attribute(store, project.id, d.path, exclude_task_id=d.task_id)
    }
    assert owners == {"T-002"}


def test_denials_survive_the_run_that_produced_them(store, project, scoped_task, agent):
    """A denial is evidence about the decomposition, so it must outlive the attempt
    that produced it."""
    run = store.start_run(scoped_task.id, agent.id)
    ScopeEnforcer.for_task(store, scoped_task, run_id=run.id).enforce(
        "src/ui/page.tsx", Intent.WRITE
    )
    store.finish_run(run.id, ExitClass.CRASH)

    assert len(store.scope_denials(project.id)) == 1


def test_denials_can_be_filtered_to_one_task(store, project, scoped_task, agent, other_agent):
    other = store.create_task(project.id, "other", scope=[("docs/**", ScopeMode.WRITE)])
    run_a = store.start_run(scoped_task.id, agent.id)
    run_b = store.start_run(other.id, other_agent.id)
    ScopeEnforcer.for_task(store, scoped_task, run_id=run_a.id).enforce("x.py", Intent.WRITE)
    ScopeEnforcer.for_task(store, other, run_id=run_b.id).enforce("y.py", Intent.WRITE)

    assert len(store.scope_denials(project.id)) == 2
    assert len(store.scope_denials(project.id, scoped_task.id)) == 1
