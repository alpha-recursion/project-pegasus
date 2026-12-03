"""PEGASUS command line.

The command surface is the one the design fixes (README section 24). Commands that
belong to build steps not yet reached exit with the step they are waiting on rather
than pretending to work - a stub that silently succeeds is worse than an error.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from . import (
    adopt as adopt_mod,
    checkpoint as checkpoint_mod,
    config,
    gitutil,
    handoff as handoff_mod,
    locks,
    memory as memory_mod,
    obslog,
    planner as planner_mod,
    reconcile as reconcile_mod,
)
from .adapters import AdapterError, AgentRunner, Capabilities, available as available_adapters, get_adapter_class
from . import budget as budget_mod
from . import context as context_mod
from .context import ContextError
from .budget import resolve as resolve_budget, retries_exhausted, status as budget_status_report
from .db.store import NotFound, Store, StoreError
from .detect import detect
from .events import RunRecorder, read_log
from .enums import (
    RESUMABLE_TASK_STATES,
    CheckKind,
    CommandSource,
    EdgeKind,
    Intent,
    MemoryKind,
    RiskTier,
    ScopeMode,
    TaskState,
    VerificationKind,
)
from .gitutil import default_branch, head_sha, is_repo, repo_root
from .integrate import IntegrationError, IntegrationGate
from .lifecycle import can_transition
from .graph import CycleError, GraphError, TaskGraph
from .pipeline import PipelineError, TaskPipeline
from .scheduler import Scheduler
from .prompt import build_task_prompt
from . import scope as scope_mod
from .scope import ScopeEnforcer, ScopeError, attribute, names_a_path
from .shellscope import ShellPolicy
from .verify import VerificationRunner
from .worktree import WorktreeError, WorktreeManager


class _Pegasus(typer.Typer):
    """The root app. Every entry point calls it, so the fix below covers them all."""

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        # On Windows Click globs sys.argv, so a scope glob matching one file became that file.
        kwargs.setdefault("windows_expand_args", False)
        if os.name == "nt" and not args and "args" not in kwargs and not kwargs["windows_expand_args"]:
            # Keep the two expansions Windows shells never do for us; only the glob goes.
            kwargs["args"] = [os.path.expandvars(os.path.expanduser(a)) for a in sys.argv[1:]]
        return super().__call__(*args, **kwargs)


app = _Pegasus(
    name="pegasus",
    help="Local-first AI engineering control plane.",
    no_args_is_help=True,
    add_completion=False,
)
task_app = typer.Typer(name="task", help="Create and inspect tasks.", no_args_is_help=True)
agent_app = typer.Typer(name="agent", help="Register coding agents.", no_args_is_help=True)
repo_app = typer.Typer(name="repo", help="Inspect the target repository.", no_args_is_help=True)
workspace_app = typer.Typer(
    name="workspace", help="Provision and retire isolated worktrees.", no_args_is_help=True
)
scope_app = typer.Typer(
    name="scope", help="File scope and its enforcement at the tool boundary.", no_args_is_help=True
)
budget_app = typer.Typer(
    name="budget", help="Run budgets and circuit breakers.", no_args_is_help=True
)
graph_app = typer.Typer(
    name="graph",
    help="The one graph: dependencies and file conflicts together.",
    no_args_is_help=True,
)
memory_app = typer.Typer(
    name="memory",
    help="Durable project memory: only what the repository cannot answer.",
    no_args_is_help=True,
)
app.add_typer(task_app)
app.add_typer(agent_app)
app.add_typer(repo_app)
app.add_typer(workspace_app)
app.add_typer(scope_app)
app.add_typer(budget_app)
app.add_typer(graph_app)
app.add_typer(memory_app)

console = Console()
err = Console(stderr=True)

ProjectOpt = Annotated[
    str | None, typer.Option("--project", "-p", help="Project name or repo path.")
]


def _store() -> Store:
    """Open the store, and point diagnostics at it.

    Configured here rather than in every command because this is the one function
    every command already calls. A run launched by the scheduler or the dashboard
    is an `pegasus run` subprocess like any other, so it picks up the same sinks
    without anybody remembering to arrange it.
    """
    config.ensure_home()
    store = Store.open(config.db_path())
    obslog.configure_from_env(store=store)
    return store


def _fail(message: str, code: int = 1) -> None:
    err.print(f"[red]error:[/red] {message}")
    raise typer.Exit(code)


def _resolve_project(store: Store, name: str | None):
    # A run exports PEGASUS_PROJECT so the agent's own `pegasus` calls resolve
    # without --project; without this, any store with several projects refused them.
    name = name or os.environ.get("PEGASUS_PROJECT")
    try:
        return store.get_project(name)
    except (NotFound, StoreError) as exc:
        _fail(str(exc))


def _not_yet(step: int, what: str) -> None:
    """Honest placeholder for a command whose subsystem is not built yet."""
    err.print(f"[yellow]not implemented yet:[/yellow] {what} lands at build step {step}.")
    raise typer.Exit(2)


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


@app.command()
def init(
    repo: Annotated[Path, typer.Argument(help="Path to the Git repository to orchestrate.")] = Path("."),
    name: Annotated[str | None, typer.Option("--name", help="Project name. Defaults to the directory name.")] = None,
    test_cmd: Annotated[str | None, typer.Option("--test-cmd", help="Override the detected test command.")] = None,
    lint_cmd: Annotated[str | None, typer.Option("--lint-cmd", help="Override the detected lint command.")] = None,
    typecheck_cmd: Annotated[str | None, typer.Option("--typecheck-cmd", help="Override the detected typecheck command.")] = None,
    build_cmd: Annotated[str | None, typer.Option("--build-cmd", help="Override the detected build command.")] = None,
    e2e_cmd: Annotated[str | None, typer.Option("--e2e-cmd", help="Override the detected end-to-end command.")] = None,
) -> None:
    """Register a repository, detect its stack, and record its verification contract.

    Writes nothing into the target repo - all state lives under PEGASUS_HOME.
    """
    if not is_repo(repo):
        _fail(f"{repo} is not a Git repository")
    root = repo_root(repo)
    project_name = name or root.name

    store = _store()
    try:
        existing = store.get_project(str(root))
    except (NotFound, StoreError):
        existing = None
    if existing is not None:
        _fail(f"{root} is already registered as project {existing.name!r}")

    det = detect(root)
    branch = default_branch(root)
    project = store.create_project(
        name=project_name,
        repo_path=root,
        default_branch=branch,
        stack=det.stack,
        provision_profile=det.provision_profile,
    )

    for cmd in det.commands:
        store.set_verification_command(
            project.id, cmd.kind, cmd.command, CommandSource.DETECTED, cmd.working_dir
        )
    overrides = {
        CheckKind.TEST: test_cmd,
        CheckKind.LINT: lint_cmd,
        CheckKind.TYPECHECK: typecheck_cmd,
        CheckKind.BUILD: build_cmd,
        CheckKind.E2E: e2e_cmd,
    }
    for kind, command in overrides.items():
        if command:
            store.set_verification_command(project.id, kind, command, CommandSource.CONFIGURED)

    console.print(f"[green]registered[/green] {project.name}  [dim]{root}[/dim]")
    console.print(f"  default branch : {branch}")
    console.print(f"  head           : {head_sha(root) or '(no commits)'}")
    console.print(f"  languages      : {', '.join(det.stack.get('languages', [])) or '(none detected)'}")

    commands = store.list_verification_commands(project.id)
    if commands:
        table = Table("check", "command", "source", box=None, pad_edge=False)
        for c in commands:
            table.add_row(c.kind.value.lower(), c.command, c.source.value.lower())
        console.print(table)
    else:
        console.print("  [yellow]no verification commands detected[/yellow] - set them with --test-cmd etc.")

    profile = project.provision_profile
    if profile.get("artifact_dirs"):
        console.print(
            f"  worktrees will need: {', '.join(profile['artifact_dirs'])} "
            f"[dim](not shared from the main checkout)[/dim]"
        )
    if profile.get("requires_secrets"):
        console.print(
            "  [yellow]this repo needs environment configuration[/yellow]; worktrees get a "
            "generated scoped test env, never your real .env"
        )
    console.print(f"\n[dim]state: {config.db_path()}[/dim]")
    console.print("[dim]next: capture a baseline before any agent runs (build step 12)[/dim]")
    store.close()


# ---------------------------------------------------------------------------
# project
# ---------------------------------------------------------------------------


@app.command("projects")
def list_projects() -> None:
    """List registered projects."""
    store = _store()
    projects = store.list_projects()
    if not projects:
        console.print("[dim]no projects registered[/dim]")
        raise typer.Exit()
    table = Table("name", "repo", "branch", "tasks", box=None, pad_edge=False)
    for p in projects:
        table.add_row(p.name, p.repo_path, p.default_branch, str(p.task_seq))
    console.print(table)
    store.close()


# ---------------------------------------------------------------------------
# repo - Git inspection
# ---------------------------------------------------------------------------


@repo_app.command("status")
def repo_status(project: ProjectOpt = None) -> None:
    """Show working-tree state for the project's repository."""
    store = _store()
    proj = _resolve_project(store, project)
    store.close()
    try:
        st = gitutil.status(proj.repo_path)
    except gitutil.GitError as exc:
        _fail(str(exc))

    head = st.head[:12] if st.head else "(no commits)"
    console.print(f"[bold]{proj.name}[/bold]  [dim]{proj.repo_path}[/dim]")
    console.print(f"  branch : {st.branch or 'HEAD (detached)'}  [dim]{head}[/dim]")
    if st.upstream:
        console.print(f"  tracks : {st.upstream}  [dim]+{st.ahead} -{st.behind}[/dim]")
    console.print(f"  state  : {'dirty' if st.is_dirty else 'clean'}")
    if st.conflicted:
        console.print(f"  [red]conflicted[/red]: {', '.join(st.conflicted)}")
    for label, paths in (
        ("staged", st.staged),
        ("unstaged", st.unstaged),
        ("untracked", st.untracked),
    ):
        if paths:
            shown = ", ".join(paths[:10])
            more = f" [dim](+{len(paths) - 10} more)[/dim]" if len(paths) > 10 else ""
            console.print(f"  {label:9}: {shown}{more}")


@repo_app.command("log")
def repo_log(
    limit: Annotated[int, typer.Option("--limit", "-n", help="How many commits.")] = 10,
    paths: Annotated[list[str] | None, typer.Option("--path", help="Scope to a path. Repeatable.")] = None,
    project: ProjectOpt = None,
) -> None:
    """Recent commits, optionally scoped to paths."""
    store = _store()
    proj = _resolve_project(store, project)
    store.close()
    try:
        commits = gitutil.recent_commits(proj.repo_path, limit=limit, paths=paths or ())
    except gitutil.GitError as exc:
        _fail(str(exc))
    if not commits:
        console.print("[dim]no commits[/dim]")
        raise typer.Exit()
    table = Table("commit", "when", "author", "subject", box=None, pad_edge=False)
    for c in commits:
        table.add_row(c.short_sha, c.committed_at[:10], c.author_name, c.subject)
    console.print(table)


@repo_app.command("diff")
def repo_diff(
    base: Annotated[str | None, typer.Option("--base", help="Compare against this revision.")] = None,
    head: Annotated[str | None, typer.Option("--head", help="Compare up to this revision.")] = None,
    project: ProjectOpt = None,
) -> None:
    """Summarize a diff: which files changed, and by how much."""
    store = _store()
    proj = _resolve_project(store, project)
    store.close()
    try:
        summary = gitutil.diff_summary(proj.repo_path, base, head)
    except gitutil.GitError as exc:
        _fail(str(exc))
    if not summary.files:
        console.print("[dim]no changes[/dim]")
        raise typer.Exit()
    table = Table("", "file", "+", "-", box=None, pad_edge=False)
    for f in summary.files:
        table.add_row(f.change, f.path, str(f.insertions), str(f.deletions))
    console.print(table)
    console.print(
        f"[dim]{len(summary.files)} files, +{summary.insertions} -{summary.deletions}[/dim]"
    )


@repo_app.command("worktrees")
def repo_worktrees(project: ProjectOpt = None) -> None:
    """List worktrees registered against the repository.

    Worktree *creation* belongs to the worktree manager (build step 4); this only
    reports what Git already knows, including stale registrations.
    """
    store = _store()
    proj = _resolve_project(store, project)
    store.close()
    try:
        worktrees = gitutil.list_worktrees(proj.repo_path)
    except gitutil.GitError as exc:
        _fail(str(exc))
    table = Table("path", "branch", "head", "flags", box=None, pad_edge=False)
    for w in worktrees:
        flags = ", ".join(
            f
            for f, on in (
                ("bare", w.bare),
                ("detached", w.detached),
                ("locked", w.locked),
                ("prunable", w.prunable),
                ("missing", not w.exists),
            )
            if on
        )
        table.add_row(str(w.path), w.branch or "-", (w.head or "-")[:12], flags or "-")
    console.print(table)


@repo_app.command("baseline")
def repo_baseline(
    capture: Annotated[bool, typer.Option("--capture", help="Run the project's checks at HEAD and record the result.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Show, or capture, the verification baseline.

    A baseline is what stops a task being blamed for failures that were already
    there. Capturing runs the project's own recorded check commands at HEAD, in
    the repository itself, before any agent has touched anything.
    """
    store = _store()
    proj = _resolve_project(store, project)

    if capture:
        runner = VerificationRunner(store, proj)
        if not runner.commands():
            _fail("no verification commands are configured; nothing to measure")
        console.print(f"running {len(runner.commands())} check(s) at HEAD [dim]{proj.repo_path}[/dim]")
        recorded = runner.capture_baseline()
        if recorded is None:
            _fail("nothing to measure: the repository has no commits")
        console.print(
            f"[green]baseline captured[/green] at {recorded.commit_sha[:12]} "
            f"[dim]{len(recorded.failing)} known-red, {recorded.duration_seconds or 0:.1f}s[/dim]"
        )
        for name in recorded.failing[:10]:
            console.print(f"  [yellow]red at baseline[/yellow] {name}")

    baseline = store.latest_baseline(proj.id)
    head = gitutil.head_sha(proj.repo_path)
    if baseline is None:
        console.print("[yellow]no baseline recorded[/yellow]")
        console.print(
            f"  [dim]verification will have nothing to compare against; "
            f"automatic capture lands at build step 12[/dim]"
        )
        console.print(f"  [dim]current head: {head or '(no commits)'}[/dim]")
        store.close()
        raise typer.Exit(1)
    console.print(f"  commit   : {baseline.commit_sha[:12]}")
    console.print(f"  captured : {baseline.captured_at}")
    console.print(f"  failing  : {len(baseline.failing)} known-red checks")
    if baseline.duration_seconds:
        console.print(f"  duration : {baseline.duration_seconds:.1f}s")
    if head and head != baseline.commit_sha:
        console.print(
            f"  [yellow]stale[/yellow]: head is now {head[:12]}; recapture before judging tasks"
        )
    store.close()


# ---------------------------------------------------------------------------
# task
# ---------------------------------------------------------------------------


@task_app.command("create")
def task_create(
    title: Annotated[str, typer.Argument(help="Short task title.")],
    objective: Annotated[str, typer.Option("--objective", help="What done looks like.")] = "",
    scope: Annotated[list[str] | None, typer.Option("--scope", help="Writable path glob. Repeatable.")] = None,
    read_scope: Annotated[list[str] | None, typer.Option("--read", help="Read-only path glob. Repeatable.")] = None,
    context: Annotated[list[str] | None, typer.Option("--context", help="A file, directory or document the agent should be given. Repeatable.")] = None,
    depends_on: Annotated[list[str] | None, typer.Option("--depends-on", help="Task ref this one depends on. Repeatable.")] = None,
    risk: Annotated[RiskTier, typer.Option("--risk", help="Merge risk tier.")] = RiskTier.LOW,
    max_runtime: Annotated[int | None, typer.Option("--max-runtime", help="Wall-clock budget in seconds.")] = None,
    max_retries: Annotated[int, typer.Option("--max-retries", help="Attempts before the circuit breaker trips.")] = 2,
    max_tokens: Annotated[int | None, typer.Option("--max-tokens", help="Token budget across the task.")] = None,
    max_cost: Annotated[float | None, typer.Option("--max-cost", help="Cost budget where the provider reports it.")] = None,
    project: ProjectOpt = None,
) -> None:
    """Create a task. Budgets and file scope are set here because both are enforced,
    not merely recorded."""
    store = _store()
    proj = _resolve_project(store, project)

    scopes: list[tuple[str, ScopeMode]] = [(g, ScopeMode.WRITE) for g in (scope or [])]
    scopes += [(g, ScopeMode.READ) for g in (read_scope or [])]

    deps = []
    for ref in depends_on or []:
        try:
            deps.append(store.get_task(proj.id, ref))
        except NotFound as exc:
            _fail(str(exc))

    task = store.create_task(
        project_id=proj.id,
        title=title,
        objective=objective,
        risk_tier=risk,
        max_wall_seconds=max_runtime,
        max_retries=max_retries,
        max_tokens=max_tokens,
        max_cost=max_cost,
        scope=scopes,
    )
    # Through the context service, which is the same path the dashboard takes:
    # the read-scope rows an attachment implies must be written in one place or
    # the two surfaces will eventually disagree about what "attached" means.
    if context:
        try:
            attached = context_mod.attach(store, proj, task, context, require_valid=True)
        except ContextError as exc:
            _fail(str(exc))
        for item in attached:
            console.print(f"  context  : [cyan]{item.path}[/cyan] [dim]{item.kind.value.lower()}[/dim]")

    graph = TaskGraph(store, proj)
    for dep in deps:
        try:
            graph.add_dependency(task, dep, reason="declared at creation")
        except GraphError as exc:
            _fail(str(exc))
    # A task with unmet dependencies is BLOCKED, not READY - the scheduler must not
    # have to re-derive that.
    if deps:
        store.set_task_state(task.id, TaskState.PLANNED)
        store.set_task_state(task.id, TaskState.BLOCKED)

    # Inserting a node re-runs conflict analysis against everything in flight
    # (README section 9.1). Reported, never resolved automatically: which of two
    # overlapping tasks goes first is a judgement about risk and size.
    sync = graph.refresh_conflicts()

    task = store.get_task_by_id(task.id)
    console.print(f"[green]{task.ref}[/green]  {task.title}  [dim]{task.state.value}[/dim]")
    if deps:
        console.print(f"  depends on: {', '.join(d.ref for d in deps)}")
    if scopes:
        console.print(f"  scope: {', '.join(g for g, _ in scopes)}")
    _print_new_conflicts(sync, task.id)
    store.close()


@task_app.command("list")
def task_list(
    state: Annotated[list[TaskState] | None, typer.Option("--state", help="Filter by state. Repeatable.")] = None,
    project: ProjectOpt = None,
) -> None:
    """List tasks with their lifecycle state and attempt count."""
    store = _store()
    proj = _resolve_project(store, project)
    tasks = store.list_tasks(proj.id, state)
    if not tasks:
        console.print("[dim]no tasks[/dim]")
        store.close()
        raise typer.Exit()
    table = Table("ref", "state", "risk", "runs", "title", box=None, pad_edge=False)
    for t in tasks:
        table.add_row(t.ref, t.state.value, t.risk_tier.value, str(t.attempt_count), t.title)
    console.print(table)
    store.close()


@task_app.command("show")
def task_show(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-001.")],
    project: ProjectOpt = None,
) -> None:
    """Show one task: scope, dependencies, runs, and the latest checkpoint."""
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    console.print(f"[bold]{task.ref}[/bold]  {task.title}")
    console.print(f"  state     : {task.state.value}")
    console.print(f"  risk      : {task.risk_tier.value}")
    if task.objective:
        console.print(f"  objective : {task.objective}")
    if task.branch:
        console.print(f"  branch    : {task.branch} [dim]from {task.base_commit or '?'}[/dim]")

    budgets = [
        f"{task.max_wall_seconds}s" if task.max_wall_seconds else None,
        f"{task.max_tokens} tokens" if task.max_tokens else None,
        f"${task.max_cost}" if task.max_cost else None,
        f"{task.max_retries} retries",
    ]
    console.print(f"  budget    : {', '.join(b for b in budgets if b)}")

    scope = store.list_scope(task.id)
    if scope:
        console.print("  scope     :")
        for s in scope:
            console.print(f"    {s.mode.value.lower():5} {s.path_glob}")

    graph = TaskGraph(store, proj)
    unmet = store.unmet_dependencies(task.id)
    if unmet:
        console.print(f"  blocked by: {', '.join(t.ref for t in unmet)}")
    conflicts = graph.conflicting(task.id)
    if conflicts:
        console.print(f"  conflicts : {', '.join(t.ref for t in conflicts)}")
    dependents = graph.dependents(task.id)
    if dependents:
        console.print(f"  unblocks  : {', '.join(t.ref for t in dependents)}")

    runs = store.list_runs(task.id)
    if runs:
        console.print("  runs      :")
        for r in runs:
            agent = store.conn.execute(
                "SELECT name FROM agent WHERE id = ?", (r.agent_id,)
            ).fetchone()
            exit_label = r.exit_class.value if r.exit_class else r.state.value
            console.print(
                f"    #{r.attempt} {agent['name'] if agent else '?'} "
                f"{exit_label} [dim]{r.total_tokens} tokens[/dim]"
            )

    checkpoint = store.latest_checkpoint(task.id)
    if checkpoint:
        console.print(
            f"  checkpoint: run {checkpoint.run_id} events "
            f"{checkpoint.from_seq}-{checkpoint.to_seq} [dim]{checkpoint.phase or ''}[/dim]"
        )
    store.close()


@task_app.command("depend")
def task_depend(
    ref: Annotated[str, typer.Argument(help="Dependent task.")],
    on: Annotated[str, typer.Argument(help="Task it depends on.")],
    reason: Annotated[str | None, typer.Option("--reason")] = None,
    project: ProjectOpt = None,
) -> None:
    """Add a dependency edge. The graph is mutable; edges appear as work reveals them."""
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
        dep = store.get_task(proj.id, on)
    except NotFound as exc:
        _fail(str(exc))
    try:
        TaskGraph(store, proj).add_dependency(task, dep, reason)
    except GraphError as exc:
        _fail(str(exc))
    console.print(f"{task.ref} depends on {dep.ref}")
    store.close()


@task_app.command("propose")
def task_propose(
    title: Annotated[str, typer.Argument(help="Short title for the discovered work.")],
    from_task: Annotated[str, typer.Option("--from", help="Task whose work discovered this one.")],
    objective: Annotated[str, typer.Option("--objective", help="What done looks like.")] = "",
    scope: Annotated[list[str] | None, typer.Option("--scope", help="Writable path glob. Repeatable.")] = None,
    project: ProjectOpt = None,
) -> None:
    """Propose work discovered while running another task (README section 9.1).

    Real work finds more work, and the alternative to this is an agent quietly
    widening its own scope - which makes the discovery invisible and the
    decomposition unreviewable. A proposal enters DISCOVERED and is not
    schedulable until a human promotes it.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        parent = store.get_task(proj.id, from_task)
    except NotFound as exc:
        _fail(str(exc))

    task = store.create_task(
        project_id=proj.id,
        title=title,
        objective=objective,
        scope=[(g, ScopeMode.WRITE) for g in (scope or [])],
    )
    graph = TaskGraph(store, proj)
    graph.spawn(parent, task, reason=f"discovered while working on {parent.ref}")
    sync = graph.refresh_conflicts()

    console.print(f"[green]{task.ref}[/green]  {task.title}  [dim]DISCOVERED[/dim]")
    console.print(f"  spawned by: {parent.ref}")
    console.print(f"  [dim]pegasus task promote {task.ref}[/dim]")
    _print_new_conflicts(sync, task.id)
    store.close()


@task_app.command("promote")
def task_promote(
    ref: Annotated[str, typer.Argument(help="Proposed task ref.")],
    project: ProjectOpt = None,
) -> None:
    """Promote a DISCOVERED task so the scheduler can pick it up.

    Promotion is the boundary: `pegasus schedule` starts READY tasks and nothing
    else, so work a person has not promoted never runs on its own.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))
    if task.state is not TaskState.DISCOVERED:
        _fail(f"{task.ref} is {task.state.value}, not DISCOVERED; nothing to promote")
    if not store.list_scope(task.id):
        _fail(f"{task.ref} declares no file scope; give it one before promoting it")

    promoted = planner_mod.promote_all(store, [task])
    task = promoted[0] if promoted else store.get_task_by_id(task.id)
    console.print(f"{task.ref} is now [bold]{task.state.value}[/bold]")
    store.close()


# ---------------------------------------------------------------------------
# plan and schedule - decomposition, then safe parallelism
# ---------------------------------------------------------------------------


@app.command()
def plan(
    objective: Annotated[str, typer.Argument(help="What the work is, in one sentence.")],
    agent: Annotated[str, typer.Option("--agent", help="Registered agent to plan with.")] = "claude",
    constraint: Annotated[list[str] | None, typer.Option("--constraint", help="Something the plan must respect. Repeatable.")] = None,
    unsafe_no_scope: Annotated[bool, typer.Option("--unsafe-no-scope", help="Launch even if the agent cannot enforce file scope.")] = False,
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip install commands when provisioning.")] = False,
    promote: Annotated[bool, typer.Option("--promote", help="Promote the proposals immediately instead of leaving them DISCOVERED.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Decompose work into tasks, by running a planner as a task.

    The planner is not privileged machinery (README §8.1): it gets a worktree, a
    budget, a run and an event log like any other task, so planning is inspectable,
    interruptible and chargeable. Its write scope is the plan file and nothing
    else, and its read scope is the repository - it can look at everything and
    change nothing.

    What it proposes enters DISCOVERED. Planning is a suggestion; scheduling it is
    a decision, and `pegasus task promote` is where that one is made.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        agent_row = store.get_agent(agent)
    except NotFound as exc:
        _fail(str(exc))

    task = planner_mod.create_planning_task(store, proj, objective)
    console.print(f"planning as [green]{task.ref}[/green] [dim]{task.title}[/dim]")

    pipeline = TaskPipeline(
        store, proj, require_scope_enforcement=not unsafe_no_scope, integrate=False
    )
    try:
        task = pipeline.prepare(task, install=not no_install)
        adapter = _adapter_for(store, agent_row)
        outcome = pipeline.execute(
            task,
            adapter,
            agent_row,
            prompt=planner_mod.planning_prompt(objective, list(constraint or [])),
        )
    except (PipelineError, WorktreeError, AdapterError) as exc:
        _fail(str(exc))

    console.print(f"  planner run ended [bold]{outcome.exit_class.value}[/bold]")
    workspace = store.workspace_for_task(task.id)
    try:
        parsed = planner_mod.read_plan(workspace.path)
        ingested = planner_mod.ingest(store, proj, parsed, parent=task)
    except planner_mod.PlanError as exc:
        # A plan that cannot be read is a planning run that did not succeed.
        # Inventing a decomposition here would be the most expensive guess in
        # the system.
        _fail(str(exc))

    console.print(f"  proposed {len(ingested.tasks)} task(s):")
    for proposed in ingested.tasks:
        scope = ", ".join(s.path_glob for s in store.list_scope(proposed.id) if s.mode is ScopeMode.WRITE)
        console.print(f"    [green]{proposed.ref}[/green] {proposed.title} [dim]{scope}[/dim]")
    for line in ingested.conflicts:
        console.print(f"    [yellow]conflict[/yellow] {line}")
    for note in ingested.notes:
        console.print(f"    [dim]{note}[/dim]")

    if promote:
        for promoted in planner_mod.promote_all(store, ingested.tasks):
            console.print(f"    {promoted.ref} is now {promoted.state.value}")
    else:
        console.print("  [dim]review them, then `pegasus task promote <ref>`[/dim]")
    store.close()


@app.command()
def schedule(
    limit: Annotated[int | None, typer.Option("--limit", help="At most this many slots.")] = None,
    run_them: Annotated[bool, typer.Option("--run", help="Actually launch the frontier, one process per task.")] = False,
    timeout: Annotated[int | None, typer.Option("--timeout", help="Seconds to wait for each launched run.")] = None,
    project: ProjectOpt = None,
) -> None:
    """Show - or launch - the set of tasks that may safely start right now.

    Safe parallelism, not maximum parallelism (§10): the frontier is what survives
    dependencies, file conflicts, per-account provider capacity, the machine's own
    cap, and the global breaker. Everything it will not schedule is listed with the
    reason, because "nothing started" without an explanation is the failure that
    makes an orchestrator impossible to trust.

    `--run` launches one `pegasus run` process per slot and waits. A process each,
    deliberately: that is what the architecture already is, and it is what makes
    the parallelism real.
    """
    store = _store()
    proj = _resolve_project(store, project)
    scheduler = Scheduler(store, proj)
    plan_now = scheduler.frontier(limit=limit)

    if plan_now.halted:
        _fail(f"scheduling halted: {plan_now.halt_reason}")

    if plan_now.slots:
        table = Table("ready now", "agent", "why", box=None, pad_edge=False)
        for slot in plan_now.slots:
            table.add_row(slot.task.ref, slot.agent.name, slot.reason)
        console.print(table)
    else:
        console.print("[dim]nothing can start right now[/dim]")

    for task, why in plan_now.skipped:
        console.print(f"  [yellow]{task.ref}[/yellow] [dim]{why}[/dim]")
    for note in plan_now.notes:
        console.print(f"  [dim]{note}[/dim]")

    if not run_them:
        store.close()
        raise typer.Exit(0 if plan_now.slots else 1)

    console.print(f"launching {len(plan_now.slots)} run(s) in parallel")
    execution = scheduler.execute(plan_now, timeout=timeout)
    for ref, code in execution.results:
        colour = "green" if code == 0 else "yellow"
        state = store.get_task(proj.id, ref).state.value
        console.print(f"  [{colour}]{ref}[/{colour}] exited {code}; task is {state}")
    store.close()
    raise typer.Exit(0 if execution.ok else 1)


# ---------------------------------------------------------------------------
# memory - what the repository cannot answer
# ---------------------------------------------------------------------------


@memory_app.command("add")
def memory_add(
    statement: Annotated[str, typer.Argument(help="The fact, in one sentence.")],
    kind: Annotated[MemoryKind, typer.Option("--kind", help="What sort of fact this is.")] = MemoryKind.DECISION,
    detail: Annotated[str, typer.Option("--detail", help="Why, or what was rejected.")] = "",
    confidence: Annotated[float, typer.Option("--confidence", help="0 to 1. Low-confidence entries lose to current code.")] = 0.9,
    path: Annotated[list[str] | None, typer.Option("--path", help="A file this is about. Repeatable.")] = None,
    task: Annotated[str | None, typer.Option("--task", help="Task this came from. Must be COMPLETED.")] = None,
    project: ProjectOpt = None,
) -> None:
    """Record something the repository cannot tell the next agent.

    Only what is *not* re-derivable from the code belongs here (README §12.1):
    why an approach was chosen, what was tried and rejected, a constraint with no
    visible cause. Which files implement a feature is recomputed, because a stale
    answer to that is worse than no answer.
    """
    store = _store()
    proj = _resolve_project(store, project)
    source = None
    if task:
        try:
            source = store.get_task(proj.id, task)
        except NotFound as exc:
            _fail(str(exc))

    try:
        written = memory_mod.remember(
            store,
            proj,
            kind,
            statement,
            detail=detail,
            confidence=confidence,
            task=source,
            paths=list(path or []),
        )
    except memory_mod.MemoryError_ as exc:
        _fail(str(exc))

    console.print(f"[green]#{written.memory.id}[/green] {written.memory.statement}")
    for other in written.contradicts:
        # Surfaced, never resolved: which of two contradicting facts is true is not
        # something this can decide.
        console.print(f"  [yellow]contradicts #{other.id}[/yellow] {other.statement}")
    store.close()


@memory_app.command("propose")
def memory_propose(
    statement: Annotated[str, typer.Argument(help="The fact, in one sentence.")],
    why: Annotated[str, typer.Option("--why", help="The reasoning behind it.")] = "",
    thread: Annotated[
        str | None,
        typer.Option("--thread", help="Conversation this came from, e.g. C-002."),
    ] = None,
    paths: Annotated[
        list[str] | None,
        typer.Option("--path", help="Files this is about. Repeatable."),
    ] = None,
    project: ProjectOpt = None,
) -> None:
    """Suggest something durable about this project. A person confirms it.

    The command form of the `remember` tool, and the way a *runtime* provider
    reaches it. Claude Code brings its own fixed tool set and cannot be handed
    PEGASUS's, so the route that works there is the one it already has: a shell
    command, judged by the same scope boundary as any other.

    Nothing proposed here is used anywhere until somebody confirms it in the
    Memory tab. That is the whole point - section 12.2 forbids an agent writing
    unverified facts about its own work, and a model mid-conversation is exactly
    that situation.
    """
    store = _store()
    proj = _resolve_project(store, project)
    statement = statement.strip()
    if not statement:
        _fail("a proposal needs a statement")

    existing = {
        m.statement
        for m in store.list_memory(
            proj.id, include_invalidated=True, include_proposals=True, limit=500
        )
    }
    if statement in existing:
        console.print("[dim]already recorded; nothing to add[/dim]")
        store.close()
        return

    entry = store.add_memory(
        proj.id,
        MemoryKind.DECISION,
        statement,
        detail=why,
        confidence=0.5,
        source_paths=paths or [],
        confirmed_by=None,
        proposed_by=thread or os.environ.get("PEGASUS_THREAD"),
    )
    console.print(f"[green]proposed[/green] #{entry.id}: {statement}")
    console.print("  [dim]waiting for a person to confirm it in the Memory tab[/dim]")
    store.close()


@memory_app.command("list")
def memory_list(
    kind: Annotated[MemoryKind | None, typer.Option("--kind")] = None,
    revoked: Annotated[bool, typer.Option("--revoked", help="Include invalidated entries.")] = False,
    project: ProjectOpt = None,
) -> None:
    """List durable memory, most confident first."""
    store = _store()
    proj = _resolve_project(store, project)
    entries = store.list_memory(proj.id, kind, include_invalidated=revoked)
    if not entries:
        console.print("[dim]no memory recorded[/dim]")
        store.close()
        raise typer.Exit()

    table = Table("id", "kind", "conf", "statement", "source", box=None, pad_edge=False)
    for entry in entries:
        source = entry.source_commit[:12] if entry.source_commit else ""
        if not entry.is_live:
            source = f"[dim]revoked: {entry.invalidated_reason or ''}[/dim]"
        table.add_row(
            str(entry.id),
            entry.kind.value.lower(),
            f"{entry.confidence:.2f}",
            entry.statement,
            source,
        )
    console.print(table)
    store.close()


@memory_app.command("search")
def memory_search(
    query: Annotated[str, typer.Argument(help="Words to look for.")],
    limit: Annotated[int, typer.Option("--limit")] = 20,
    project: ProjectOpt = None,
) -> None:
    """Search live memory. This is what a context packet asks."""
    store = _store()
    proj = _resolve_project(store, project)
    found = memory_mod.search(store, proj, query, limit=limit)
    if not found:
        console.print("[dim]nothing matched[/dim]")
        store.close()
        raise typer.Exit(1)
    for line in memory_mod.as_lines(found):
        console.print(f"  {line}")
    store.close()


@memory_app.command("show")
def memory_show(
    memory_id: Annotated[int, typer.Argument(help="Memory id.")],
    project: ProjectOpt = None,
) -> None:
    """One entry with its provenance and its contradictions."""
    store = _store()
    _resolve_project(store, project)
    try:
        entry = store.get_memory(memory_id)
    except NotFound as exc:
        _fail(str(exc))

    console.print(f"[bold]#{entry.id}[/bold] [{entry.kind.value.lower()}] {entry.statement}")
    if entry.detail:
        console.print(f"  {entry.detail}")
    console.print(f"  confidence : {entry.confidence:.2f}")
    if entry.source_task_id:
        source = store.get_task_by_id(entry.source_task_id)
        console.print(f"  from task  : {source.ref} ({source.state.value})")
    if entry.source_commit:
        console.print(f"  commit     : {entry.source_commit[:12]}")
    if entry.source_paths:
        console.print(f"  files      : {', '.join(entry.source_paths[:10])}")
    if not entry.is_live:
        console.print(f"  [yellow]revoked[/yellow] {entry.invalidated_at}: {entry.invalidated_reason}")
    for edge in store.memory_edges(entry.id, memory_mod.CONTRADICTS):
        other = edge.to_memory_id if edge.from_memory_id == entry.id else edge.from_memory_id
        console.print(f"  [yellow]contradicts[/yellow] #{other}: {store.get_memory(other).statement}")
    store.close()


@memory_app.command("revoke")
def memory_revoke(
    memory_id: Annotated[int, typer.Argument(help="Memory id.")],
    reason: Annotated[str, typer.Option("--reason", help="Why it no longer holds.")] = "",
    project: ProjectOpt = None,
) -> None:
    """Invalidate an entry. Never deleted: a belief that turned out to be wrong is
    itself a fact about the project, and deleting it would silently rewrite the
    provenance of every context packet that ever carried it."""
    store = _store()
    _resolve_project(store, project)
    try:
        entry = memory_mod.invalidate(store, memory_id, reason or "revoked by a human")
    except NotFound as exc:
        _fail(str(exc))
    console.print(f"#{entry.id} revoked [dim]{entry.invalidated_reason}[/dim]")
    store.close()


@memory_app.command("conflicts")
def memory_conflicts(project: ProjectOpt = None) -> None:
    """List contradicting pairs. Surfaced rather than resolved (§12.2)."""
    store = _store()
    proj = _resolve_project(store, project)
    seen: set[tuple[int, int]] = set()
    found = 0
    for entry in store.list_memory(proj.id, limit=500):
        for edge in store.memory_edges(entry.id, memory_mod.CONTRADICTS):
            key = (min(edge.from_memory_id, edge.to_memory_id), max(edge.from_memory_id, edge.to_memory_id))
            if key in seen:
                continue
            seen.add(key)
            left, right = store.get_memory(key[0]), store.get_memory(key[1])
            if not (left.is_live and right.is_live):
                continue
            found += 1
            console.print(f"[yellow]#{left.id}[/yellow] {left.statement}")
            console.print(f"[yellow]#{right.id}[/yellow] {right.statement}")
            console.print(f"  [dim]pegasus memory revoke <id> --reason ...[/dim]")
    if not found:
        console.print("[green]no contradictions[/green]")
    store.close()
    raise typer.Exit(1 if found else 0)


@task_app.command("reopen")
def task_reopen(
    ref: Annotated[str, typer.Argument(help="Completed or cancelled task ref.")],
    reason: Annotated[str, typer.Option("--reason", help="Why it is being reopened.")] = "",
    project: ProjectOpt = None,
) -> None:
    """Reopen a task, revoking what it taught the project.

    Completion is reversible (§18), and §12.2 is explicit that reverting, reopening
    or superseding a task revokes the memory it produced: if the work no longer
    stands, neither does the reasoning behind it.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    try:
        task = store.set_task_state(task.id, TaskState.REOPENED)
    except Exception as exc:
        _fail(str(exc))

    revoked = memory_mod.revoke_for_task(store, task, reason)
    console.print(f"{task.ref} is now [bold]REOPENED[/bold]")
    for entry in revoked:
        console.print(f"  [yellow]revoked memory #{entry.id}[/yellow] {entry.statement}")
    console.print(f"  [dim]pegasus task requeue {task.ref}[/dim]")
    store.close()


@task_app.command("requeue")
def task_requeue(
    ref: Annotated[str, typer.Argument(help="Reopened task ref.")],
    project: ProjectOpt = None,
) -> None:
    """Put a reopened task back where the scheduler can find it.

    `reopen` stops at REOPENED on purpose - revoking what a task taught is a
    separate decision from putting it back in the queue. This is the second half.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    pipeline = TaskPipeline(store, proj)
    try:
        task = pipeline.requeue(task)
    except PipelineError as exc:
        _fail(str(exc))

    console.print(f"{task.ref} is now [bold]{task.state.value}[/bold]")
    store.close()


# ---------------------------------------------------------------------------
# dashboard - a view over the state, never a second control plane
# ---------------------------------------------------------------------------


@app.command()
def doctor() -> None:
    """Check this machine can run PEGASUS: Python, git, the agent CLIs, and that
    the write-boundary hook actually launches and refuses what it should."""
    from . import doctor as doctor_mod

    result = doctor_mod.report(doctor_mod.run_checks())
    for check in result["checks"]:
        mark = "[green]ok[/green]  " if check["ok"] else ("[red]FAIL[/red]" if check["required"] else "[yellow]--[/yellow]  ")
        console.print(f"{mark} {check['label']}: [dim]{check['detail']}[/dim]")
        if not check["ok"] and check["fix"]:
            console.print(f"      {check['fix']}")
    if not result["has_agent"]:
        console.print("[yellow]no coding agent CLI found[/yellow] - chat needs Claude Code, agy, or an API key")
    if not result["ready"]:
        raise typer.Exit(1)


@app.command()
def dashboard(
    host: Annotated[str, typer.Option("--host", help="Interface to bind. Localhost by default.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Port to listen on.")] = 8787,
    reconcile_first: Annotated[bool, typer.Option("--reconcile/--no-reconcile", help="Reconcile every project before serving.")] = True,
    reload: Annotated[bool, typer.Option("--reload", help="Enable auto-reload on code changes.")] = False,
    token: Annotated[
        str | None,
        typer.Option(
            "--token",
            help="Login token. Defaults to PEGASUS_DASHBOARD_TOKEN, else a new random one per launch.",
            envvar="PEGASUS_DASHBOARD_TOKEN",
            show_envvar=False,
        ),
    ] = None,
    insecure_no_token: Annotated[
        bool,
        typer.Option(
            "--insecure-no-token",
            help="Serve with no login. Any web page open in this machine's browser can then drive PEGASUS.",
        ),
    ] = False,
    supervisor_pid: Annotated[
        int | None,
        typer.Option(
            "--supervisor-pid",
            help="Shut down when this process exits. For a supervisor such as the desktop app.",
            envvar="PEGASUS_SUPERVISOR_PID",
            show_envvar=False,
        ),
    ] = None,
) -> None:
    """Serve the web dashboard.

    Binds to localhost by default, and requires a per-launch login token: every
    web page open in this machine's browser is also on localhost, so binding
    alone keeps nobody out (pegasus/apiguard.py). Open the link this prints; it
    sets a cookie and the token leaves the address bar. Exposing the dashboard
    on a network interface is a decision, not a default.

    Reconciliation runs first because a dashboard started after a crash would
    otherwise open on a screen full of tasks the database only *believes* are
    running.
    """
    try:
        from . import api as api_mod
    except Exception as exc:  # pragma: no cover - import-time environment problem
        _fail(str(exc))

    store = _store()
    if reconcile_first:
        for proj in store.list_projects():
            try:
                report = reconcile_mod.reconcile(store, proj)
            except Exception as exc:  # one broken project must not stop the dashboard, as in the API's own startup pass
                err.print(
                    f"[yellow]{proj.name}: skipped reconcile[/yellow] "
                    f"[dim]({proj.repo_path}: {str(exc).strip().splitlines()[-1] if str(exc).strip() else type(exc).__name__})[/dim]"
                )
                continue
            if report.repairs:
                console.print(f"[yellow]{proj.name}: {len(report.repairs)} repair(s) at startup[/yellow]")
    projects = store.list_projects()
    store.close()

    if not projects:
        err.print("[yellow]no projects registered[/yellow] - run `pegasus init <repo>` first.")

    if not api_mod.ui_is_built():
        console.print(
            "[dim]the built frontend is missing; serving the API only.\n"
            "  cd web && npm install && npm run build[/dim]"
        )
    from . import apiguard

    if insecure_no_token:
        token = None
        err.print(
            "[red]serving with no login[/red] - any web page open in this machine's "
            "browser can read and drive this dashboard."
        )
        console.print(f"dashboard on [bold]http://{host}:{port}[/bold]  [dim]ctrl-c to stop[/dim]")
    else:
        token = token or apiguard.new_token()
        shown = "127.0.0.1" if host in apiguard.WILDCARD_HOSTS else host
        # The link carries the token once; the guard swaps it for a cookie and
        # redirects it out of the address bar.
        console.print(
            f"dashboard on [bold]http://{shown}:{port}/?token={token}[/bold]  [dim]ctrl-c to stop[/dim]",
            soft_wrap=True,
        )
    try:
        api_mod.serve(
            host=host, port=port, reload=reload, token=token,
            supervisor_pid=supervisor_pid,
        )
    except api_mod.ApiError as exc:
        _fail(str(exc))


# ---------------------------------------------------------------------------
# integrate - the second gate
# ---------------------------------------------------------------------------


@app.command()
def integrate(
    ref: Annotated[str | None, typer.Argument(help="Task ref, e.g. T-001. Omit for --status.")] = None,
    status: Annotated[bool, typer.Option("--status", help="Show the integration branch instead of merging.")] = False,
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip install commands in the integration workspace.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Merge a verified task into the integration branch and re-run the checks.

    Verification in an isolated worktree proves a change worked against a base
    that may no longer exist. Several parallel tasks can each be green and
    collectively broken, so this is the gate that grants COMPLETED.

    A failure here is not the task's own correctness failing: INTEGRATION_FAILURE
    means the merged suite went red, CONFLICT means git could not produce a merged
    tree at all, and the merge is rolled back either way so the next task's gate
    is not judged against this one's breakage.
    """
    store = _store()
    proj = _resolve_project(store, project)
    gate = IntegrationGate(store, proj)

    if status or ref is None:
        state = gate.state()
        console.print(f"integration branch: [bold]{state['branch']}[/bold]")
        if not state["exists"]:
            console.print("  [dim]not created yet; the first integration makes it[/dim]")
        else:
            console.print(f"  head: {str(state['head'])[:12]}")
        if state["workspace"]:
            console.print(f"  workspace: {state['workspace']}")
        integrated = state["integrated"]
        console.print(f"  integrated: {', '.join(integrated) if integrated else '(none)'}")
        store.close()
        raise typer.Exit()

    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    try:
        outcome = gate.integrate(task, install=not no_install)
    except (IntegrationError, WorktreeError) as exc:
        _fail(str(exc))

    if outcome.conflicts:
        console.print(f"[red]merge conflict[/red] [dim]{outcome.reason}[/dim]")
        for path in outcome.conflicts[:10]:
            console.print(f"    {path}")
    elif outcome.passed:
        console.print(f"[green]integrated[/green] {outcome.commit[:12] if outcome.commit else ''}")
    else:
        console.print(f"[red]integration failed[/red] [dim]{outcome.reason}[/dim]")
        if outcome.rolled_back:
            console.print("  [dim]the merge was rolled back; the task branch is untouched[/dim]")

    task = store.get_task_by_id(task.id)
    _print_integration_state(store, task)
    completed = task.state is TaskState.COMPLETED
    store.close()
    raise typer.Exit(0 if completed else 1)


# ---------------------------------------------------------------------------
# reconcile - make the database agree with reality again
# ---------------------------------------------------------------------------


@app.command()
def reconcile(
    all_projects: Annotated[bool, typer.Option("--all", help="Reconcile every registered project.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Check every in-flight task against reality and correct the record.

    Run this after the orchestrator, the machine, or a terminal died while agents
    were working. It asks whether each open run is still beating, whether the
    worktrees and branches it recorded still exist, and repairs what it can:
    an abandoned run is closed and checkpointed, a stranded task becomes
    INTERRUPTED and therefore resumable, and a task whose branch has vanished is
    escalated rather than restarted from nothing.

    A run that is still beating is left completely alone, so this is safe to run
    while other agents are working.

    A deliberate stop whose runner stopped beating is completed here too, and it
    runs first: a pause somebody asked for is their decision, and reporting it as
    an INTERRUPTED crash - which is what the generic repair would call it - would
    record the user's own act as a fault.
    """
    store = _store()
    projects = store.list_projects() if all_projects else [_resolve_project(store, project)]

    total = 0
    for proj in projects:
        for escalation in reconcile_mod.watchdog(store, proj):
            total += 1
            console.print(
                f"  [yellow]stop[/yellow] {escalation.task_ref}: pending "
                f"{escalation.intent} completed by the watchdog "
                f"[dim]({escalation.action})[/dim]"
            )
        report = reconcile_mod.reconcile(store, proj)
        total += len(report.repairs)
        header = (
            f"[bold]{proj.name}[/bold] "
            f"[dim]{report.tasks_checked} task(s), {report.runs_checked} open run(s)[/dim]"
        )
        console.print(header)
        for repair in report.repairs:
            console.print(f"  [yellow]{repair.kind}[/yellow] {repair}")
        for run in report.live:
            task = store.get_task_by_id(run.task_id)
            console.print(
                f"  [green]live[/green] {task.ref} run #{run.attempt} "
                f"[dim]still beating; left alone[/dim]"
            )
        if not report.repairs:
            console.print("  [dim]nothing to repair[/dim]")

    store.close()
    console.print(f"[dim]{total} repair(s)[/dim]")


# ---------------------------------------------------------------------------
# graph - dependencies and conflicts, one structure
# ---------------------------------------------------------------------------


def _print_new_conflicts(sync, task_id: int) -> None:
    """Report only the conflicts this task just introduced."""
    for conflict in sync.recorded:
        if task_id not in conflict.key:
            continue
        other = conflict.right if conflict.left.id == task_id else conflict.left
        console.print(
            f"  [yellow]conflicts with {other.ref}[/yellow] [dim]{conflict.reason}[/dim]"
        )


@graph_app.command("show")
def graph_show(project: ProjectOpt = None) -> None:
    """Every task with what it waits for, what waits for it, and what it collides with."""
    store = _store()
    proj = _resolve_project(store, project)
    graph = TaskGraph(store, proj)

    rows = list(graph.describe())
    if not rows:
        console.print("[dim]no tasks[/dim]")
        store.close()
        raise typer.Exit()

    table = Table(
        "ref", "state", "depends on", "unblocks", "conflicts", "title",
        box=None, pad_edge=False,
    )
    for task, deps, dependents, conflicts in rows:
        table.add_row(
            task.ref,
            task.state.value,
            ", ".join(t.ref for t in deps) or "-",
            ", ".join(t.ref for t in dependents) or "-",
            ", ".join(t.ref for t in conflicts) or "-",
            task.title,
        )
    console.print(table)

    cycle = graph.find_cycle()
    if cycle:
        console.print(f"[red]cycle:[/red] {' -> '.join(cycle)}")
    store.close()


@graph_app.command("conflicts")
def graph_conflicts(
    record: Annotated[bool, typer.Option("--record", help="Write the overlaps as CONFLICTS_WITH edges.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Report tasks whose declared write scopes could claim the same file.

    Computed from declared scope rather than from the worktrees, because the point
    of predicting scope is to answer this before either task has written anything.
    Nothing here changes a task's scope: an overlap is the signal that the
    decomposition was wrong, and quietly merging scopes would erase it.
    """
    store = _store()
    proj = _resolve_project(store, project)
    graph = TaskGraph(store, proj)

    sync = graph.refresh_conflicts() if record else None
    conflicts = graph.detect_conflicts()
    if not conflicts:
        console.print("[green]no overlapping write scopes[/green]")
        store.close()
        raise typer.Exit()

    unresolved = 0
    for conflict in conflicts:
        ordered = graph.is_ordered(*conflict.key)
        unresolved += 0 if ordered else 1
        label = "[dim]serialized[/dim]" if ordered else "[yellow]unresolved[/yellow]"
        console.print(f"{conflict.left.ref} <-> {conflict.right.ref}  {label}")
        for left_glob, right_glob in conflict.globs:
            console.print(f"    {left_glob}  ~  {right_glob}")
        if not ordered:
            console.print(
                f"    [dim]pegasus graph resolve {conflict.left.ref} {conflict.right.ref}[/dim]"
            )
    if sync is not None:
        console.print(
            f"[dim]recorded {len(sync.recorded)}, cleared {len(sync.cleared)}, "
            f"already serialized {len(sync.ordered)}[/dim]"
        )
    store.close()
    raise typer.Exit(1 if unresolved else 0)


@graph_app.command("resolve")
def graph_resolve(
    first: Annotated[str, typer.Argument(help="Task that runs first.")],
    second: Annotated[str, typer.Argument(help="Task that runs after it.")],
    reason: Annotated[str | None, typer.Option("--reason")] = None,
    project: ProjectOpt = None,
) -> None:
    """Orient a conflict into an ordering edge, which is the human decision.

    Which task goes first is policy - risk, size, or whichever ordering unblocks
    more downstream work - so it is taken from you rather than guessed. File scope
    is left exactly as declared.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        first_task = store.get_task(proj.id, first)
        second_task = store.get_task(proj.id, second)
    except NotFound as exc:
        _fail(str(exc))

    graph = TaskGraph(store, proj)
    try:
        graph.resolve_conflict(first_task, second_task, reason)
    except GraphError as exc:
        _fail(str(exc))

    second_task = store.get_task_by_id(second_task.id)
    if store.unmet_dependencies(second_task.id) and can_transition(
        second_task.state, TaskState.BLOCKED
    ):
        store.set_task_state(second_task.id, TaskState.BLOCKED)
    console.print(f"{second_task.ref} now runs after {first_task.ref}")
    console.print("  [dim]scope unchanged; the overlap stays visible in `pegasus scope show`[/dim]")
    store.close()


@graph_app.command("cycles")
def graph_cycles(project: ProjectOpt = None) -> None:
    """Report any circular dependency. A cycle is unschedulable, not merely slow."""
    store = _store()
    proj = _resolve_project(store, project)
    cycle = TaskGraph(store, proj).find_cycle()
    store.close()
    if cycle is None:
        console.print("[green]no cycles[/green]")
        raise typer.Exit()
    console.print(f"[red]cycle:[/red] {' -> '.join(cycle)}")
    raise typer.Exit(1)


# ---------------------------------------------------------------------------
# workspace - isolated worktrees
# ---------------------------------------------------------------------------


def _manager(store: Store, project_name: str | None) -> tuple[WorktreeManager, Any]:
    proj = _resolve_project(store, project_name)
    return WorktreeManager(store, proj), proj


@workspace_app.command("provision")
def workspace_provision(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-001.")],
    base: Annotated[str | None, typer.Option("--base", help="Branch or commit to start from.")] = None,
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip the project's install commands.")] = False,
    no_reuse: Annotated[bool, typer.Option("--no-reuse", help="Force a fresh worktree.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Give a task its own worktree, branch and scoped environment."""
    store = _store()
    manager, proj = _manager(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    try:
        result = manager.acquire(task, base=base, install=not no_install, reuse=not no_reuse)
    except (WorktreeError, gitutil.GitError) as exc:
        _fail(str(exc))

    ws = result.workspace
    console.print(
        f"[green]{'reused' if result.reused else 'created'}[/green] workspace for {task.ref}"
    )
    console.print(f"  path   : {ws.path}")
    console.print(f"  branch : {ws.branch}")
    console.print(f"  base   : {(store.get_task_by_id(task.id).base_commit or '')[:12]}")
    console.print(f"  took   : {result.seconds:.1f}s  [dim]{ws.disk_bytes or 0:,} bytes[/dim]")
    if result.env_written:
        console.print("  env    : generated scoped .env [dim](test placeholders, not real secrets)[/dim]")
    for step in result.steps:
        mark = "[green]ok[/green]" if step.ok else "[red]failed[/red]"
        console.print(f"  install: {step.command}  {mark} [dim]{step.seconds:.1f}s[/dim]")
        if not step.ok and step.stderr_tail:
            console.print(f"    [dim]{step.stderr_tail.strip()[-300:]}[/dim]")
    if not result.ok:
        console.print(
            "[yellow]provisioning finished with failures[/yellow]; the worktree exists but "
            "an agent may not be able to build or test in it"
        )
        store.close()
        raise typer.Exit(1)
    store.close()


@workspace_app.command("list")
def workspace_list(project: ProjectOpt = None) -> None:
    """List workspaces and their measured provisioning cost."""
    store = _store()
    manager, proj = _manager(store, project)
    workspaces = store.list_workspaces(proj.id)
    if not workspaces:
        console.print("[dim]no workspaces[/dim]")
        store.close()
        raise typer.Exit()

    tasks = {t.id: t.ref for t in store.list_tasks(proj.id)}
    table = Table("id", "task", "state", "branch", "provision", "size", "path", box=None, pad_edge=False)
    for w in workspaces:
        table.add_row(
            str(w.id),
            tasks.get(w.task_id, "-") if w.task_id else "-",
            w.state.value,
            w.branch or "-",
            f"{w.provision_seconds:.1f}s" if w.provision_seconds else "-",
            f"{w.disk_bytes / 1_048_576:.0f} MB" if w.disk_bytes else "-",
            w.path,
        )
    console.print(table)

    usage = manager.usage()
    if usage["mean_provision_seconds"]:
        console.print(
            f"[dim]{usage['workspaces']} live, {usage['disk_bytes'] / 1_048_576:.0f} MB total, "
            f"mean provision {usage['mean_provision_seconds']:.1f}s[/dim]"
        )
    store.close()


@workspace_app.command("release")
def workspace_release(
    ref: Annotated[str, typer.Argument(help="Task ref whose workspace to release.")],
    project: ProjectOpt = None,
) -> None:
    """Hand a workspace back. The directory survives so failures stay inspectable."""
    store = _store()
    manager, proj = _manager(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))
    workspace = store.workspace_for_task(task.id)
    if workspace is None:
        _fail(f"{task.ref} has no active workspace")
    try:
        released = manager.release(workspace.id)
    except WorktreeError as exc:
        _fail(str(exc))
    console.print(f"released {released.path} [dim](kept for inspection and reuse)[/dim]")
    store.close()


@workspace_app.command("reclaim")
def workspace_reclaim(
    workspace_id: Annotated[int, typer.Argument(help="Workspace id from `workspace list`.")],
    force: Annotated[bool, typer.Option("--force", help="Discard uncommitted work in the worktree.")] = False,
    delete_branch: Annotated[bool, typer.Option("--delete-branch", help="Also delete the task branch.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Delete a workspace directory for good. The branch survives unless asked."""
    store = _store()
    manager, _proj = _manager(store, project)
    try:
        reclaimed = manager.reclaim(workspace_id, force=force, delete_branch=delete_branch)
    except (WorktreeError, NotFound, gitutil.GitError) as exc:
        _fail(str(exc))
    console.print(f"reclaimed {reclaimed.path}")
    store.close()


@workspace_app.command("gc")
def workspace_gc(
    max_age_days: Annotated[int | None, typer.Option("--max-age-days")] = None,
    max_count: Annotated[int | None, typer.Option("--max-count")] = None,
    force: Annotated[bool, typer.Option("--force", help="Reclaim even with uncommitted work.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Reclaim released workspaces past retention, bounded by age and by count."""
    store = _store()
    manager, _proj = _manager(store, project)
    try:
        reclaimed = manager.gc(max_age_days=max_age_days, max_count=max_count, force=force)
    except (WorktreeError, gitutil.GitError) as exc:
        _fail(str(exc))
    if not reclaimed:
        console.print("[dim]nothing past retention[/dim]")
    for w in reclaimed:
        console.print(f"reclaimed {w.path}")
    store.close()


@workspace_app.command("reconcile")
def workspace_reconcile(project: ProjectOpt = None) -> None:
    """Repair disagreements between the workspace table, Git and the filesystem."""
    store = _store()
    manager, _proj = _manager(store, project)
    repairs = manager.reconcile()
    if not repairs:
        console.print("[green]consistent[/green] [dim]no repairs needed[/dim]")
    for line in repairs:
        console.print(f"  {line}")
    store.close()


# ---------------------------------------------------------------------------
# run log and budgets
# ---------------------------------------------------------------------------


@task_app.command("approve")
def task_approve(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-001.")],
    by: Annotated[str, typer.Option("--by", help="Who approved it.")] = "human",
    notes: Annotated[str, typer.Option("--notes", help="Why.")] = "",
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip install commands in the integration workspace.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Approve a task waiting in REVIEWING, then run the integration gate.

    Approval is not completion. A change a person is happy with can still fail
    once merged with everything else, and that outcome is deliberately separable
    from "the reviewer said no".
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    pipeline = TaskPipeline(store, proj)
    try:
        review = pipeline.approve(task, approved_by=by, notes=notes, install=not no_install)
    except (PipelineError, IntegrationError) as exc:
        _fail(str(exc))

    task = store.get_task_by_id(task.id)
    console.print(f"{task.ref} approved by {review.approved_by}")
    _print_integration_state(store, task)
    completed = task.state is TaskState.COMPLETED
    store.close()
    raise typer.Exit(0 if completed else 1)


@task_app.command("settle")
def task_settle(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-012.")],
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip install commands in the task and integration workspaces.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Take work already on a task's branch through verify, review and integration.

    No agent runs. This is how changes adopted from a conversation are judged,
    and the retry when that was interrupted: a task left in VERIFYING by a
    settle process that died is picked up again by running this. It also takes
    a NO_CHECKS task through once checks exist, retries an INTEGRATION_FAILURE,
    and merges an approved task whose merge was queued behind another.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    pipeline = TaskPipeline(store, proj)
    refusal = pipeline.settle_refusal(task)
    if refusal:
        _fail(refusal)
    # Held for the whole settle, so a second one (a double-clicked retry) is an
    # answer instead of two suites running in one worktree.
    guard = locks.settle_lock(proj.name, task.ref)
    try:
        guard.acquire(timeout=0, holder={"task": task.ref})
    except locks.LockBusy:
        _fail(f"{task.ref} is already being settled")
    try:
        result = pipeline.settle(task, install=not no_install)
    except (PipelineError, IntegrationError, WorktreeError) as exc:
        _fail(str(exc))
    finally:
        guard.release()

    if result.verification is not None:
        _print_verification(result.verification)
    task = store.get_task_by_id(task.id)
    if result.review is not None and not result.review.approved:
        console.print(
            f"  review: [yellow]awaiting a human[/yellow] "
            f"[dim]{result.review.notes or result.review.risk_tier.value + ' risk'}[/dim]"
        )
        console.print(f"  [dim]pegasus task approve {task.ref} --by <name>[/dim]")
    _print_integration_state(store, task)
    if result.reason:
        console.print(f"  [dim]{result.reason}[/dim]")
    completed = task.state is TaskState.COMPLETED
    store.close()
    raise typer.Exit(0 if completed else 1)


@task_app.command("adopt")
def task_adopt(
    thread_ref: Annotated[str, typer.Argument(help="Conversation ref, e.g. C-003.")],
    title: Annotated[str, typer.Option("--title", help="What the change is, for the task list.")],
    objective: Annotated[str, typer.Option("--objective", help="What done looks like; shown to an agent if it needs fixing.")] = "",
    path: Annotated[
        list[str] | None,
        typer.Option("--path", help="A changed file to include. Repeatable. Defaults to everything inside the conversation's grants."),
    ] = None,
    by: Annotated[str, typer.Option("--by", help="Who adopted it.")] = "human",
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip install commands.")] = False,
    no_settle: Annotated[bool, typer.Option("--no-settle", help="Create the task and stop; settle it later.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Turn a conversation's working-tree changes into a task, then judge it.

    The selected files are copied into a new task worktree branched from your
    HEAD and committed there; your working tree is not touched. A file outside
    the conversation's write grants widens the task's scope to that file and
    means the task waits for your approval before it merges.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        thread = store.thread_by_ref(proj.id, thread_ref)
    except NotFound as exc:
        _fail(str(exc))

    if path:
        picks = [adopt_mod.Pick(path=p.replace("\\", "/")) for p in path]
    else:
        shown = adopt_mod.preview(store, proj, thread)
        if not shown.available:
            _fail(shown.reason)
        picks = [adopt_mod.Pick(path=p) for p in shown.selected]
        if not picks:
            _fail(
                f"nothing inside {thread.ref}'s write grants has changed; "
                "name the files with --path"
            )
    try:
        adopted = adopt_mod.adopt(
            store, proj, thread, title=title, picks=picks, objective=objective, by=by
        )
    except adopt_mod.AdoptError as exc:
        _fail(str(exc))

    console.print(
        f"adopted {len(adopted.files)} file(s) from {thread.ref} as "
        f"[bold]{adopted.task.ref}[/bold] [dim]{adopted.commit[:12]}[/dim]"
    )
    for name in adopted.widened:
        console.print(f"  [yellow]scope widened to[/yellow] {name}")
    if adopted.riders:
        console.print(
            f"  [yellow]HEAD carries {adopted.riders} commit(s) not on "
            f"{proj.default_branch}; they will be merged too[/yellow]"
        )
    console.print("  [dim]your working tree was not changed[/dim]")
    store.close()
    if no_settle:
        console.print(f"  [dim]pegasus task settle {adopted.task.ref}[/dim]")
        raise typer.Exit(0)
    task_settle(adopted.task.ref, no_install=no_install, project=proj.name)


def _print_integration_state(store: Store, task) -> None:
    """Say what the second gate did, from the record it wrote."""
    console.print(f"  task is now [bold]{task.state.value}[/bold]")
    record = store.latest_verification(task.id, VerificationKind.INTEGRATION)
    if record is None:
        return
    colour = "green" if record.passed else "red"
    console.print(
        f"  integration: [{colour}]{'passed' if record.passed else 'failed'}[/{colour}] "
        f"[dim]{record.commit_sha[:12] if record.commit_sha else ''}[/dim]"
    )
    for name in record.newly_failing:
        console.print(f"    [red]newly failing once merged[/red] {name}")


@task_app.command("decide")
def task_decide(
    statement: Annotated[
        str, typer.Argument(help="The choice, in one sentence.")
    ],
    why: Annotated[
        str, typer.Option("--why", help="Why it was chosen. This is the valuable half.")
    ] = "",
    rejected: Annotated[
        list[str] | None,
        typer.Option("--rejected", help="What was considered and not chosen. Repeatable."),
    ] = None,
    ref: Annotated[
        str | None,
        typer.Option("--task", help="Task ref. Defaults to PEGASUS_TASK, which a run exports."),
    ] = None,
    project: ProjectOpt = None,
) -> None:
    """Record *why* something was decided, while the work is happening.

    This is the missing input to the memory layer, and the reason it exists as a
    command rather than as something inferred later: section 12.1 says what
    deserves remembering is why an approach was chosen and what was rejected, and
    section 19.1 says that has to be captured **as work happens**. Files on disk
    and commits are free to reconstruct afterwards; the reasoning is not, and
    asking a dying agent to summarize it is the trap the design names explicitly.

    Written to the durable `decision` table, which `memory.harvest` folds into
    project memory once the task completes *and its checks pass*. Nothing written
    here becomes memory until then - an agent mid-run is an unreliable narrator
    about its own work, so its reasoning is held until the work is verified.

    An agent calls this from its shell during a run; a person can call it too.
    The task comes from `PEGASUS_TASK` when a run exported it, so the usual form
    inside a run is just:

        pegasus task decide "used a cursor, not an offset" --why "the table is 40M rows"
    """
    store = _store()
    proj = _resolve_project(store, project)
    ref = ref or os.environ.get("PEGASUS_TASK")
    if not ref:
        _fail("no task given and PEGASUS_TASK is not set")
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    # The run is optional: a decision outlives the run that made it, which is
    # why the `decision` table is task-scoped rather than run-scoped. Recorded
    # when known so a reader can find the surrounding events.
    raw_run = os.environ.get("PEGASUS_RUN")
    run_id = int(raw_run) if raw_run and raw_run.isdigit() else None
    try:
        run = store.get_run(run_id) if run_id is not None else None
    except NotFound:
        run = None

    if run is not None and run.task_id == task.id:
        # `RunRecorder.decision` writes the `decision` row itself as well as the
        # event, so inserting here too stored every in-run decision twice.
        RunRecorder(store, run.id).decision(statement, why, rejected or [])
    else:
        # No run, or a run belonging to some other task: the recorder would file
        # the row under the run's task, so the named task gets a direct row.
        store.conn.execute(
            """INSERT INTO decision (task_id, run_id, statement, rationale, created_at)
               VALUES (?, ?, ?, ?, datetime('now'))""",
            (task.id, None, statement, why),
        )
        store.conn.commit()

    console.print(f"[green]recorded[/green] {task.ref}: {statement}")
    if why:
        console.print(f"  [dim]{why}[/dim]")
    console.print(
        "  [dim]becomes project memory when this task completes and its checks pass[/dim]"
    )
    store.close()


@task_app.command("events")
def task_events(
    ref: Annotated[str, typer.Argument(help="Task ref.")],
    attempt: Annotated[int | None, typer.Option("--attempt", help="Which run. Defaults to the latest.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n")] = 50,
    project: ProjectOpt = None,
) -> None:
    """Show a run's event log - the record a checkpoint is folded from."""
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    runs = store.list_runs(task.id)
    if not runs:
        console.print(f"[dim]{task.ref} has no runs yet[/dim]")
        store.close()
        raise typer.Exit()
    run = next((r for r in runs if r.attempt == attempt), None) if attempt else runs[-1]
    if run is None:
        _fail(f"{task.ref} has no attempt {attempt}")

    events = store.list_events(run.id)
    console.print(
        f"[bold]{task.ref}[/bold] run #{run.attempt}  [dim]{run.state.value}"
        f"{' / ' + run.exit_class.value if run.exit_class else ''}[/dim]"
    )
    table = Table("seq", "when", "kind", "detail", box=None, pad_edge=False)
    for event in events[-limit:]:
        table.add_row(str(event.seq), event.ts[11:19], event.kind, _event_detail(event))
    console.print(table)

    summary = read_log(store, run.id)
    console.print(
        f"[dim]{summary.events} events, {len(summary.files_edited)} files edited, "
        f"{len(summary.decisions)} decisions, {len(summary.blockers)} blockers, "
        f"{len(summary.denials)} scope denials[/dim]"
    )
    store.close()


def _event_detail(event) -> str:
    """One line per event, chosen so the log reads as a narrative."""
    p = event.payload
    match event.kind:
        case "FILE_EDITED":
            churn = f" +{p.get('insertions', 0)}/-{p.get('deletions', 0)}"
            return f"{p.get('path', '')}{churn}"
        case "FILE_READ":
            return p.get("path", "")
        case "DECISION":
            rejected = p.get("rejected") or []
            tail = f"  [dim]rejected: {', '.join(rejected)}[/dim]" if rejected else ""
            return f"{p.get('statement', '')}{tail}"
        case "BLOCKER":
            return p.get("description", "")
        case "TEST_RUN":
            mark = "passed" if p.get("passed") else f"failed ({len(p.get('failing', []))})"
            return f"{p.get('command', '')} {mark}"
        case "COMMAND_RUN":
            return f"{p.get('command', '')} -> {p.get('exit_code')}"
        case "COMMIT":
            return f"{p.get('sha', '')[:12]} {p.get('subject', '')}"
        case "TOKEN_USAGE":
            return f"+{p.get('input_tokens', 0)} in / +{p.get('output_tokens', 0)} out"
        case "SCOPE_DENIED":
            return f"{p.get('path', '')}  [dim]{p.get('reason', '')}[/dim]"
        case "BUDGET_WARNING" | "BUDGET_EXCEEDED":
            return f"{p.get('cap')}: {p.get('used')} of {p.get('limit')}"
        case "RUN_ENDED":
            return str(p.get("exit_class", ""))
        case "RESULT":
            cut = " (truncated)" if p.get("truncated") else ""
            return f"final answer, {p.get('chars', 0):,} chars{cut}"
        case _:
            return ", ".join(f"{k}={v}" for k, v in p.items() if v is not None)[:80]


@budget_app.command("show")
def budget_show(
    ref: Annotated[str, typer.Argument(help="Task ref.")],
    project: ProjectOpt = None,
) -> None:
    """Show a task's effective budget and what its runs have spent."""
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    effective = resolve_budget(store, task)
    console.print(f"[bold]{task.ref}[/bold]  {task.title}")
    console.print(f"  wall clock : {effective.max_wall_seconds or 'unlimited'}s")
    console.print(f"  tokens     : {effective.max_tokens or 'unlimited'}")
    console.print(f"  cost       : {effective.max_cost or 'unlimited'}")
    console.print(f"  attempts   : {task.attempt_count} of {task.max_retries} retries")

    runs = store.list_runs(task.id)
    if runs:
        table = Table("run", "state", "exit", "tokens", "cost", box=None, pad_edge=False)
        for r in runs:
            table.add_row(
                f"#{r.attempt}",
                r.state.value,
                r.exit_class.value if r.exit_class else "-",
                str(r.total_tokens),
                f"{r.cost:.4f}",
            )
        console.print(table)
    exhausted = retries_exhausted(store, task)
    if not exhausted.ok:
        console.print(f"  [red]{exhausted.reason}[/red]")
    store.close()


@budget_app.command("reset")
def budget_reset(
    by: Annotated[str, typer.Option("--by", help="Who is clearing it.")] = "",
    project: ProjectOpt = None,
) -> None:
    """Clear the global breaker so scheduling can start again.

    The breaker halts everything after N consecutive failures, and the streak only
    clears when a run succeeds - which a halted project can never do. That made a
    tripped breaker permanent, and the only workaround was raising the threshold,
    which switches the safety limit off instead of acknowledging it.

    This is the acknowledgement: an explicit, dated operator action. Nothing is
    deleted and no run is relabelled - the failures stay in the history, and the
    next failure starts a new streak that can trip the breaker again.
    """
    store = _store()
    proj = _resolve_project(store, project)
    state = budget_mod.status(store, proj.id)
    if not state["scheduling_halted"]:
        console.print(
            f"scheduling is not halted [dim]({state['consecutive_failures']} "
            f"of {state['threshold']} consecutive failures)[/dim]"
        )
        store.close()
        return
    cleared = budget_mod.reset_breaker(store, proj.id, by=by)
    console.print(
        f"[green]breaker cleared[/green] for {proj.name} "
        f"[dim]({cleared} consecutive failure(s) no longer counted)[/dim]"
    )
    console.print("  [dim]the failed runs are kept; only the streak restarts[/dim]")
    console.print(f"  [dim]next: pegasus run <ref> --agent <name>[/dim]")
    store.close()


@budget_app.command("status")
def budget_status(project: ProjectOpt = None) -> None:
    """Provider capacity and the global circuit breaker.

    Answers 'why has nothing started?' - the two usual causes are an exhausted
    provider account and a tripped consecutive-failure breaker.
    """
    store = _store()
    proj = _resolve_project(store, project)
    report = budget_status_report(store, proj.id)

    if report["scheduling_halted"]:
        console.print(f"[red]scheduling halted[/red] - {report['halt_reason']}")
    else:
        console.print(
            f"[green]scheduling live[/green]  [dim]{report['consecutive_failures']} "
            f"consecutive failures, threshold {report['threshold']}[/dim]"
        )

    if not report["providers"]:
        console.print("[dim]no providers registered[/dim]")
        store.close()
        raise typer.Exit()

    table = Table("provider", "concurrent", "tokens today", "cost today", "state", box=None, pad_edge=False)
    for p in report["providers"]:
        table.add_row(
            p["name"],
            str(p["max_concurrent"]),
            f"{p['tokens_today']:,}" + (f" / {p['daily_token_budget']:,}" if p["daily_token_budget"] else ""),
            f"{p['cost_today']:.4f}" + (f" / {p['daily_cost_budget']}" if p["daily_cost_budget"] else ""),
            "[red]exhausted[/red]" if p["exhausted"] else "ok",
        )
    console.print(table)
    store.close()


# ---------------------------------------------------------------------------
# scope - enforcement at the tool boundary
# ---------------------------------------------------------------------------


@scope_app.command("show")
def scope_show(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-001.")],
    project: ProjectOpt = None,
) -> None:
    """Show a task's declared file scope."""
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    entries = store.list_scope(task.id)
    console.print(f"[bold]{task.ref}[/bold]  {task.title}")
    if not entries:
        console.print(
            "  [yellow]no scope declared[/yellow] - every write will be denied, because an "
            "unscoped task is not implicitly allowed to edit the whole repository"
        )
        store.close()
        raise typer.Exit()
    table = Table("mode", "glob", "status", box=None, pad_edge=False)
    for entry in entries:
        table.add_row(
            entry.mode.value.lower(),
            entry.path_glob,
            "predicted" if entry.predicted else "observed",
        )
    console.print(table)
    if not store.get_setting("strict_reads", False):
        console.print("  [dim]reads are unrestricted (set strict_reads to change)[/dim]")

    # Shown next to the globs because it is part of the same boundary: the rules
    # above say which paths, and this says how much of a shell command's
    # behaviour those rules actually reach.
    policy = str(store.get_setting("shell_policy", ShellPolicy.GUARDED.value))
    note = {
        ShellPolicy.OFF.value: "shell commands are not checked at all",
        ShellPolicy.GUARDED.value: (
            "shell writes it can see are checked; an unbounded program's own "
            "writes are not (docs/BASH-SCOPE.md)"
        ),
        ShellPolicy.STRICT.value: "any command whose writes cannot be bounded is refused",
    }.get(policy, "unrecognized; falling back to guarded")
    console.print(f"  [dim]shell policy: {policy} - {note}[/dim]")
    store.close()


@scope_app.command("check")
def scope_check(
    ref: Annotated[str, typer.Argument(help="Task ref.")],
    path: Annotated[str, typer.Argument(help="Path to test, relative to the repo.")],
    read: Annotated[bool, typer.Option("--read", help="Test a read instead of a write.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Ask what the tool boundary would answer. Records nothing."""
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    enforcer = ScopeEnforcer.for_task(store, task)
    intent = Intent.READ if read else Intent.WRITE
    decision = enforcer.check(path, intent)

    if decision.allowed:
        console.print(f"[green]allow[/green] {decision.path}  [dim]{decision.reason}[/dim]")
        store.close()
        raise typer.Exit()

    console.print(f"[red]deny[/red] {decision.path}  [dim]{decision.reason}[/dim]")
    for owner in attribute(store, proj.id, decision.path, exclude_task_id=task.id):
        console.print(
            f"  [yellow]owned by {owner.task_ref}[/yellow] ({owner.task_title}) "
            f"via {owner.matched}"
        )
    store.close()
    raise typer.Exit(1)


@scope_app.command("denials")
def scope_denials(
    ref: Annotated[str | None, typer.Argument(help="Limit to one task.")] = None,
    project: ProjectOpt = None,
) -> None:
    """Report denied tool calls.

    This is the decomposition signal: a task repeatedly reaching for another's
    files means the work was split along the wrong line.
    """
    store = _store()
    proj = _resolve_project(store, project)
    task_id = None
    if ref:
        try:
            task_id = store.get_task(proj.id, ref).id
        except NotFound as exc:
            _fail(str(exc))

    denials = store.scope_denials(proj.id, task_id)
    if not denials:
        console.print("[dim]no denied tool calls[/dim]")
        store.close()
        raise typer.Exit()

    table = Table("task", "intent", "path", "reason", "when", box=None, pad_edge=False)
    for d in denials:
        table.add_row(d.task_ref, d.intent.lower(), d.path, d.reason, d.ts[:19])
    console.print(table)

    # Repeated denials against one owner are what should prompt a re-split.
    counts: dict[tuple[str, str], int] = {}
    for d in denials:
        if not names_a_path(d.path, d.command):
            continue
        for owner in attribute(store, proj.id, d.path, exclude_task_id=d.task_id):
            counts[(d.task_ref, owner.task_ref)] = counts.get((d.task_ref, owner.task_ref), 0) + 1
    if counts:
        console.print("\n[bold]decomposition signal[/bold]")
        for (offender, owner), count in sorted(counts.items(), key=lambda kv: -kv[1]):
            console.print(
                f"  {offender} reached into {owner}'s scope {count}x "
                f"[dim]- the split is probably wrong[/dim]"
            )
    store.close()


def _hook_for_thread(
    speaks: Any,
    project: str | None,
    thread_ref: str,
    parsed: Any,
    paths: list[str],
    intent: Any,
) -> None:
    """Answer a hook call made on behalf of a conversation.

    The chat counterpart of the task path below, and the reason scope survives a
    runtime that executes its own tools. Claude Code's Edit and Bash never reach
    `ToolGateway`; they reach *this*, which asks the same `ScopePolicy` the
    gateway would have asked.

    Always exits, so the caller does not fall through into the task path.

    The chat's permission mode decides how (pegasus/permissions.py): `auto` is
    the scope decision alone, `plan` refuses changes, and `ask` holds a call
    the grants do not cover until the person answers - which is why this
    process may wait, for up to `permissions.ASK_TIMEOUT_SECONDS`.
    """
    from . import permissions

    store = _store()
    try:
        proj = store.get_project(project)
        thread = store.thread_by_ref(proj.id, thread_ref)
    except (NotFound, StoreError) as exc:
        # Names the database it looked in. A hook that cannot find its project is
        # almost always pointed at the wrong home by a runtime that rewrote its
        # arguments, and "no such project" without saying *where* sent one
        # debugging session chasing scope rules that were never consulted.
        payload, code = speaks.render(
            False, f"{exc} (database: {config.db_path()})", [], []
        )
        print(json.dumps(payload))
        store.close()
        raise typer.Exit(code)

    try:
        decision = permissions.judge(
            store,
            proj,
            thread,
            paths=paths,
            command=parsed.command,
            intent=intent,
            workspace_root=parsed.workspace,
            tool=parsed.tool,
        )
    finally:
        store.close()

    results = [
        {
            "path": decision.path,
            "allowed": decision.allowed,
            "reason": decision.reason,
            "matched": decision.matched,
        }
    ]
    # No owner attribution: `attribute` answers "which *task* owns this path",
    # and a conversation competes with nobody for a file. The reason alone is
    # what a person needs, and inventing an owner would be a claim we cannot make.
    payload, code = speaks.render(decision.allowed, decision.reason, results, [])
    print(json.dumps(payload))
    raise typer.Exit(code)


@scope_app.command("hook")
def scope_hook(
    fmt: Annotated[
        str,
        typer.Option(
            "--format",
            help="Wire format of the calling agent's hook. Adapters pass this.",
        ),
    ] = "pegasus",
    project: ProjectOpt = None,
    thread: Annotated[
        str | None,
        typer.Option(
            "--thread",
            help="Decide against this conversation's scope rather than a task's.",
        ),
    ] = None,
    home: Annotated[
        str | None,
        typer.Option(
            "--home",
            help="PEGASUS_HOME to read. Passed explicitly by callers whose runtime "
            "does not reliably forward the environment to a hook subprocess.",
        ),
    ] = None,
) -> None:
    """The tool boundary itself: decide one pending tool call, reading JSON on stdin.

    An agent's permission hook calls this before an edit lands. The protocol is
    deliberately agent-neutral - flags and hook names differ per agent and per
    version, so each adapter translates its vendor's format into this one rather
    than this command growing vendor branches.

        in : {"task": "T-001", "intent": "write", "paths": ["src/a.py"], "run": 12}
        out: {"decision": "allow"|"deny", "reason": "...", "results": [...]}

    Exit code is 0 to allow and 1 to deny, for hooks that read the status rather
    than the body. One denied path denies the whole call.
    """
    try:
        speaks = scope_mod.dialect(fmt)
    except ScopeError as exc:
        print(json.dumps({"decision": "deny", "reason": str(exc)}))
        raise typer.Exit(1)

    raw = sys.stdin.read()
    try:
        request = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        payload, code = speaks.render(False, f"invalid JSON: {exc}", [], [])
        print(json.dumps(payload))
        raise typer.Exit(code)

    # The vendor's format carries the paths; the orchestrator's own context - which
    # task, which run, which project - comes from the environment the runner
    # exported, because no vendor hook format has a place to put it.
    parsed = speaks.parse(request)
    ref = parsed.ref or os.environ.get("PEGASUS_TASK")
    paths = parsed.paths
    intent = parsed.intent
    run_id = parsed.run_id or os.environ.get("PEGASUS_RUN")
    run_id = int(run_id) if run_id else None
    project = project or os.environ.get("PEGASUS_PROJECT")
    #: Set instead of PEGASUS_TASK when the caller is a *conversation* rather than
    #: an autonomous run - a runtime provider like Claude Code executing its own
    #: tools inside a chat turn. The two are mutually exclusive and a thread wins,
    #: because only one of them can have exported it.
    thread_ref = thread or os.environ.get("PEGASUS_THREAD")
    # An explicit --home wins over the environment, because a runtime that spawns
    # the hook itself does not reliably forward ours. Claude Code was observed
    # passing PEGASUS_PROJECT through and dropping PEGASUS_HOME, which pointed the
    # hook at the default database and made every decision "no such project" -
    # a refusal, but for the wrong reason and against the wrong scope.
    if home:
        os.environ[config.ENV_HOME] = home

    # A shell tool carries a command and no path, so "no paths" is a legitimate
    # request rather than a malformed one. Deciding it needs a different question
    # (`check_command`), which is why the two are told apart here rather than in
    # the enforcer.
    if not (paths or parsed.command):
        payload, code = speaks.render(
            False, "request needs at least one path or command", [], []
        )
        print(json.dumps(payload))
        raise typer.Exit(code)
    if not ref and not thread_ref:
        payload, code = speaks.render(
            False, "request needs a task or a thread", [], []
        )
        print(json.dumps(payload))
        raise typer.Exit(code)

    if thread_ref:
        _hook_for_thread(speaks, project, thread_ref, parsed, paths, intent)
        return  # unreachable; _hook_for_thread always exits

    store = _store()
    try:
        proj = store.get_project(project)
        task = store.get_task(proj.id, ref)
    except (NotFound, StoreError) as exc:
        payload, code = speaks.render(False, str(exc), [], [])
        print(json.dumps(payload))
        store.close()
        raise typer.Exit(code)

    # The task's own recorded worktree is authoritative; a vendor-reported cwd is
    # only a fallback for the case where the task has no workspace row yet. Letting
    # the agent's own idea of its directory override ours would let a
    # misconfigured launch relocate the scope boundary.
    recorded = store.workspace_for_task(task.id)
    enforcer = ScopeEnforcer.for_task(
        store,
        task,
        run_id=run_id,
        workspace_root=None if recorded else parsed.workspace,
    )
    # A command and a path are two different questions, and a tool call is one or
    # the other. Both end at the same recorder, so a shell denial reaches the
    # checkpoint and the decomposition report exactly as an edit denial does.
    if parsed.command:
        decisions = [enforcer.enforce_command(parsed.command)]
    else:
        decisions = enforcer.enforce_all(paths, intent)
    denied = [d for d in decisions if not d.allowed]

    results = [
        {"path": d.path, "allowed": d.allowed, "reason": d.reason, "matched": d.matched}
        for d in decisions
    ]
    owners = (
        [
            {"task": o.task_ref, "title": o.task_title, "matched": o.matched}
            for d in denied
            if names_a_path(d.path, parsed.command)
            for o in attribute(store, proj.id, d.path, exclude_task_id=task.id)
        ]
        if denied
        else []
    )
    payload, code = speaks.render(
        not denied,
        denied[0].reason if denied else "in scope",
        results,
        owners,
    )
    print(json.dumps(payload))
    store.close()
    raise typer.Exit(code)


# ---------------------------------------------------------------------------
# agent
# ---------------------------------------------------------------------------


@agent_app.command("register")
def agent_register(
    name: Annotated[str, typer.Argument(help="Agent name, e.g. claude.")],
    adapter: Annotated[str, typer.Option("--adapter", help="Adapter key driving this agent's CLI.")],
    provider: Annotated[str, typer.Option("--provider", help="Provider account backing it.")],
    account: Annotated[str, typer.Option("--account", help="Label when one provider has several accounts.")] = "default",
    max_concurrent: Annotated[int, typer.Option("--max-concurrent", help="Concurrency cap for this provider account.")] = 1,
    daily_tokens: Annotated[int | None, typer.Option("--daily-tokens")] = None,
    config_dir: Annotated[str | None, typer.Option("--config-dir", help="Isolated CLI configuration directory, so this agent uses its own account.")] = None,
) -> None:
    """Register an agent against a provider account.

    Concurrency is capped per provider account, not globally: parallel agents on one
    account reach its limit that many times faster.

    `--config-dir` is what makes two agents two *identities* rather than two names
    for one. Without it an agent inherits whichever account the orchestrator's own
    environment is signed in to, so registering a second one changes nothing about
    which quota gets spent.
    """
    store = _store()
    try:
        adapter_class = get_adapter_class(adapter)
    except AdapterError as exc:
        _fail(str(exc))

    prov = store.upsert_provider(
        provider, account, max_concurrent=max_concurrent, daily_token_budget=daily_tokens
    )
    caps = adapter_class.discover(config_dir=config_dir)
    agent = store.register_agent(
        name, adapter, prov.id, version=caps.version, capabilities=caps.as_dict()
    )
    console.print(
        f"[green]registered[/green] agent {agent.name} "
        f"[dim]adapter={agent.adapter} provider={prov.name}/{prov.account_label} "
        f"max_concurrent={prov.max_concurrent}[/dim]"
    )
    _print_capabilities(caps)
    store.close()


def _print_capabilities(caps: Capabilities) -> None:
    if not caps.version and "not found" in " ".join(caps.notes):
        console.print(
            f"  [yellow]{caps.executable} not found on PATH[/yellow]; "
            "register it anyway, but runs will fail until it is installed"
        )
        return
    console.print(f"  version    : {caps.version or 'unknown'}  [dim]{caps.executable}[/dim]")
    supported = [
        name
        for name, on in (
            ("non-interactive", caps.non_interactive),
            ("stream-json", caps.stream_json),
            ("scope enforcement", caps.permission_hook),
            ("resume", caps.resume),
            ("usage reporting", caps.reports_usage),
        )
        if on
    ]
    missing = [
        name
        for name, on in (
            ("non-interactive", caps.non_interactive),
            ("stream-json", caps.stream_json),
            ("scope enforcement", caps.permission_hook),
        )
        if not on
    ]
    console.print(f"  supports   : {', '.join(supported) or 'nothing usable'}")
    if missing:
        console.print(f"  [yellow]missing    : {', '.join(missing)}[/yellow]")
    for note in caps.notes:
        console.print(f"  [dim]{note}[/dim]")


@agent_app.command("discover")
def agent_discover(
    name: Annotated[str, typer.Argument(help="Registered agent name.")],
    config_dir: Annotated[str | None, typer.Option("--config-dir", help="Change this agent's isolated configuration directory while re-probing.")] = None,
) -> None:
    """Re-probe an agent's CLI and store what this version can do.

    Flags and hook names change between versions, so capabilities are discovered
    rather than assumed - run this after upgrading an agent.

    The agent's configured account directory is *kept* unless `--config-dir`
    replaces it: re-probing asks what the binary can do, and must not quietly
    move the agent onto a different account while answering.
    """
    store = _store()
    try:
        agent_row = store.get_agent(name)
        adapter_class = get_adapter_class(agent_row.adapter)
    except (NotFound, AdapterError) as exc:
        _fail(str(exc))

    caps = adapter_class.discover(
        config_dir=config_dir or agent_row.capabilities.get("config_dir")
    )
    store.register_agent(
        agent_row.name,
        agent_row.adapter,
        agent_row.provider_id,
        version=caps.version,
        capabilities=caps.as_dict(),
    )
    console.print(f"[green]discovered[/green] {agent_row.name}")
    _print_capabilities(caps)
    store.close()


@agent_app.command("adapters")
def agent_adapters() -> None:
    """List adapter keys that can back an agent."""
    for key in available_adapters():
        adapter_class = get_adapter_class(key)
        console.print(f"  {key}  [dim]{adapter_class.display_name}[/dim]")


@agent_app.command("list")
def agent_list() -> None:
    """List registered agents and their provider capacity."""
    store = _store()
    providers = {p.id: p for p in store.list_providers()}
    agents = store.list_agents()
    if not agents:
        console.print("[dim]no agents registered[/dim]")
        store.close()
        raise typer.Exit()
    table = Table("agent", "adapter", "provider", "max concurrent", box=None, pad_edge=False)
    for a in agents:
        p = providers.get(a.provider_id)
        table.add_row(
            a.name,
            a.adapter,
            f"{p.name}/{p.account_label}" if p else "?",
            str(p.max_concurrent) if p else "?",
        )
    console.print(table)
    store.close()


# ---------------------------------------------------------------------------
# Commands whose subsystems are later build steps
# ---------------------------------------------------------------------------


@app.command()
def run(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-001.")],
    agent: Annotated[str, typer.Option("--agent", help="Registered agent name.")] = "claude",
    timeout: Annotated[int | None, typer.Option("--timeout", help="Hard stop in seconds, on top of the task budget.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show the command and prompt without launching.")] = False,
    unsafe_no_scope: Annotated[bool, typer.Option("--unsafe-no-scope", help="Launch even if the agent cannot enforce file scope.")] = False,
    no_verify: Annotated[bool, typer.Option("--no-verify", help="Stop after the run and its checkpoint; do not verify or review.")] = False,
    no_provision: Annotated[bool, typer.Option("--no-provision", help="Refuse rather than create a worktree for a task that has none.")] = False,
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip the project's install commands when provisioning.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Run a task through its lifecycle: agent, capture, verify, review.

    The agent finishing is not the task finishing. A run that exits cleanly is
    followed by committing its work, running the project's own checks against the
    captured baseline, and a risk-tiered review gate - and only then does the task
    become COMPLETED. A run that stops for any other reason is checkpointed and
    left resumable, in the state that says why it stopped.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
        agent_row = store.get_agent(agent)
    except NotFound as exc:
        _fail(str(exc))

    pipeline = TaskPipeline(store, proj, require_scope_enforcement=not unsafe_no_scope)
    had_workspace = store.workspace_for_task(task.id) is not None
    try:
        # Prepared first, because a task cannot be run from a state it never
        # reached and an agent cannot run without a worktree. `--no-provision`
        # keeps the old behaviour of refusing rather than creating one.
        task = pipeline.prepare(
            task, install=not no_install, provision=not no_provision
        )
    except (PipelineError, WorktreeError) as exc:
        _fail(str(exc))

    if not had_workspace and store.workspace_for_task(task.id) is not None:
        console.print(f"provisioned a worktree for {task.ref}")

    try:
        adapter = _adapter_for(store, agent_row)
        runner = AgentRunner(
            store,
            proj,
            adapter,
            agent_row,
            require_scope_enforcement=not unsafe_no_scope,
        )
        workspace = runner.preflight(task)
    except AdapterError as exc:
        _fail(str(exc))

    checkpoint = store.latest_checkpoint(task.id)
    prompt = build_task_prompt(store, task, workspace, checkpoint)

    if dry_run:
        from .adapters import LaunchContext

        ctx = LaunchContext(
            task=task,
            workspace=workspace,
            prompt=prompt,
            capabilities=adapter.capabilities,
            scope_hook=runner.scope_hook_command(),
        )
        console.print("[bold]command[/bold]")
        console.print("  " + " ".join(adapter.build_command(ctx)[:-1]) + " <prompt>")
        console.print()
        console.print("[bold]prompt[/bold]")
        console.print(prompt)
        store.close()
        raise typer.Exit()

    console.print(
        f"running {task.ref} with [bold]{agent_row.name}[/bold] "
        f"[dim]{adapter.display_name} {adapter.capabilities.version or '?'}[/dim]"
    )
    console.print(f"  workspace: {workspace.path}")
    if checkpoint is not None:
        console.print(f"  resuming from checkpoint {checkpoint.id} [dim]{checkpoint.phase or ''}[/dim]")

    outcome = pipeline.execute(task, adapter, agent_row, prompt=prompt, timeout=timeout)
    task = store.get_task_by_id(task.id)

    colour = "green" if outcome.ok else "yellow"
    console.print(
        f"[{colour}]{outcome.exit_class.value}[/{colour}] "
        f"[dim]{outcome.detail}[/dim]"
    )
    console.print(
        f"  run #{outcome.run.attempt}: {outcome.events} events, "
        f"{outcome.run.total_tokens} tokens, {outcome.run.cost:.4f} cost"
    )

    capture = pipeline.capture_changes(task, outcome.run, agent_row)
    _print_capture(capture)

    verification = None
    if outcome.ok and not no_verify:
        verification = pipeline.verify(task, outcome.run)
        _print_verification(verification)
        task = store.get_task_by_id(task.id)

    written = checkpoint_mod.fold(store, task, outcome.run, phase=task.state.value)
    console.print(f"  checkpoint {written.id}: [dim]{written.summary}[/dim]")

    if verification is not None and verification.passed:
        review = pipeline.review(task, verification, capture, outcome.run)
        task = store.get_task_by_id(task.id)
        if review.approved:
            console.print(f"  review: [green]approved[/green] by {review.approved_by}")
            integration = pipeline.integrate(task, outcome.run, install=not no_install)
            task = store.get_task_by_id(task.id)
            if integration is not None and not integration.passed:
                console.print(f"  integration: [red]failed[/red] [dim]{integration.reason}[/dim]")
                if integration.rolled_back:
                    console.print("    [dim]merge rolled back; the task branch is untouched[/dim]")
            elif integration is not None:
                console.print(
                    f"  integration: [green]merged[/green] "
                    f"[dim]{integration.commit[:12] if integration.commit else ''}[/dim]"
                )
        else:
            console.print(
                f"  review: [yellow]awaiting a human[/yellow] "
                f"[dim]{review.notes or review.risk_tier.value + ' risk'}[/dim]"
            )
            console.print(f"  [dim]pegasus task approve {task.ref} --by <name>[/dim]")

    console.print(f"  task is now [bold]{task.state.value}[/bold]")
    console.print(f"  [dim]pegasus task events {task.ref}[/dim]")
    completed = task.state is TaskState.COMPLETED
    store.close()
    raise typer.Exit(0 if (completed or (outcome.ok and no_verify)) else 1)


def _print_capture(capture) -> None:
    """Report what became a commit, and what deliberately did not."""
    if capture.commit:
        console.print(
            f"  committed {capture.commit[:12]} [dim]{len(capture.committed)} file(s)[/dim]"
        )
    elif capture.dirty and not capture.out_of_scope:
        console.print("  [dim]nothing in scope to commit[/dim]")
    for path in capture.out_of_scope:
        console.print(f"  [yellow]left uncommitted, out of scope:[/yellow] {path}")


def _print_verification(outcome) -> None:
    colour = "green" if outcome.passed else "red"
    console.print(
        f"  verification: [{colour}]{'passed' if outcome.passed else 'failed'}[/{colour}] "
        f"[dim]{len(outcome.run.checks)} check(s) in {outcome.run.seconds:.1f}s[/dim]"
    )
    if outcome.reason:
        console.print(f"    [yellow]{outcome.reason}[/yellow]")
    for name in outcome.newly_failing:
        console.print(f"    [red]newly failing[/red] {name}")
    for name in outcome.still_failing:
        console.print(f"    [dim]still failing (not this task): {name}[/dim]")
    for name in outcome.newly_passing:
        console.print(f"    [green]newly passing[/green] {name}")
    for name in outcome.flaky:
        console.print(f"    [yellow]flaky[/yellow] {name} [dim]failed, then passed unchanged[/dim]")


def _adapter_for(store: Store, agent_row):
    """Build an adapter, preferring capabilities discovered at registration.

    Re-probing on every run would add a subprocess to each launch; a stored blob
    that has gone stale is fixed with `pegasus agent discover`.
    """
    adapter_class = get_adapter_class(agent_row.adapter)
    stored = agent_row.capabilities or {}
    caps = Capabilities.from_dict(stored) if stored.get("executable") else None
    return adapter_class(caps)


@app.command()
def checkpoint(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-001.")],
    project: ProjectOpt = None,
) -> None:
    """Fold a run's event log and its Git state into a checkpoint.

    Computed from what is already durable, so it works on a task whose agent died
    without warning - which is the case it exists for.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    try:
        result = checkpoint_mod.capture(store, task)
    except checkpoint_mod.CheckpointError as exc:
        _fail(str(exc))

    written, run = result.checkpoint, result.run
    if result.closed_abandoned_run:
        # Said out loud: the database believed a run was live and it was not, and
        # this command is what noticed.
        console.print(
            f"[yellow]run #{run.attempt} had no live agent behind it[/yellow] "
            f"[dim]closed as {run.exit_class}; the task is resumable[/dim]"
        )

    console.print(f"checkpoint {written.id} [dim]for run #{run.attempt}[/dim]")
    console.print(f"  {written.summary}")
    for item in written.done[:10]:
        console.print(f"  [green]done[/green]  {item}")
    for item in written.undone[:10]:
        console.print(f"  [yellow]open[/yellow]  {item}")
    if written.files_changed:
        console.print(f"  files: {', '.join(written.files_changed[:10])}")
    console.print(f"  task is now [bold]{store.get_task_by_id(task.id).state.value}[/bold]")
    store.close()


@app.command()
def handoff(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-001.")],
    project: ProjectOpt = None,
) -> None:
    """Render a compact human handoff package from the latest checkpoint."""
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
        package = handoff_mod.build(store, task)
    except (NotFound, handoff_mod.HandoffError) as exc:
        _fail(str(exc))
    console.print(handoff_mod.render(package), markup=False)
    store.close()


@app.command("continue")
def continue_(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-001.")],
    agent: Annotated[str, typer.Option("--agent", help="Registered agent taking over.")] = "claude",
    unsafe_no_scope: Annotated[bool, typer.Option("--unsafe-no-scope", help="Launch even if the agent cannot enforce file scope.")] = False,
    no_install: Annotated[bool, typer.Option("--no-install", help="Skip install commands if a workspace must be repaired.")] = False,
    project: ProjectOpt = None,
) -> None:
    """Resume from a checkpoint with run N+1, after mechanically checking state."""
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
        # Refuse a continuation that has no durable state before looking up an
        # agent; a missing agent must not mask the more fundamental problem.
        handoff_mod.build(store, task)
        agent_row = store.get_agent(agent)
    except (NotFound, handoff_mod.HandoffError) as exc:
        _fail(str(exc))

    if task.state not in RESUMABLE_TASK_STATES:
        _fail(f"{task.ref} is {task.state.value}, not in a resumable state")

    pipeline = TaskPipeline(store, proj, require_scope_enforcement=not unsafe_no_scope)
    try:
        # Preparing restores READY through legal lifecycle transitions and refuses
        # a missing scope/dependency before an agent can touch the branch.
        task = pipeline.prepare(task, install=not no_install, provision=False)
        adapter = _adapter_for(store, agent_row)
        workspace = AgentRunner(
            store, proj, adapter, agent_row, require_scope_enforcement=not unsafe_no_scope
        ).preflight(task)
    except (PipelineError, WorktreeError, AdapterError) as exc:
        _fail(str(exc))

    # Section 19.2 is mechanical rather than a request for the next agent to be
    # diligent: the control plane reads Git and executes its allowlisted checks
    # before it starts run N+1.  This observation does not route the task; a
    # partially completed task may need the next agent precisely because it fails.
    try:
        state = gitutil.capture_state(workspace.path, task.base_commit)
    except gitutil.GitError as exc:
        _fail(f"cannot inspect {task.ref}'s worktree: {exc}")
    before = pipeline.verifier.verify_task(task)
    console.print(
        f"inspected {task.ref}: {len((state.get('diff') or {}).get('files') or [])} changed file(s); "
        f"pre-run verification {'passed' if before.passed else 'did not pass'}"
    )

    # `advance` is deliberately the same lifecycle used by `run`: handoff is
    # only a new attempt on the same task, not a parallel subsystem.
    result = pipeline.advance(
        task, adapter, agent_row, install=not no_install, provision=False
    )
    console.print(
        f"run #{result.outcome.run.attempt if result.outcome else '?'} ended at "
        f"[bold]{result.task.state.value}[/bold]"
    )
    if result.checkpoint is not None:
        console.print(f"  checkpoint {result.checkpoint.id}: [dim]{result.checkpoint.summary}[/dim]")
    if result.reason:
        console.print(f"  [dim]{result.reason}[/dim]")
    completed = result.completed
    store.close()
    raise typer.Exit(0 if completed else 1)


@app.command()
def verify(
    ref: Annotated[str, typer.Argument(help="Task ref, e.g. T-001.")],
    project: ProjectOpt = None,
) -> None:
    """Run the project's checks on a task and judge them against its baseline.

    Newly failing is the only set that blames the task: a repository that was
    already red stays red without it being this task's fault.
    """
    store = _store()
    proj = _resolve_project(store, project)
    try:
        task = store.get_task(proj.id, ref)
    except NotFound as exc:
        _fail(str(exc))

    pipeline = TaskPipeline(store, proj)
    outcome = pipeline.verify(task, store.latest_run(task.id))
    task = store.get_task_by_id(task.id)
    _print_verification(outcome)
    console.print(f"  task is now [bold]{task.state.value}[/bold]")
    store.close()
    raise typer.Exit(0 if outcome.passed else 1)


if __name__ == "__main__":
    app()
