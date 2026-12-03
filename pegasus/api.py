"""The dashboard's backend: REST plus a live event stream (README sections 15, 20).

The dashboard exists to answer five questions (section 20), and the endpoints here
are shaped by those questions rather than by the tables underneath:

    what is the project status?      /overview
    what are the agents doing?       /agents
    what is blocking progress?       /blocked
    what changed recently?           /activity
    what needs human input?          /attention

Two rules keep this a view rather than a second control plane:

**No orchestration lives here.** Every read composes objects the store already
returns; the one mutation - approving a task - calls `TaskPipeline.approve`, the
same code path `pegasus task approve` uses. If the dashboard could complete a task
by a different route, "the checks decide completion" would be true of the CLI and
merely aspirational everywhere else.

**Liveness comes from the durable log, not an in-process bus.** The runs a
dashboard is watching happen in *other processes* - `pegasus run` in somebody's
terminal, or several of them - so an in-memory pub/sub would show an empty screen
while four agents worked. The WebSocket therefore tails the `event` table by row
id, which is the same fact any process can see. It costs one indexed query a
second and is correct across processes, restarts, and machines sharing a home.

FastAPI is an optional extra: the CLI is the whole system and this is a view over
it, so `pegasus run` must not require a web framework. `create_app` raises a plain
message if it is missing rather than an ImportError from three frames down.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import weakref
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import apiguard
from . import proc
from . import userfacing
from . import checkpoint as checkpoint_mod, claudeusage, config, detect, execution, geminiusage, gitutil, obslog
from .usagecache import UsageCache
from . import adopt as adopt_mod
from . import attachments as attachments_mod
from . import context as context_mod
from . import files as files_mod
from . import memory as memory_mod
from . import prompt as prompt_mod
from . import registry as registry_mod
from . import settings as settings_mod
from . import handoff as handoff_mod
from . import reconcile as reconcile_mod
from .conversation import ConversationEngine, ConversationError
from .providers import CancelToken, ChunkKind, WriteBoundary
from .runtime import RuntimeManager, RuntimeSettings, thread_key
from . import tiers
from . import modelversions
from . import titles as titles_mod
from . import coach as coach_mod
from .tiers import TierRefused
from .tools import ToolGateway
from .adapters import AdapterError, Capabilities, available as available_adapters, get_adapter_class
from .budget import reset_breaker, status as budget_status
from .db.store import LOG_LEVELS, AgentHasRunHistory, NotFound, Store, StoreError
from .enums import (
    LIVE_TASK_STATES,
    Intent,
    CheckKind,
    CommandSource,
    EventKind,
    MessageRole,
    RESUMABLE_TASK_STATES,
    TERMINAL_TASK_STATES,
    RiskTier,
    ScopeMode,
    StopIntent,
    TaskState,
    VerificationKind,
)
from .graph import GraphError, TaskGraph
from .integrate import IntegrationGate, assess_paths
from .locks import LockBusy
from .models import ContentBlock, Project, Task, Thread
from .verify import DEFAULT_CONFIRM_RETRIES, VerificationRunner
from .pipeline import PipelineError, TaskPipeline
from .scheduler import Scheduler

#: How long an approval waits for another integration to finish before handing
#: the merge to a background process. Long enough to absorb a gate that is just
#: finishing, short enough that a request never hangs on a test suite.
APPROVE_WAIT_SECONDS = 10.0

#: What a turn may ask a reasoning model to spend.
#:
#: Every provider takes these words verbatim - Anthropic as
#: `output_config.effort`, OpenAI as `reasoning_effort`, Claude Code as
#: `--effort` - so the set is theirs, not a label invented here. An unknown
#: value is refused rather than mapped to a default, because a turn that quietly
#: ran at a different level than was asked for is indistinguishable from one
#: that honoured the request.
#:
#: This is the union across providers, and it is deliberately *not* the check
#: that matters. A model declares the levels it accepts in
#: `capabilities.effort_levels`, and the socket checks against that - so asking
#: an Anthropic model for `max`, which only the Claude Code CLI understands, is
#: refused for the right reason rather than passed through to a 400.
TURN_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


# Imported at module scope, not inside `create_app`, because `from __future__
# import annotations` makes every annotation a string that FastAPI resolves
# against *module* globals. A `WebSocket` name visible only inside the factory
# resolves to nothing, and the route quietly degrades into one expecting a query
# parameter called "websocket" - which fails at connect time, not at import.
try:
    from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    HAVE_FASTAPI = True
except ImportError:  # pragma: no cover - exercised by not installing the extra
    HAVE_FASTAPI = False

#: How often the live stream looks for new rows. A second matches the runner's
#: heartbeat, so the dashboard is never more than one beat behind what the
#: orchestrator itself knows.
POLL_SECONDS = 1.0

#: One plan-usage cache per CLI provider, held for the life of the process so a
#: stale answer is served at once while the CLI catches up behind it. Module
#: level rather than per-app: what is being avoided is a subprocess, and it is
#: the same subprocess whichever app instance asks for it.
_USAGE_CACHES: dict[tuple[str, str], UsageCache] = {}
_USAGE_CACHES_LOCK = threading.Lock()


def _usage_cache(provider: str, account_key: str, tier: str) -> UsageCache:
    """One cache per account, stored in its tier's folder. Keyed by provider
    alone it served the Personal account's figures on a Work screen and the
    reverse, and left Work usage in the Personal folder after a wipe."""
    with _USAGE_CACHES_LOCK:
        key = (tier, account_key)
        if key not in _USAGE_CACHES:
            name = provider if (tier, account_key) == ("personal", f"{provider.split('_')[0]}-default") else f"{provider}-{account_key}"
            _USAGE_CACHES[key] = UsageCache(name, tier=tier)
        return _USAGE_CACHES[key]

#: Attention states, in the order a person should work through them. AUTH_ERROR
#: first because nothing else can proceed until credentials are fixed.
ATTENTION_STATES: tuple[TaskState, ...] = (
    TaskState.AUTH_ERROR,
    TaskState.NEEDS_HUMAN,
    TaskState.CONFLICT,
    TaskState.REVIEWING,
    TaskState.INTEGRATION_FAILURE,
    TaskState.TEST_FAILURE,
    TaskState.NO_CHECKS,
    TaskState.BLOCKED,
)

MISSING_FASTAPI = (
    "the dashboard needs FastAPI and uvicorn, which are an optional extra.\n"
    "Install them with:  uv sync --extra ui"
)


class ApiError(Exception):
    pass


def _wire_chunk(chunk: Any) -> dict[str, Any]:
    """One normalized chunk, as the browser receives it.

    The frontend never learns which provider produced a turn, let alone what a
    vendor's raw output looked like: an Anthropic HTTP stream and a Claude Code
    subprocess arrive here as the same seven shapes. That is the whole point of
    normalizing in the provider rather than in the UI.

    `thinking` is only ever sent for a real THINKING_DELTA. Runtime progress is
    `status`, which the UI labels neutrally - calling a spinner "thinking"
    fabricates reasoning nobody can later tell apart from the real thing.
    """
    kind = chunk.kind
    if kind is ChunkKind.TEXT_DELTA:
        return {"type": "text", "text": chunk.text}
    if kind is ChunkKind.THINKING_DELTA:
        return {"type": "thinking", "text": chunk.text}
    if kind is ChunkKind.STATUS:
        # `state` is additive: a runtime lifecycle status (STARTING, READY,
        # RUNNING, IDLE, CRASHED...) names itself; the label is what is shown.
        wire = {"type": "status", "label": chunk.message}
        state = chunk.meta.get("runtime_state") if chunk.meta else None
        if state:
            wire["state"] = state
        return wire
    if kind is ChunkKind.TOOL_START:
        block = chunk.block
        return {
            "type": "tool_start",
            "tool": block.tool_name if block else "",
            "subject": _subject(block),
            "id": block.tool_id if block else "",
        }
    if kind is ChunkKind.TOOL_RESULT:
        block = chunk.block
        return {
            "type": "tool_result",
            "tool": block.tool_name if block else "",
            "id": block.tool_id if block else "",
            "failed": bool(block and block.is_error),
            # A refusal and a failure look the same to a spinner and mean
            # opposite things to a person: one is the boundary working, the
            # other is the work going wrong.
            "denied": bool(block and block.denied),
        }
    if kind is ChunkKind.USAGE:
        # What the turn has spent *so far*. A tool-using turn is several
        # provider rounds and each one reports its own, so this arrives more
        # than once; a single-round turn reports once, just before `turn_end`.
        #
        # It is forwarded because the panel watching a running turn had nothing
        # else to show and was reading the *thread's* stored totals instead -
        # figures that describe the turn before this one, stale but plausible,
        # which is the one kind of wrong number nobody can spot.
        #
        # `cost` is null unless the provider priced its own turn. A runtime that
        # does is believed over the registry, so passing null through rather
        # than computing a rate here keeps that rule in one place.
        return {
            "type": "usage",
            "input_tokens": chunk.input_tokens,
            "output_tokens": chunk.output_tokens,
            "cache_read_tokens": chunk.cache_read_tokens,
            "cost": chunk.cost,
        }
    if kind is ChunkKind.ERROR:
        return {"type": "error", "detail": chunk.message}
    if kind is ChunkKind.FALLBACK:
        # A usage limit, and the turn starting again on the other vendor
        # (pegasus/fallback.py). The page clears the failed attempt's deltas.
        return {"type": "fallback", "note": chunk.message, **(chunk.meta or {})}
    return {"type": "ignored"}


def _subject(block: Any) -> str:
    """The one argument that says what a tool call is acting on.

    Shown instead of the arguments themselves: "Reading src/auth.py" is what a
    person wants, and a JSON blob in a transcript is implementation detail.
    """
    if block is None:
        return ""
    arguments = block.tool_input or {}
    for key in ("file_path", "notebook_path", "path", "command", "pattern", "query", "url"):
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value if len(value) <= 120 else value[:117] + "..."
    return ""


# ---------------------------------------------------------------------------
# Read models
#
# Composed here rather than returned raw, because a dashboard question is rarely
# one table. Each function answers exactly one of section 20's five questions.
# ---------------------------------------------------------------------------


def project_view(project: Project) -> dict[str, Any]:
    """A project as the dashboard shows it, plus whether its folder is still there.

    `folder_exists` is asked of the disk on every read: a folder moved while
    the app was open must read as missing on the next screen, and a project
    whose folder vanished must say so *before* somebody chats in it - the first
    sign of it used to be "[WinError 267] The directory name is invalid".
    """
    return {
        **project.model_dump(),
        "folder_exists": Path(project.repo_path).is_dir(),
        "hidden": project.hidden_at is not None,
    }


def message_view(message: Any, repo_path: str | None = None) -> dict[str, Any]:
    """A stored message, plus a plain-language reading of its error if it has one.

    Computed on read rather than stored: the raw error is the record, and a
    better explanation written next year should apply to last year's failures.
    """
    data = message.model_dump(mode="json")
    if message.error:
        data["error_info"] = userfacing.explain(message.error, message.provider, repo_path)
    return data


def overview(store: Store, project: Project) -> dict[str, Any]:
    """What is the project status?"""
    tasks = store.list_tasks(project.id)
    counts: dict[str, int] = {}
    for task in tasks:
        counts[task.state.value] = counts.get(task.state.value, 0) + 1

    done = sum(1 for t in tasks if t.state is TaskState.COMPLETED)
    active = sum(1 for t in tasks if t.state in LIVE_TASK_STATES)
    gate = IntegrationGate(store, project)
    return {
        "project": project_view(project),
        "tasks": {
            "total": len(tasks),
            "completed": done,
            "active": active,
            "settled": sum(1 for t in tasks if t.state in TERMINAL_TASK_STATES),
            "by_state": counts,
        },
        "budget": budget_status(store, project.id),
        "integration": gate.state(),
        "baseline": (b.model_dump() if (b := store.latest_baseline(project.id)) else None),
    }


def agents(store: Store, project: Project) -> list[dict[str, Any]]:
    """What are the agents doing?

    Registered agents joined to whatever each is holding right now. An agent with
    no live run is reported as idle rather than omitted: "nothing is running" is
    the answer to the question just as much as a list of runs is.

    `run_count` is the *lifetime* total, which `run` cannot stand in for: an
    agent that finished everything it was given is idle and holds nothing, so
    without it a veteran agent and a never-used one are indistinguishable here.
    It is what tells the two apart, and therefore which registration can be
    deleted rather than only disabled.
    """
    live = {run.agent_id: run for run in store.live_runs(project.id)}
    counts = store.run_counts_by_agent()
    out: list[dict[str, Any]] = []
    for agent in store.list_agents():
        run = live.get(agent.id)
        task = store.get_task_by_id(run.task_id) if run else None
        out.append(
            {
                "agent": agent.model_dump(),
                "provider": store.get_provider(agent.provider_id).model_dump(),
                "run": run.model_dump() if run else None,
                "task": task.model_dump() if task else None,
                "busy": run is not None,
                "run_count": counts.get(agent.id, 0),
            }
        )
    return out


def blocked(store: Store, project: Project) -> dict[str, Any]:
    """What is blocking progress?

    Dependencies, conflicts and the global breaker in one answer, because a person
    asking why nothing has started should not have to check three screens.
    """
    graph = TaskGraph(store, project)
    rows: list[dict[str, Any]] = []
    for task in store.list_tasks(project.id):
        if task.state in TERMINAL_TASK_STATES:
            continue
        blockers = graph.blocked_by(task)
        if not blockers:
            continue
        rows.append(
            {
                "task": task.model_dump(),
                "waiting_for": [t.model_dump() for t in store.unmet_dependencies(task.id)],
                "conflicts_with": [t.model_dump() for t in graph.conflicting(task.id)],
            }
        )
    status = budget_status(store, project.id)
    return {
        "tasks": rows,
        "scheduling_halted": status["scheduling_halted"],
        "halt_reason": status["halt_reason"],
        "exhausted_providers": [p["name"] for p in status["providers"] if p["exhausted"]],
    }


def activity(store: Store, project: Project, limit: int = 50) -> dict[str, Any]:
    """What changed recently?

    The event log and Git, side by side. Neither alone is the answer: the log knows
    what was tried and decided, and only the repository knows what actually landed.
    """
    events = [
        {"event": event.model_dump(), "task_ref": ref, "attempt": attempt}
        for event, ref, attempt in store.recent_events(project.id, limit)
    ]
    commits: list[dict[str, Any]] = []
    branch: str | None = None
    try:
        commits = [asdict(c) for c in gitutil.recent_commits(project.repo_path, limit=10)]
        branch = gitutil.current_branch(project.repo_path)
    except gitutil.GitError:
        commits = []
    # Which branch those commits are from. The screen used to print "main branch
    # - clean commit history" as a constant, which is a claim about a repository
    # nothing had asked.
    return {"events": events, "commits": commits, "branch": branch}


def attention(store: Store, project: Project) -> list[dict[str, Any]]:
    """What needs human input?

    Ordered by what stops the most work: credentials before a review queue. A task
    in REVIEWING is only listed when its review is genuinely waiting - an
    auto-approved one passed through the same state.
    """
    out: list[dict[str, Any]] = []
    for state in ATTENTION_STATES:
        for task in store.list_tasks(project.id, [state]):
            review = store.latest_review(task.id)
            if state is TaskState.REVIEWING and (review is None or review.approved):
                continue
            out.append(
                {
                    "task": task.model_dump(),
                    "reason": _attention_reason(store, task, state),
                    "review": review.model_dump() if review else None,
                    "can_approve": state is TaskState.REVIEWING and review is not None,
                }
            )
    return out


def _attention_reason(store: Store, task: Task, state: TaskState) -> str:
    match state:
        case TaskState.AUTH_ERROR:
            return "the agent could not authenticate; no other task on this provider will run either"
        case TaskState.NEEDS_HUMAN:
            review = store.latest_review(task.id)
            return review.notes if review and review.notes else "escalated for a human decision"
        case TaskState.CONFLICT:
            return "git could not produce a merged tree; this needs a rebase, not a re-run"
        case TaskState.REVIEWING:
            review = store.latest_review(task.id)
            return review.notes if review and review.notes else "waiting for approval"
        case TaskState.INTEGRATION_FAILURE:
            return "green on its own, red once merged with the other completed work"
        case TaskState.TEST_FAILURE:
            record = store.latest_verification(task.id, VerificationKind.TASK)
            names = ", ".join(record.newly_failing[:3]) if record else ""
            return f"newly failing: {names}" if names else "the project's checks failed"
        case TaskState.NO_CHECKS:
            return (
                "no verification commands are configured for this project; "
                "add them, then run `pegasus verify` on this task"
            )
        case _:
            return "waiting on unfinished work"


def task_detail(store: Store, project: Project, ref: str) -> dict[str, Any]:
    """Everything about one task, which is the screen a person opens to decide."""
    task = store.get_task(project.id, ref)
    graph = TaskGraph(store, project)
    workspace = store.workspace_for_task(task.id)
    checkpoint = store.latest_checkpoint(task.id)
    latest_run = store.latest_run(task.id)
    latest_run_id = latest_run.id if latest_run else None

    # Which agent ran each attempt. The screen asks "who is executing this?" and
    # a run row carries only `agent_id`; resolving it here rather than in the
    # browser is what lets a *finished* run still name its agent, which is the
    # case a person is usually asking about.
    agent_names: dict[int, str] = {a.id: a.name for a in store.list_agents()}
    runs: list[dict[str, Any]] = []
    for run in store.list_runs(task.id):
        record = run.model_dump()
        record["agent"] = agent_names.get(run.agent_id)
        runs.append(record)

    # The conversation this came out of, by ref: the id means nothing to a
    # person, and the thread may since have been deleted (the column is then NULL).
    origin_thread = None
    if task.origin_thread_id is not None:
        try:
            origin_thread = store.thread(task.origin_thread_id).ref
        except NotFound:
            origin_thread = None

    return {
        "task": task.model_dump(),
        "origin_thread": origin_thread,
        "context": context_mod.describe(store, project, task),
        "scope": [s.model_dump() for s in store.list_scope(task.id)],
        "depends_on": [t.model_dump() for t in graph.dependencies(task.id)],
        "unblocks": [t.model_dump() for t in graph.dependents(task.id)],
        "conflicts_with": [t.model_dump() for t in graph.conflicting(task.id)],
        "runs": runs,
        "workspace": workspace.model_dump() if workspace else None,
        "checkpoint": checkpoint.model_dump() if checkpoint else None,
        # The latest attempt's final answer: for a report task, the deliverable.
        "output": store.latest_output(task.id),
        "decisions": [d.model_dump() for d in store.list_decisions(task.id)],
        "verifications": [v.model_dump() for v in store.list_verifications(task.id)],
        "review": (r.model_dump() if (r := store.latest_review(task.id)) else None),
        # Scoped to the most recent attempt, not the task's whole history: a
        # denial from run N is still in the event log during run N+1 (it's
        # never deleted), so leaving run_id unset here would keep showing
        # "this task wrote outside its scope" on a task whose latest attempt
        # actually failed for a different reason (or passed clean). The state
        # a person is looking at is always about the run that just ended.
        "denials": [
            d.model_dump()
            for d in store.scope_denials(
                project.id, task_id=task.id, run_id=latest_run_id
            )
        ],
    }


def graph_view(store: Store, project: Project) -> dict[str, Any]:
    """Nodes and edges for the one graph. Conflicts and dependencies together,
    because they are one structure (section 9.2) and drawing them apart would
    invite treating them as two."""
    graph = TaskGraph(store, project)
    return {
        "nodes": [
            {
                "ref": task.ref,
                "id": task.id,
                "title": task.title,
                "state": task.state.value,
                "risk": task.risk_tier.value,
            }
            for task in graph.tasks()
        ],
        "edges": [
            {
                "from": store.get_task_by_id(edge.from_task_id).ref,
                "to": store.get_task_by_id(edge.to_task_id).ref,
                "kind": edge.kind.value,
                "reason": edge.reason,
            }
            for edge in graph.edges()
        ],
        "cycle": graph.find_cycle(),
    }


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------


def _optional_int(body: dict[str, Any], key: str, fallback: int | None) -> int | None:
    """A budget field the caller may be clearing, leaving alone, or setting.

    Three cases with three meanings: absent means "unchanged", null or empty
    means "no limit", and a number means that number. Collapsing null into
    absent would make an unlimited budget impossible to ask for through a form
    whose field was just emptied.
    """
    if key not in body:
        return fallback
    value = body[key]
    if value in (None, ""):
        return None
    return int(value)


def _optional_float(body: dict[str, Any], key: str, fallback: float | None) -> float | None:
    if key not in body:
        return fallback
    value = body[key]
    if value in (None, ""):
        return None
    return float(value)


def _in_any_scope(store: Store, project: Project, task: Task, path: str) -> bool:
    """Whether a changed file was inside what the task was allowed to write.

    Asked of the same policy object the enforcer uses, not re-implemented: a diff
    view that disagreed with the boundary would flag files as out of scope that
    the agent was correctly permitted to write, which teaches the reader to
    distrust the flag.
    """
    from .scope import ScopePolicy

    policy = ScopePolicy.from_scope(store.list_scope(task.id))
    return policy.decide(path, Intent.WRITE).allowed


#: Where the built web app is, when it is not beside the package. The desktop
#: installer ships Pegasus inside a standalone Python, where `<package>/../web`
#: is that Python's `Lib` folder; the shell points this at the bundle it shipped.
UI_DIST_ENV = "PEGASUS_UI_DIST"


def _ui_dist() -> Path:
    configured = os.environ.get(UI_DIST_ENV)
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent.parent / "web" / "dist"


def create_app(
    db_path: Path | str | None = None,
    *,
    token: str | None = None,
    host: str = "127.0.0.1",
) -> Any:
    """Build the FastAPI application.

    A store is opened per request rather than shared: SQLite connections belong to
    one thread, and the alternative - a process-wide connection behind a lock -
    would serialize every read behind whatever slow query happened to be running.

    `token` (or `PEGASUS_DASHBOARD_TOKEN`) installs `apiguard.LocalGuard`: every
    request must then prove it holds the token, name a local Host, and - for a
    socket - come from a local Origin. `pegasus dashboard` and the desktop shell
    always pass one. With none, the app is unguarded, which is what in-process
    tests and library callers get; nothing that listens on a port should.
    """
    if not HAVE_FASTAPI:
        raise ApiError(MISSING_FASTAPI)

    path = Path(db_path) if db_path else config.db_path()
    app = FastAPI(title="PEGASUS", version="0.1.0")
    token = token or os.environ.get(apiguard.TOKEN_ENV) or None
    app.state.guarded = token is not None
    #: Set by `serve()` to a callable that asks uvicorn to stop. A test client or
    #: a library caller has no server to stop, so `/api/shutdown` says so.
    app.state.request_shutdown = None

    # The API writes its own diagnostics to the file sink only. A store handler
    # would need a connection held for the life of the process, and connections
    # here are deliberately per-request; the per-request store is passed
    # explicitly where a record needs to reach the table.
    obslog.configure_from_env()
    apilog = obslog.get_logger("api")

    # Every long-lived CLI process a chat starts belongs to this, not to the
    # socket that asked for it: a process outlives a turn, and may outlive the
    # tab. Stopped on shutdown; a dead server's leftovers are stopped at startup.
    runtimes = RuntimeManager(RuntimeSettings.from_env())
    app.state.runtimes = runtimes

    def _startup() -> None:
        """Reconcile before serving, and finish any stop the last process didn't.

        A web process starting is the one moment we know nothing is being
        supervised *by us*, which is when a desync is both most likely and
        cheapest to repair. The watchdog runs in the same pass because "pause ->
        backend died -> restart" must not leave the task RUNNING with a request
        nothing will ever read.
        """
        try:
            runtimes.registry.reap_orphans()
        except Exception as exc:  # orphan cleanup is best effort, never fatal
            apilog.error(
                "RUNTIME_ORPHAN_CLEANUP_FAILED", str(exc), error_type=type(exc).__name__
            )
        store = Store.open(path)
        try:
            store.prune_logs()
            for project in store.list_projects():
                try:
                    escalated = reconcile_mod.watchdog(store, project)
                    report = reconcile_mod.reconcile(store, project)
                except Exception as exc:  # a broken project must not stop the API
                    apilog.error(
                        "STARTUP_RECONCILE_FAILED",
                        f"could not reconcile {project.name}: {exc}",
                        project_id=project.id,
                        error_type=type(exc).__name__,
                    )
                    continue
                if report.repairs or escalated:
                    apilog.info(
                        "STARTUP_RECONCILED",
                        f"{project.name}: {len(report.repairs)} repair(s), "
                        f"{len(escalated)} stop(s) escalated",
                        project_id=project.id,
                        repairs=[str(r) for r in report.repairs][:20],
                        escalated=[e.task_ref for e in escalated],
                    )
        finally:
            store.close()

    # No CORS middleware, deliberately. The dashboard is only ever called from its
    # own origin - the bundle it serves, the desktop window, or the Vite dev server,
    # which *proxies* /api and so is same-origin from the browser's side. The
    # wildcard that used to be here let any web page in the person's browser read
    # every response; see apiguard.py for what replaced it.
    # Personal and Work are two databases (pegasus/tiers.py). Every request is
    # routed to one of them *before* any route runs, from the project it names -
    # never from anything the client claims - so a route cannot forget to pick
    # one, and a stale tab naming a Work project still lands in Work.
    tier_paths = tiers.db_paths(path)
    app.state.tier_paths = tier_paths

    def locate(name: str) -> list[str]:
        """Which tiers hold a project by this name (or folder). Read-only and
        cheap: a database that does not exist yet is not created to be asked."""
        import sqlite3

        found: list[str] = []
        for tier, db in tier_paths.items():
            if not db.exists():
                continue
            try:
                conn = sqlite3.connect(db)
            except sqlite3.Error:
                continue
            try:
                row = conn.execute(
                    "SELECT 1 FROM project WHERE name = ? OR repo_path = ?",
                    (name, str(Path(name).resolve()) if name else ""),
                ).fetchone()
            except sqlite3.Error:
                row = None
            finally:
                conn.close()
            if row:
                found.append(tier)
        return found

    def tier_of_scope(scope: dict[str, Any]) -> str | None:
        """The tier a request is about. None means it names a project that is
        in both tiers - refused, since which one it meant cannot be known."""
        from urllib.parse import parse_qs, unquote

        parts = [unquote(p) for p in scope.get("path", "").split("/") if p]
        name: str | None = None
        if len(parts) >= 3 and parts[0] == "api" and parts[1] == "projects":
            name = parts[2]
        elif len(parts) >= 4 and parts[:3] == ["api", "ws", "threads"]:
            name = parts[3]
        elif len(parts) == 3 and parts[:2] == ["api", "ws"] and parts[2] != "threads":
            name = parts[2]
        if name is not None:
            where = locate(name)
            if len(where) > 1:
                return None
            if where:
                return where[0]
            # Unknown project: Personal, where the route's own lookup 404s.
            return "personal"
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        asked = (query.get("tier") or ["personal"])[0]
        return asked if asked in tiers.TIERS else "personal"

    class TierRouter:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope["type"] not in ("http", "websocket"):
                await self.inner(scope, receive, send)
                return
            tier = tier_of_scope(scope)
            if tier is None:
                if scope["type"] == "http":
                    body = b'{"detail": "Tier seal: this project name is registered in both Personal and Work; run pegasus doctor."}'
                    await send({"type": "http.response.start", "status": 409,
                                "headers": [(b"content-type", b"application/json")]})
                    await send({"type": "http.response.body", "body": body})
                else:
                    await send({"type": "websocket.close", "code": 4409})
                return
            reset = tiers.current.set(tier)
            try:
                await self.inner(scope, receive, send)
            finally:
                tiers.current.reset(reset)

    app.add_middleware(TierRouter)
    # Added after the router so it wraps it: a request proves it holds the
    # token before anything - the router included - opens a database for it.
    if token is not None:
        app.add_middleware(apiguard.LocalGuard, token=token, bound_host=host)

    @app.exception_handler(TierRefused)
    async def _tier_refused(_request: Any, exc: TierRefused) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=403, content={"detail": str(exc)})

    #: Every store this app has open, per tier. Weak, so a closed request's
    #: store drops out on its own. Read only by the wipe: a socket holds its
    #: store for its whole life, and on Windows an open SQLite file cannot be
    #: deleted - found by wiping from a page that had a Work chat open.
    open_stores: dict[str, weakref.WeakSet[Store]] = {t: weakref.WeakSet() for t in tiers.TIERS}

    def opened(tier: str | None = None) -> Store:
        """This request's tier's database (or `tier`'s, when named)."""
        tier = tiers.check(tier or tiers.current.get())
        store = Store.open(tier_paths[tier], tier)
        open_stores[tier].add(store)
        return store

    def close_tier(tier: str) -> int:
        """Close every connection this app holds to `tier`'s database. A socket
        whose store this closes fails its next read and the page reconnects -
        to nothing, once the tier is gone, which is the point."""
        import sqlite3

        closed = 0
        for store in list(open_stores[tier]):
            try:
                store.close()
                closed += 1
            except sqlite3.Error:
                pass  # owned by another thread; it is short-lived and closes itself
        return closed

    def resolve(store: Store, name: str | None) -> Project:
        try:
            return store.get_project(name)
        except (NotFound, Exception) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def read(name: str | None, fn) -> Any:
        store = opened()
        try:
            return fn(store, resolve(store, name))
        finally:
            store.close()

    async def _quieten_proactor_resets() -> None:
        """Stop Windows' event loop printing a traceback every time a tab closes.

        On Windows, asyncio's Proactor transport calls `socket.shutdown()` while
        tearing a connection down. If the peer has already gone - a refreshed
        page, a closed tab, a dropped chat socket - the shutdown raises
        `ConnectionResetError: [WinError 10054]`, which reaches the loop's
        exception handler and prints a full traceback with no actionable content.
        A dashboard that logs a stack trace every time somebody closes a tab
        teaches its operator to ignore the log, which is the one thing the log
        cannot afford (see docs/OBSERVABILITY.md).

        This is a CPython issue, not one of ours: the connection is already gone
        either way, and there is nothing for a caller to do about it. Only that
        exact teardown path is dropped - every other unhandled exception is
        passed to the previous handler untouched, so a real fault still surfaces.
        """
        if sys.platform != "win32":
            return
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()

        def handle(target: Any, context: dict[str, Any]) -> None:
            exc = context.get("exception")
            message = context.get("message") or ""
            if (
                isinstance(exc, (ConnectionResetError, ConnectionAbortedError))
                and "_call_connection_lost" in message
            ):
                # The peer hung up mid-teardown. Recorded at debug so it is still
                # findable, never raised to the operator as a fault.
                apilog.debug(
                    "CLIENT_DISCONNECTED",
                    "peer closed the connection during transport teardown",
                    error_type=type(exc).__name__,
                )
                return
            if previous is not None:
                previous(target, context)
            else:
                target.default_exception_handler(context)

        loop.set_exception_handler(handle)

    # Registered rather than decorated: `@app.on_event` is deprecated, and the
    # startup pass is a plain function so tests can call it directly.
    app.router.on_startup.append(_startup)
    # Async, because installing the handler needs the loop uvicorn is running.
    app.router.on_startup.append(_quieten_proactor_resets)

    async def _start_runtimes() -> None:
        runtimes.start()

    app.router.on_startup.append(_start_runtimes)
    app.router.on_shutdown.append(runtimes.shutdown)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        # `pid` is the interpreter actually serving. A supervisor needs it for a
        # last-resort stop: on Windows the process it launched is a venv
        # launcher, and killing that leaves this one running.
        return {"ok": True, "db": str(path), "exists": path.exists(), "pid": os.getpid()}

    # ---- AI accounts (accounts.py) ---------------------------------------
    #
    # Signing in to the CLIs PEGASUS drives, without a terminal. PEGASUS starts
    # the CLI's own sign-in and watches it; it never handles a credential.

    #
    # Every route below takes an account *key* ("claude-default", "claude-2")
    # or a provider name, which means that provider's default account - so a
    # sign-in card written before accounts existed still means what it meant.

    def _account(provider: str):
        from . import accounts

        try:
            account = accounts.get(provider)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"no account {provider!r}") from None
        if account.provider not in accounts.PROBES:
            raise HTTPException(status_code=404, detail=f"no account type {account.provider!r}")
        return accounts

    @app.get("/api/accounts")
    def list_accounts(refresh: bool = False) -> list[dict[str, Any]]:
        from . import accounts

        return [
            s.as_dict()
            for s in accounts.all_statuses(
                max_age=0 if refresh else accounts.STATUS_TTL, tier=tiers.current.get()
            )
        ]

    @app.post("/api/accounts")
    def add_account(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """A new Claude account with a login folder of its own. Signed out until
        the person signs in to it."""
        from . import accounts

        try:
            account = accounts.add_account(
                str(body.get("provider") or "claude_code"),
                str(body.get("name") or ""),
                str(body.get("tier") or tiers.current.get()),
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return accounts.status(account.key).as_dict()

    @app.patch("/api/accounts/{key}")
    def rename_account(key: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from . import accounts

        _account(key)
        try:
            account = accounts.rename_account(key, str(body.get("name") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        accounts.forget(account.key)
        return accounts.status(account.key).as_dict()

    @app.delete("/api/accounts/{key}")
    def remove_account(key: str) -> dict[str, Any]:
        """Sign an account out and delete its login folder. Never the default one."""
        from . import accounts

        _account(key)
        try:
            accounts.remove_account(key)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"removed": key}

    @app.post("/api/accounts/{provider}/login")
    def account_login(provider: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        accounts = _account(provider)
        method = "console" if body.get("method") == "console" else "claudeai"
        try:
            return accounts.start_login(provider, method)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/accounts/{provider}/login")
    def account_login_state(provider: str) -> dict[str, Any]:
        state = _account(provider).login_state(provider)
        if state is None:
            raise HTTPException(status_code=404, detail="no sign-in has been started")
        return state

    @app.post("/api/accounts/{provider}/login/code")
    def account_login_code(provider: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            return _account(provider).submit_code(provider, str(body.get("code") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.delete("/api/accounts/{provider}/login")
    def account_login_cancel(provider: str) -> dict[str, Any]:
        return _account(provider).cancel_login(provider) or {"state": "cancelled"}

    @app.post("/api/accounts/{provider}/logout")
    def account_logout(provider: str) -> dict[str, Any]:
        try:
            return _account(provider).sign_out(provider).as_dict()
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/tiers/work/wipe")
    async def wipe_work_data(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Delete all of Pegasus's Work data (pegasus/wipe.py): the Work
        database, every Work account's login (signed out first), attachments
        and usage. Never a repository, never anything Personal.

        Requires `{"confirm": "wipe work data"}` exactly - the phrase the person
        types - so no stray or replayed request can do it. Refused while a Work
        reply is running; Work's CLI processes are stopped first.
        """
        from . import wipe

        if str(body.get("confirm") or "").strip().lower() != wipe.CONFIRM_PHRASE:
            raise HTTPException(
                status_code=422, detail=f'type "{wipe.CONFIRM_PHRASE}" to confirm'
            )
        if runtimes.tier_busy("work"):
            raise HTTPException(
                status_code=409, detail="A Work chat is still answering. Stop it, then wipe."
            )
        repo_paths: list[str] = []
        if tier_paths["work"].exists():
            store = opened("work")
            try:
                repo_paths = [p.repo_path for p in store.list_projects()]
            finally:
                store.close()
        await runtimes.stop_tier("work")
        close_tier("work")
        try:
            result = await asyncio.to_thread(
                wipe.wipe_work, tier_paths["work"], repo_paths
            )
        except wipe.WipeRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        with _USAGE_CACHES_LOCK:
            for key in [k for k in _USAGE_CACHES if k[0] == "work"]:
                _USAGE_CACHES.pop(key, None)
        return result.as_dict()

    @app.get("/api/doctor")
    def doctor_report() -> dict[str, Any]:
        """Can this machine run PEGASUS? See doctor.py. Slow-ish (it starts the
        hook and each CLI once), so it is asked on first run and on demand, never
        polled."""
        from . import doctor

        checks = doctor.run_checks()
        built = ui_is_built()
        checks.insert(1, doctor.Check(
            "ui", "Dashboard files", built, True,
            str(_ui_dist()) if built else f"no index.html in {_ui_dist()}",
            "" if built else "Reinstall Pegasus (or run `npm run build` in web/).",
        ))
        return doctor.report(checks)

    @app.post("/api/shutdown", status_code=202)
    def shutdown_server() -> dict[str, Any]:
        """Stop this server the way Ctrl+C would, so `runtimes.shutdown` runs.

        Windows has no SIGTERM: a supervisor that wants the engine gone can only
        kill it, and a killed engine leaves every chat's CLI process running and
        possibly billing (docs/DESKTOP-PLAN.md, finding 4). This is the graceful
        path the desktop shell takes first.

        Only served behind the guard. Without a token any web page could stop the
        dashboard, which is a nuisance rather than a breach - but there is no
        reason to offer it.

        Detached `pegasus run` agents are unaffected: they were never this
        process's to stop.
        """
        if not app.state.guarded:
            raise HTTPException(status_code=403, detail="shutdown is only available on a guarded dashboard")
        stop = app.state.request_shutdown
        if stop is None:
            raise HTTPException(status_code=409, detail="this app is not running under serve(); nothing to stop")
        stop()
        return {"ok": True, "stopping": True}

    @app.get("/api/projects")
    def projects() -> list[dict[str, Any]]:
        # Listing must not create a tier: before its first project (or after a
        # wipe) Work has no database, and a read should leave it that way.
        if not tier_paths[tiers.current.get()].exists():
            return []
        store = opened()
        try:
            return [project_view(p) for p in store.list_projects()]
        finally:
            store.close()

    @app.post("/api/projects")
    def create_project(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Register a new repository with PEGASUS."""
        repo_path_raw = body.get("repo_path")
        if not repo_path_raw or not isinstance(repo_path_raw, str) or not repo_path_raw.strip():
            raise HTTPException(status_code=422, detail="repo_path must be a non-empty string")

        repo_path = Path(repo_path_raw.strip()).expanduser().resolve()
        project_name = (body.get("name") or "").strip() or repo_path.name
        init_if_missing = body.get("init_if_missing", True)
        # Fixed for the project's life (guardrail 1): there is no "change tier".
        tier = str(body.get("tier") or "personal")
        if tier not in tiers.TIERS:
            raise HTTPException(status_code=422, detail=f"tier must be one of {', '.join(tiers.TIERS)}")
        # One repository, one tier (guardrail 8), and one name across both so a
        # request naming a project reaches exactly one database.
        for other in tiers.TIERS:
            if other == tier or not tier_paths[other].exists():
                continue
            elsewhere = opened(other)
            try:
                for p in elsewhere.list_projects():
                    if p.name == project_name or Path(p.repo_path) == repo_path:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                f"'{p.name}' ({p.repo_path}) is already a "
                                f"{tiers.TIER_LABEL[other]} project. A folder belongs to one tier, "
                                "and names are shared across both."
                            ),
                        )
            finally:
                elsewhere.close()

        if not gitutil.is_repo(repo_path):
            if not init_if_missing:
                raise HTTPException(status_code=400, detail=f"'{repo_path}' is not a Git repository")
            repo_path.mkdir(parents=True, exist_ok=True)
            try:
                gitutil.git(repo_path, "init", "-b", "main")
            except gitutil.GitError:
                gitutil.git(repo_path, "init")
                gitutil.git(repo_path, "checkout", "-b", "main", check=False)
            gitutil.git(repo_path, "config", "user.name", "PEGASUS", check=False)
            gitutil.git(repo_path, "config", "user.email", "pegasus@local", check=False)
            if not gitutil.has_commits(repo_path):
                gitutil.git(repo_path, "add", "-A")
                status = gitutil.git(repo_path, "status", "--porcelain", check=False)
                if not status.strip():
                    readme = repo_path / "README.md"
                    if not readme.exists():
                        readme.write_text(f"# {project_name}\n", encoding="utf-8")
                    gitutil.git(repo_path, "add", "-A")
                gitutil.git(repo_path, "commit", "-m", "Initial commit from PEGASUS", check=False)

        root = gitutil.repo_root(repo_path)
        if not gitutil.has_commits(root):
            gitutil.git(root, "config", "user.name", "PEGASUS", check=False)
            gitutil.git(root, "config", "user.email", "pegasus@local", check=False)
            gitutil.git(root, "add", "-A")
            status = gitutil.git(root, "status", "--porcelain", check=False)
            if not status.strip():
                readme = root / "README.md"
                if not readme.exists():
                    readme.write_text(f"# {project_name}\n", encoding="utf-8")
                gitutil.git(root, "add", "-A")
            gitutil.git(root, "commit", "-m", "Initial commit from PEGASUS", check=False)

        store = opened(tier)
        try:
            # Check if repo path is already registered
            try:
                existing_by_path = store.get_project(str(root))
            except (NotFound, StoreError):
                existing_by_path = None
            if existing_by_path is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"Repository '{root}' is already registered as project '{existing_by_path.name}'",
                )

            # Check if project name is already in use
            try:
                existing_by_name = store.get_project(project_name)
            except (NotFound, StoreError):
                existing_by_name = None
            if existing_by_name is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"Project name '{project_name}' is already in use",
                )

            det = detect.detect(root)
            branch = gitutil.default_branch(root)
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

            return {"ok": True, "project": project_view(project)}
        finally:
            store.close()

    @app.post("/api/projects/{name}/hide")
    def hide_project(name: str) -> dict[str, Any]:
        """Put a project out of sight. Its tasks and chats are kept, and it can
        be shown again; nothing is deleted (a folder that went away may return)."""
        store = opened()
        try:
            return project_view(store.set_project_hidden(resolve(store, name).id, True))
        finally:
            store.close()

    @app.post("/api/projects/{name}/unhide")
    def unhide_project(name: str) -> dict[str, Any]:
        store = opened()
        try:
            return project_view(store.set_project_hidden(resolve(store, name).id, False))
        finally:
            store.close()

    # Remove (with a backup first), Remove all missing, and restore from a
    # backup: pegasus/projects_admin.py.
    from . import projects_admin

    projects_admin.install_routes(
        app, opened=opened, tier_paths=tier_paths, runtimes=runtimes, project_view=project_view
    )

    @app.post("/api/projects/{name}/relocate")
    def relocate_project(name: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Point a project at the folder its repository was moved to.

        Refused when the folder is not a Git repository, belongs to another
        project, or - judged by the commits this project's tasks started from -
        is a *different* repository. Pointing a project's history at somebody
        else's code would make every task's base commit a dangling reference.
        `force` overrides only that last check, for a repository whose history
        was rewritten.
        """
        raw = body.get("repo_path")
        if not raw or not isinstance(raw, str):
            raise HTTPException(status_code=422, detail="Choose the folder the project moved to.")
        target = Path(raw.strip()).expanduser()
        if not target.is_dir():
            raise HTTPException(status_code=400, detail=f"{target} is not a folder on this computer.")
        if not gitutil.is_repo(target):
            raise HTTPException(status_code=400, detail=f"{target} is not a Git repository.")
        root = gitutil.repo_root(target)
        store = opened()
        try:
            project = resolve(store, name)
            for other in store.list_projects():
                if other.id != project.id and Path(other.repo_path) == root:
                    raise HTTPException(
                        status_code=409,
                        detail=f"That folder is already the project “{other.name}”.",
                    )
            bases = {t.base_commit for t in store.list_tasks(project.id) if t.base_commit}
            if bases and not body.get("force"):
                known = [
                    b for b in bases
                    if gitutil.git(root, "rev-parse", "--verify", "--quiet", f"{b}^{{commit}}", check=False)
                ]
                if not known:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "That folder looks like a different repository: none of the commits "
                            f"this project's tasks started from are in it. Choose the folder "
                            f"“{project.name}” moved to."
                        ),
                    )
            return project_view(store.relocate_project(project.id, root))
        finally:
            store.close()

    @app.api_route("/api/browse-directory", methods=["GET", "POST"])
    async def browse_directory() -> dict[str, Any]:
        """Open the native OS folder picker dialog to select a directory."""
        def _open_picker() -> str | None:
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                selected = filedialog.askdirectory(title="Select Git Repository")
                root.destroy()
                if selected:
                    return str(Path(selected).resolve())
                return None
            except Exception:
                import subprocess
                ps_cmd = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
                    "$f.Description = 'Select Git Repository'; "
                    "$f.ShowNewFolderButton = $false; "
                    "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { $f.SelectedPath }"
                )
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    capture_output=True,
                    text=True,
                    **proc.hidden(),
                )
                out = res.stdout.strip()
                if out:
                    return str(Path(out).resolve())
                return None

        path = await asyncio.to_thread(_open_picker)
        return {"path": path, "cancelled": path is None}

    @app.get("/api/projects/{name}/overview")
    def project_overview(name: str) -> dict[str, Any]:
        return read(name, overview)

    @app.get("/api/projects/{name}/insights")
    def project_insights(name: str, all_projects: bool = False, days: int = 30) -> dict[str, Any]:
        if days not in (7, 30, 90):
            raise HTTPException(status_code=422, detail="days must be 7, 30 or 90")

        def summarize(store: Store, project: Project) -> dict[str, Any]:
            projects = store.list_projects() if all_projects else [project]
            result = store.conversation_insights((p.id for p in projects), days)
            return {
                **result,
                "tier": project.tier,
                "scope": "tier" if all_projects else "project",
                "project_count": len(projects),
                "project_names": [p.name for p in projects],
            }

        return read(name, summarize)

    @app.get("/api/projects/{name}/working-tree")
    def project_working_tree(name: str) -> dict[str, Any]:
        """The one piece of Git state a chat user cares about: which branch the
        repository is on and how many files are uncommitted (docs/PLAN-CHAT-FIRST.md §5).

        Read live, never cached - a person edits this tree while chatting. A
        repository git cannot read (folder gone, mid-rebase oddities, no
        commits) answers with `error` rather than failing: Home must still draw.
        """
        def look(store: Store, project: Project) -> dict[str, Any]:
            repo = Path(project.repo_path)
            if not repo.is_dir():
                return {"branch": None, "changed": None, "error": "The project's folder is missing."}
            try:
                st = gitutil.status(repo)
            except gitutil.GitError as exc:
                return {"branch": None, "changed": None, "error": str(exc)}
            return {
                "branch": None if st.detached else st.branch,
                "detached": st.detached,
                "changed": len(st.tracked) + len(st.untracked),
                "error": None,
            }

        return read(name, look)

    @app.get("/api/projects/{name}/files")
    def project_files(name: str) -> dict[str, Any]:
        """Every path the chat's Files pane can open (docs/PLAN-CHAT-FIRST.md §6).

        Tracked plus untracked-not-ignored, read live. Paths only; contents are
        asked for one file at a time. A missing folder answers with `error`.
        """
        def look(store: Store, project: Project) -> dict[str, Any]:
            repo = Path(project.repo_path)
            if not repo.is_dir():
                return {"paths": [], "untracked": [], "truncated": False, "error": "The project's folder is missing."}
            try:
                return {**files_mod.list_files(repo).as_dict(), "error": None}
            except gitutil.GitError as exc:
                return {"paths": [], "untracked": [], "truncated": False, "error": str(exc)}

        return read(name, look)

    @app.get("/api/projects/{name}/file")
    def project_file(name: str, path: str) -> dict[str, Any]:
        """One file's text for the read-only viewer. Refuses any path the file
        list would not show (ignored, outside the repository, `.git/`)."""
        def look(store: Store, project: Project) -> dict[str, Any]:
            repo = Path(project.repo_path)
            if not repo.is_dir():
                raise HTTPException(status_code=404, detail="The project's folder is missing.")
            try:
                return files_mod.read_file(repo, path)
            except files_mod.FileViewError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except gitutil.GitError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        return read(name, look)

    @app.get("/api/projects/{name}/tasks")
    def project_tasks(name: str, state: str | None = None) -> list[dict[str, Any]]:
        wanted = [TaskState(state)] if state else None
        return read(name, lambda s, p: [t.model_dump() for t in s.list_tasks(p.id, wanted)])

    @app.get("/api/projects/{name}/tasks/{ref}")
    def project_task(name: str, ref: str) -> dict[str, Any]:
        store = opened()
        try:
            return task_detail(store, resolve(store, name), ref)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/agents")
    def project_agents(name: str) -> list[dict[str, Any]]:
        return read(name, agents)

    @app.get("/api/projects/{name}/blocked")
    def project_blocked(name: str) -> dict[str, Any]:
        return read(name, blocked)

    @app.get("/api/projects/{name}/activity")
    def project_activity(name: str, limit: int = 50) -> dict[str, Any]:
        return read(name, lambda s, p: activity(s, p, limit))

    @app.get("/api/projects/{name}/attention")
    def project_attention(name: str) -> list[dict[str, Any]]:
        return read(name, attention)

    @app.get("/api/status")
    def all_projects_status() -> dict[str, Any]:
        """What is running, and what needs a person - across every project.

        The question the desktop tray and its notifications ask every few
        seconds. One read instead of two per project, and composed of the same
        `attention` the dashboard shows, so a notification can never name a
        task the Review queue does not. A project that cannot be read is
        reported rather than dropped: silence would read as "nothing to do".
        """
        store = opened()
        try:
            active: list[dict[str, Any]] = []
            waiting: list[dict[str, Any]] = []
            unreadable: list[dict[str, str]] = []
            for project in store.list_projects():
                try:
                    for task in store.list_tasks(project.id, list(LIVE_TASK_STATES)):
                        active.append({
                            "project": project.name, "ref": task.ref,
                            "title": task.title, "state": task.state.value,
                        })
                    for row in attention(store, project):
                        task = row["task"]
                        waiting.append({
                            "project": project.name, "ref": task["ref"], "title": task["title"],
                            "state": task["state"], "reason": row["reason"],
                        })
                except Exception as exc:  # one broken project must not blank the others
                    unreadable.append({"project": project.name, "error": str(exc)})
            return {"active": active, "attention": waiting, "unreadable": unreadable}
        finally:
            store.close()

    # ---- diagnostics ---------------------------------------------------
    #
    # A read surface, and only that. Logs answer "why did the system behave that
    # way?"; every lifecycle control lives on the task endpoints above, and
    # nothing here writes anything.

    @app.get("/api/logs")
    def get_logs(
        project: str | None = None,
        task: str | None = None,
        run: int | None = None,
        level: str | None = None,
        component: str | None = None,
        event: str | None = None,
        agent: str | None = None,
        since: str | None = None,
        until: str | None = None,
        search: str | None = None,
        limit: int = 100,
        cursor: int | None = None,
    ) -> dict[str, Any]:
        """One bounded, deterministically ordered page of diagnostic records.

        Paged by row id rather than by timestamp: `ts` has second granularity and
        a run writes many records inside one second, so a timestamp cursor would
        either skip or repeat them. `next_cursor` is null when the page is the
        last one.

        `task` is a ref (`T-001`) rather than an id, because that is what a
        person reading a task page has in front of them.
        """
        store = opened()
        try:
            project_id: int | None = None
            task_id: int | None = None
            if project:
                resolved = resolve(store, project)
                project_id = resolved.id
                if task:
                    task_id = store.get_task(resolved.id, task).id
            elif task:
                # Without a project a ref is ambiguous, so it is matched by the
                # denormalized column rather than resolved to an id.
                pass

            rows = store.query_logs(
                project_id=project_id,
                task_id=task_id,
                task_ref=task,
                run_id=run,
                level=level,
                component=component,
                event=event,
                agent=agent,
                since=since,
                until=until,
                search=search,
                limit=limit,
                cursor=cursor,
            )
            return {
                "logs": rows,
                # Only when the page was full: a short page is the end of the
                # data, and offering a cursor there invites a pointless request.
                "next_cursor": rows[-1]["id"] if len(rows) >= min(limit, 500) else None,
                "count": len(rows),
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/logs/facets")
    def get_log_facets(project: str | None = None) -> dict[str, Any]:
        """The values the filters can actually take, so the UI offers real ones.

        Read from the data rather than from a hardcoded list: a component that
        stopped logging should stop being offered, and a new one should appear
        without a frontend change.
        """
        store = opened()
        try:
            project_id = resolve(store, project).id if project else None

            def distinct(column: str) -> list[str]:
                scope = "AND project_id = ?" if project_id is not None else ""
                args = (project_id,) if project_id is not None else ()
                rows = store.conn.execute(
                    f"SELECT DISTINCT {column} FROM log "
                    f"WHERE {column} IS NOT NULL AND {column} != '' {scope} "
                    f"ORDER BY {column} LIMIT 200",
                    args,
                ).fetchall()
                return [r[0] for r in rows]

            return {
                "components": distinct("component"),
                "events": distinct("event"),
                "agents": distinct("agent"),
                "levels": list(LOG_LEVELS),
            }
        finally:
            store.close()

    @app.get("/api/projects/{name}/graph")
    def project_graph(name: str) -> dict[str, Any]:
        return read(name, graph_view)

    @app.post("/api/projects/{name}/tasks")
    def create_task(name: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Create a task in the project. Mirrors `pegasus task create`."""
        title = body.get("title")
        if not title:
            raise HTTPException(status_code=422, detail="title is required")
        objective = body.get("objective", "")
        scope = body.get("scope") or []
        read_scope = body.get("read_scope") or []
        depends_on = body.get("depends_on") or []
        risk_str = str(body.get("risk", "LOW")).upper()
        try:
            risk = RiskTier(risk_str)
        except ValueError:
            risk = RiskTier.LOW
        max_runtime = body.get("max_runtime")
        max_retries = int(body.get("max_retries", 2))
        max_tokens = body.get("max_tokens")
        max_cost = body.get("max_cost")
        context_paths = [str(p) for p in (body.get("context") or [])]

        store = opened()
        try:
            project = resolve(store, name)
            scopes: list[tuple[str, ScopeMode]] = [(g, ScopeMode.WRITE) for g in scope]
            scopes += [(g, ScopeMode.READ) for g in read_scope]

            deps = []
            for ref in depends_on:
                deps.append(store.get_task(project.id, ref))

            task = store.create_task(
                project_id=project.id,
                title=title,
                objective=objective,
                risk_tier=risk,
                max_wall_seconds=max_runtime,
                max_retries=max_retries,
                max_tokens=max_tokens,
                max_cost=max_cost,
                scope=scopes,
            )
            # What the requester attached, before anything else touches the task.
            # Goes through the context service so the read-scope rows it implies
            # are written by the same code the dashboard's later edits use - and
            # so a bad path is refused here rather than discovered by an agent
            # that could not find it.
            if context_paths:
                context_mod.attach(
                    store, project, task, context_paths, require_valid=True
                )

            graph = TaskGraph(store, project)
            for dep in deps:
                graph.add_dependency(task, dep, reason="declared at creation")
            if deps:
                store.set_task_state(task.id, TaskState.PLANNED)
                store.set_task_state(task.id, TaskState.BLOCKED)
            else:
                store.set_task_state(task.id, TaskState.PLANNED)
                store.set_task_state(task.id, TaskState.READY)

            graph.refresh_conflicts()
            return task_detail(store, project, task.ref)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except GraphError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except context_mod.ContextError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/tasks/{ref}/approve")
    def approve(name: str, ref: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """The one write. Delegated to the pipeline, never reimplemented here.

        A dashboard that could complete a task by its own route would make "the
        checks decide completion" true of the CLI and merely aspirational
        everywhere else - so this opens the same integration gate.
        """
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            pipeline = TaskPipeline(store, project)
            queued: str | None = None
            try:
                pipeline.approve(
                    task,
                    approved_by=body.get("by") or "dashboard",
                    notes=body.get("notes", ""),
                    wait=APPROVE_WAIT_SECONDS,
                )
            except LockBusy as exc:
                # Another gate holds the integration checkout. The approval is
                # already recorded; the merge waits its turn in its own process
                # rather than holding this request open for however long that is.
                spawned = execution.spawn_settle(store, project, task)
                queued = (
                    f"Approved. {exc}; this task will merge once that finishes."
                    if spawned.started
                    else f"Approved, but {exc} and the merge could not be queued "
                    f"({spawned.reason}). Run `pegasus task settle {task.ref}`."
                )
            detail = task_detail(store, project, ref)
            if queued:
                detail["integration_queued"] = queued
            return detail
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PipelineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    def _spawn(
        store: Store,
        project: Project,
        task: Task,
        agent_name: str | None,
        timeout: int | None,
        unsafe_no_scope: bool,
        resume: bool = False,
    ) -> dict[str, Any]:
        """Start a run in its own process, and turn a refusal into a status code.

        This replaced a `BackgroundTasks` worker that ran the agent *inside* the
        web process. The endpoint's job is to record an intent and launch a
        supervisor; owning the agent's lifetime is what made a dashboard restart
        an orphaned-agent event. See `pegasus/execution.py`.
        """
        spawned = execution.spawn_run(
            store,
            project,
            task,
            agent=agent_name,
            timeout=timeout,
            unsafe_no_scope=unsafe_no_scope,
            resume=resume,
        )
        if not spawned.started:
            # 409: the request was well-formed and the state refused it, which is
            # exactly what a duplicate Run click is.
            raise HTTPException(status_code=409, detail=spawned.reason)
        return {
            "ok": True,
            "ref": task.ref,
            "state": store.get_task_by_id(task.id).state.value,
            "status": "resumed" if resume else "started",
            "pid": spawned.pid,
        }

    @app.post("/api/projects/{name}/tasks/{ref}/run")
    def run_task(
        name: str,
        ref: str,
        body: dict[str, Any] = Body(default={}),
    ) -> dict[str, Any]:
        """Run a task through its lifecycle (prepare -> execute -> capture -> verify -> review -> integrate)."""
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            agent_name = body.get("agent")
            timeout = body.get("timeout")
            unsafe_no_scope = bool(body.get("unsafe_no_scope", False))

            if agent_name:
                store.get_agent(agent_name)
            elif not store.list_agents():
                raise HTTPException(status_code=400, detail="No agents registered to run task")

            pipeline = TaskPipeline(store, project, require_scope_enforcement=not unsafe_no_scope)
            task = pipeline.prepare(task, install=False, provision=True)

            return _spawn(store, project, task, agent_name, timeout, unsafe_no_scope)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (PipelineError, StoreError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/tasks/{ref}/continue")
    def continue_task(
        name: str,
        ref: str,
        body: dict[str, Any] = Body(default={}),
    ) -> dict[str, Any]:
        """Resume a task from its latest checkpoint."""
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            if task.state not in RESUMABLE_TASK_STATES:
                raise HTTPException(
                    status_code=409,
                    detail=f"{task.ref} is {task.state.value}, not in a resumable state",
                )
            # Resume is this endpoint, not a separate one: PAUSED is a resumable
            # state like any other, and a paused task rejoins the queue through
            # READY so the ordinary run path carries it the rest of the way. What
            # the next run receives is the checkpoint - not the previous agent's
            # conversation, which is stored nowhere and cannot be restored.
            if task.state is TaskState.PAUSED:
                task = TaskPipeline(store, project).resume(task)
            handoff_mod.build(store, task)
            agent_name = body.get("agent")
            timeout = body.get("timeout")
            unsafe_no_scope = bool(body.get("unsafe_no_scope", False))

            return _spawn(
                store, project, task, agent_name, timeout, unsafe_no_scope, resume=True
            )
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (PipelineError, handoff_mod.HandoffError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    def _stop(name: str, ref: str, intent: StopIntent, body: dict[str, Any]) -> dict[str, Any]:
        """Pause and cancel are one code path with two intents.

        Neither kills anything from here. The request is written durably and the
        run's own supervision loop acts on it - which is what makes this correct
        regardless of where the worker lives, and what makes it survive the
        backend dying between the ask and the stop.
        """
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            pipeline = TaskPipeline(store, project)
            outcome = pipeline.request_stop(
                task, intent, requested_by=body.get("by") or "dashboard"
            )
            return {
                # `ok` reports that the request was handled, not that the task has
                # reached its new state - a run stops on the agent's timescale.
                "ok": outcome.accepted,
                "ref": outcome.task.ref,
                "state": outcome.task.state.value,
                "status": (
                    f"{intent.value}d"
                    if outcome.immediate
                    else f"{outcome.intent.value}_requested"
                ),
                "message": outcome.detail,
                "already_requested": outcome.already_requested,
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PipelineError as exc:
            # 409, not 400: the task is in a state this action does not apply to,
            # which the UI reports as "the task changed while this was pending".
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/tasks/{ref}/pause")
    def pause_task(name: str, ref: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """Stop a running task and keep everything it has done."""
        return _stop(name, ref, StopIntent.PAUSE, body)

    @app.post("/api/projects/{name}/tasks/{ref}/cancel")
    def cancel_task(name: str, ref: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """Abandon a task deliberately. Terminal, and reversible only by reopening."""
        return _stop(name, ref, StopIntent.CANCEL, body)

    @app.post("/api/projects/{name}/tasks/{ref}/reopen")
    def reopen_task(name: str, ref: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """Reverse a completed or cancelled task, revoking what it taught."""
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            pipeline = TaskPipeline(store, project)
            task, revoked = pipeline.reopen(task, reason=body.get("reason", ""))
            return {
                "ok": True,
                "ref": task.ref,
                "state": task.state.value,
                "status": "reopened",
                "message": (
                    f"{len(revoked)} memory entr{'y' if len(revoked) == 1 else 'ies'} revoked"
                    if revoked
                    else "reopened"
                ),
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PipelineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/tasks/{ref}/requeue")
    def requeue_task(name: str, ref: str) -> dict[str, Any]:
        """Put a reopened task back where the scheduler can find it.

        The second half of `reopen`, which deliberately stops at REOPENED:
        revoking what a task taught is a separate decision from deciding it
        should run again.
        """
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            pipeline = TaskPipeline(store, project)
            task = pipeline.requeue(task)
            return {"ok": True, "ref": task.ref, "state": task.state.value}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PipelineError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/tasks/{ref}/checkpoint")
    def capture_checkpoint(name: str, ref: str) -> dict[str, Any]:
        """Capture and fold a checkpoint for the task on demand."""
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            res = checkpoint_mod.capture(store, task)
            return {
                "ok": True,
                "checkpoint": res.checkpoint.model_dump(),
                "closed_abandoned_run": res.closed_abandoned_run,
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except checkpoint_mod.CheckpointError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/tasks/{ref}/handoff")
    def get_handoff(name: str, ref: str) -> dict[str, Any]:
        """Render a human-readable handoff package for the task."""
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            package = handoff_mod.build(store, task)
            rendered = handoff_mod.render(package)
            return {
                "ok": True,
                "markdown": rendered,
                "summary": package.checkpoint.summary,
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except handoff_mod.HandoffError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/schedule")
    def get_schedule(name: str) -> dict[str, Any]:
        """Return the current scheduler frontier and blocked/deferred tasks."""
        store = opened()
        try:
            project = resolve(store, name)
            scheduler = Scheduler(store, project)
            plan = scheduler.frontier()
            return plan.as_dict()
        finally:
            store.close()

    @app.post("/api/projects/{name}/schedule/run")
    def run_schedule(
        name: str,
        body: dict[str, Any] = Body(default={}),
    ) -> dict[str, Any]:
        """Execute the safe frontier of ready tasks."""
        store = opened()
        try:
            project = resolve(store, name)
            scheduler = Scheduler(store, project)
            plan = scheduler.frontier()
            if plan.halted:
                raise HTTPException(
                    status_code=409,
                    detail=f"Scheduling is halted: {plan.halt_reason}",
                )
            if not plan.slots:
                return {"ok": True, "slots": [], "message": "No tasks are currently ready on the frontier"}

            started: list[dict[str, Any]] = []
            refused: list[dict[str, Any]] = []
            for slot in plan.slots:
                # Each slot is launched independently: one task refusing to start
                # is not a reason to withhold the rest of a safe frontier.
                spawned = execution.spawn_run(
                    store,
                    project,
                    slot.task,
                    agent=slot.agent.name,
                    timeout=body.get("timeout"),
                )
                if spawned.started:
                    started.append(
                        {"task": slot.task.ref, "agent": slot.agent.name, "pid": spawned.pid}
                    )
                else:
                    refused.append({"task": slot.task.ref, "reason": spawned.reason})
            return {"ok": True, "slots": started, "refused": refused, "status": "started"}
        finally:
            store.close()

    @app.get("/api/adapters")
    def list_adapters() -> list[dict[str, Any]]:
        """List available agent adapter keys and display names."""
        result = []
        for key in available_adapters():
            cls = get_adapter_class(key)
            result.append({"key": key, "display_name": cls.display_name})
        return result

    @app.post("/api/agents/register")
    def register_agent(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Register an agent with a provider account."""
        name = body.get("name")
        adapter = body.get("adapter")
        provider = body.get("provider", "anthropic")
        account = body.get("account", "default")
        max_concurrent = int(body.get("max_concurrent", 1))
        daily_tokens = body.get("daily_tokens")
        config_dir = body.get("config_dir")
        if not name or not adapter:
            raise HTTPException(status_code=422, detail="name and adapter are required")

        store = opened()
        try:
            adapter_class = get_adapter_class(adapter)
            prov = store.upsert_provider(
                provider, account, max_concurrent=max_concurrent, daily_token_budget=daily_tokens
            )
            # The adapter probes the account directory itself. Reading
            # `.claude.json` here as well would put one vendor's file format in
            # three places, which is how the CLI registration path ended up
            # without it and produced two agents sharing one identity.
            caps = adapter_class.discover(
                config_dir=str(config_dir).strip() or None if config_dir else None
            )
            agent = store.register_agent(
                name, adapter, prov.id, version=caps.version, capabilities=caps.as_dict()
            )
            return {"ok": True, "agent": agent.model_dump(), "capabilities": caps.as_dict()}
        except AdapterError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/agents/{agent_name}/discover")
    def discover_agent(agent_name: str) -> dict[str, Any]:
        """Re-probe an agent's CLI capabilities."""
        store = opened()
        try:
            agent_row = store.get_agent(agent_name)
            adapter_class = get_adapter_class(agent_row.adapter)
            # Re-probing must not forget which account this agent is. The stored
            # config dir is the operator's decision; discovery refreshes the
            # binary's capabilities around it, it does not get a vote on it.
            caps = adapter_class.discover(
                config_dir=agent_row.capabilities.get("config_dir")
            )
            agent = store.register_agent(
                agent_row.name,
                agent_row.adapter,
                agent_row.provider_id,
                version=caps.version,
                capabilities=caps.as_dict(),
            )
            return {"ok": True, "agent": agent.model_dump(), "capabilities": caps.as_dict()}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AdapterError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            store.close()

    # -----------------------------------------------------------------------
    # Configuration
    #
    # Every route here writes through a service that something else already
    # reads. `pegasus/settings.py` names the reader for each key, and the
    # verification, provider and agent routes call the same store methods the CLI
    # calls. Nothing in this section is a value the dashboard invents and keeps to
    # itself - a setting the backend does not consult is a control that lies.
    # -----------------------------------------------------------------------

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        """Every setting this build actually reads, with its value and source."""
        store = opened()
        try:
            return settings_mod.describe(store)
        finally:
            store.close()

    @app.post("/api/settings")
    def put_settings(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Apply changes, all or nothing, and return what is now in force.

        The response is the stored values re-read, not an echo of the request:
        the point of the screen is that what it shows afterwards is what the
        orchestrator will use.
        """
        values = body.get("values")
        if not isinstance(values, dict) or not values:
            raise HTTPException(status_code=422, detail="values must be a non-empty object")
        store = opened()
        try:
            applied = settings_mod.update_many(store, values)
            apilog.info(
                "SETTINGS_UPDATED",
                f"{len(applied)} setting(s) changed",
                keys=sorted(applied),
            )
            return {"ok": True, "applied": applied, "settings": settings_mod.describe(store)}
        except settings_mod.SettingError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/config")
    def project_config(name: str) -> dict[str, Any]:
        """How this one project is set up: repo, checks, baseline.

        Repo path and default branch are reported read-only. Moving a project's
        repository is not an edit - the worktrees, branches and recorded commits
        all point at the old one - so offering it as a field would be offering an
        action that cannot be honoured.
        """
        store = opened()
        try:
            project = resolve(store, name)
            root = Path(project.repo_path)
            commands = store.list_verification_commands(project.id)
            baseline = store.latest_baseline(project.id)
            try:
                head = gitutil.head_sha(root)
                current = gitutil.current_branch(root)
            except Exception:
                head, current = None, None
            return {
                "project": project_view(project),
                "repo": {
                    "path": project.repo_path,
                    "exists": root.exists(),
                    "default_branch": project.default_branch,
                    "current_branch": current,
                    "head": head,
                    "editable": False,
                    "why_read_only": (
                        "Branches, worktrees and every recorded commit point at this "
                        "path. Point PEGASUS at a different repository with "
                        "`pegasus init` instead."
                    ),
                },
                "verification_commands": [c.model_dump() for c in commands],
                "check_kinds": [k.value for k in CheckKind],
                "can_complete_tasks": bool(commands),
                "why_not": (
                    ""
                    if commands
                    else "No verification commands, so no task can ever reach COMPLETED: "
                    "'nothing to check' is not a pass."
                ),
                "baseline": baseline.model_dump() if baseline else None,
                "stack": project.stack,
            }
        finally:
            store.close()

    @app.get("/api/projects/{name}/config/detected")
    def detected_commands(name: str) -> dict[str, Any]:
        """What the repository looks like it needs, as a suggestion.

        Detection suggests and configuration decides, so this is a separate read:
        it never writes, and what it proposes is offered to the user rather than
        applied on their behalf.
        """
        store = opened()
        try:
            project = resolve(store, name)
            found = detect.detect(project.repo_path)
            return {
                "stack": found.stack,
                "commands": [
                    {"kind": c.kind.value, "command": c.command, "working_dir": c.working_dir}
                    for c in found.commands
                ],
                "install_commands": found.install_commands,
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/verification-commands")
    def set_verification_command(name: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Set one check. Always CONFIGURED, which retires the detected one."""
        store = opened()
        try:
            project = resolve(store, name)
            try:
                kind = CheckKind(str(body.get("kind", "")).upper())
            except ValueError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"kind must be one of {', '.join(k.value for k in CheckKind)}",
                ) from exc
            command = str(body.get("command", "")).strip()
            if not command:
                raise HTTPException(status_code=422, detail="command is required")
            store.set_verification_command(
                project.id,
                kind,
                command,
                CommandSource.CONFIGURED,
                working_dir=body.get("working_dir") or None,
                timeout_seconds=int(body.get("timeout_seconds", 1800)),
            )
            store.conn.commit()
            return project_config(name)
        finally:
            store.close()

    @app.delete("/api/projects/{name}/verification-commands/{command_id}")
    def delete_verification_command(name: str, command_id: int) -> dict[str, Any]:
        """Remove one check.

        A project with no checks cannot complete a task, so the config response
        this returns says so rather than leaving the screen looking fine.
        """
        store = opened()
        try:
            project = resolve(store, name)
            store.conn.execute(
                "DELETE FROM verification_command WHERE id = ? AND project_id = ?",
                (command_id, project.id),
            )
            store.conn.commit()
            return project_config(name)
        finally:
            store.close()

    @app.post("/api/projects/{name}/baseline")
    def capture_baseline(name: str) -> dict[str, Any]:
        """Measure what is already failing, so a task is blamed only for what it broke.

        Runs the project's own checks on the repository as it stands. That takes as
        long as the suite takes, and it runs inline: it is a deliberate, rare,
        operator-initiated action, not something that happens while work is in
        flight.
        """
        store = opened()
        try:
            project = resolve(store, name)
            runner = VerificationRunner(store, project)
            if not runner.commands():
                raise HTTPException(
                    status_code=409,
                    detail="no verification commands configured; there is nothing to measure",
                )
            baseline = runner.capture_baseline()
            if baseline is None:
                raise HTTPException(
                    status_code=409,
                    detail="nothing to measure: the repository has no commit to baseline",
                )
            return {"ok": True, "baseline": baseline.model_dump()}
        finally:
            store.close()

    @app.post("/api/providers")
    def update_provider(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Edit an account's concurrency cap and daily budgets.

        Caps are per *account*, not per vendor - that is what makes spreading work
        across accounts mean anything.
        """
        name_ = str(body.get("name", "")).strip()
        account = str(body.get("account", "default")).strip() or "default"
        if not name_:
            raise HTTPException(status_code=422, detail="name is required")
        store = opened()
        try:
            existing = next(
                (
                    p
                    for p in store.list_providers()
                    if p.name == name_ and p.account_label == account
                ),
                None,
            )
            if existing is None:
                raise HTTPException(
                    status_code=404, detail=f"no provider account {name_}/{account}"
                )
            provider = store.upsert_provider(
                name_,
                account,
                max_concurrent=int(body.get("max_concurrent", existing.max_concurrent)),
                daily_token_budget=_optional_int(body, "daily_token_budget", existing.daily_token_budget),
                daily_cost_budget=_optional_float(body, "daily_cost_budget", existing.daily_cost_budget),
                reports_usage=bool(body.get("reports_usage", existing.reports_usage)),
            )
            store.conn.commit()
            return {"ok": True, "provider": provider.model_dump()}
        finally:
            store.close()

    @app.post("/api/agents/{agent_name}")
    def update_agent(agent_name: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Change what an agent *is*: its adapter, its provider account, its
        Claude account directory.

        The name is not editable and a request that tries is refused rather than
        quietly ignored. `agent.name` is the key `register_agent` upserts on and
        the handle every `run` row was written against, so "renaming" would
        create a second agent and leave the history pointing at the first.

        Everything here goes through the same `discover` + `register_agent` pair
        the registration endpoint uses, so an edit cannot reach a state a fresh
        registration could not.
        """
        store = opened()
        try:
            existing = store.get_agent(agent_name)

            requested_name = body.get("name")
            if requested_name is not None and str(requested_name).strip() != existing.name:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "an agent's name cannot be changed: run history is recorded "
                        "against it. Register a new agent and disable this one."
                    ),
                )

            adapter = str(body.get("adapter") or existing.adapter)
            adapter_class = get_adapter_class(adapter)

            current_provider = store.get_provider(existing.provider_id)
            provider_name = str(body.get("provider") or current_provider.name)
            account = str(body.get("account") or current_provider.account_label)
            prov = store.upsert_provider(
                provider_name,
                account,
                max_concurrent=int(body.get("max_concurrent", current_provider.max_concurrent)),
                daily_token_budget=_optional_int(
                    body, "daily_token_budget", current_provider.daily_token_budget
                ),
            )

            # An absent key keeps the configured directory; an explicit empty
            # string clears it back to the ambient account. Those are different
            # intentions and must not collapse into one.
            if "config_dir" in body:
                raw = body.get("config_dir")
                config_dir = str(raw).strip() or None if raw else None
            else:
                config_dir = existing.capabilities.get("config_dir")

            caps = adapter_class.discover(config_dir=config_dir)
            agent = store.register_agent(
                existing.name, adapter, prov.id, version=caps.version, capabilities=caps.as_dict()
            )
            store.conn.commit()
            return {
                "ok": True,
                "agent": agent.model_dump(),
                "provider": prov.model_dump(),
                "capabilities": caps.as_dict(),
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AdapterError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/agents/{agent_name}/enabled")
    def set_agent_enabled(agent_name: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Take an agent in or out of rotation. Disabled agents are skipped by the scheduler."""
        store = opened()
        try:
            agent = store.set_agent_enabled(agent_name, bool(body.get("enabled", True)))
            return {"ok": True, "agent": agent.model_dump()}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.delete("/api/agents/{agent_name}")
    def delete_agent(agent_name: str) -> dict[str, Any]:
        """Remove a registration that has no run history.

        409 means "has run history, use Disable" - not a generic conflict, so
        the frontend can tell them apart via ApiError.conflict without parsing
        text. `enabled` is never consulted: a disabled agent with runs is just
        as undeletable as an enabled one, and vice versa.
        """
        store = opened()
        try:
            store.delete_agent(agent_name)
            return {"ok": True, "deleted": True, "name": agent_name}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except AgentHasRunHistory as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/breaker/reset")
    def breaker_reset(name: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """Acknowledge a halt and let scheduling resume.

        Restarts the streak; it does not delete a run, relabel one, or move the
        threshold. Raising the threshold to escape a trip is switching the safety
        limit off, and is the wrong repair - so it is not what this does.
        """
        store = opened()
        try:
            project = resolve(store, name)
            cleared = reset_breaker(store, project.id, by=str(body.get("by") or "dashboard"))
            return {"ok": True, "cleared": cleared, "budget": budget_status(store, project.id)}
        finally:
            store.close()

    # -----------------------------------------------------------------------
    # Context: what the requester attached
    # -----------------------------------------------------------------------

    @app.get("/api/projects/{name}/browse")
    def browse_repo(name: str, path: str = "") -> dict[str, Any]:
        """One directory of the project repository, for the context picker.

        A picker exists so nobody has to type a path from memory and find out it
        was wrong when the run produces nothing.
        """
        store = opened()
        try:
            project = resolve(store, name)
            return context_mod.browse(project, path)
        except context_mod.ContextError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/context/resolve")
    def resolve_context(name: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Judge paths without attaching them, so the composer can show validity."""
        paths = body.get("paths") or []
        if not isinstance(paths, list):
            raise HTTPException(status_code=422, detail="paths must be a list")
        store = opened()
        try:
            project = resolve(store, name)
            out = []
            for raw in paths:
                try:
                    out.append(context_mod.resolve(project, str(raw)).as_dict())
                except context_mod.ContextError as exc:
                    out.append(
                        {
                            "path": str(raw), "display": str(raw), "kind": "FILE",
                            "exists": False, "valid": False, "inside_repo": False,
                            "size_bytes": None, "reason": str(exc),
                        }
                    )
            return {"items": out}
        finally:
            store.close()

    @app.get("/api/projects/{name}/tasks/{ref}/context")
    def get_task_context(name: str, ref: str) -> dict[str, Any]:
        """What is attached, re-checked against the repository as it is now."""
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            return {"context": context_mod.describe(store, project, task)}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/tasks/{ref}/feed")
    def get_task_feed(name: str, ref: str) -> dict[str, Any]:
        """This task's own story, in the order it happened, across every attempt.

        The same rows `pegasus task events` prints, which the dashboard could not
        reach: Activity is project-wide and the attempts table is a summary, so
        *what the agent actually did* - the commands, the edits, the reasoning it
        recorded - had no task-scoped surface at all.

        Read-only, and it narrates nothing: the payloads go out as they were
        written and the browser turns them into sentences, the same split every
        other screen uses. Two kinds are dropped rather than shown:

          * TOKEN_USAGE and HEARTBEAT fire continuously and carry no narrative -
            a run's totals are already on the run row, and interleaving hundreds
            of them would bury the six lines that say what happened;
          * FILE_READ, for the same reason. What was *changed* is the story; what
            was looked at is not, and the diff answers it better.

        PROMPT_SENT keeps its place in the order but not its text: the execution
        prompt has one canonical, readable home already, and a second copy here
        would be a second source of truth for what the agent was told.
        """
        noisy = {
            EventKind.TOKEN_USAGE.value,
            EventKind.HEARTBEAT.value,
            EventKind.FILE_READ.value,
        }
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            agent_names = {a.id: a.name for a in store.list_agents()}
            items: list[dict[str, Any]] = []
            for run in store.list_runs(task.id):
                for event in store.list_events(run.id):
                    if event.kind in noisy:
                        continue
                    payload = dict(event.payload)
                    if event.kind == EventKind.PROMPT_SENT.value:
                        # Length is honest and useful; the text lives in /prompt.
                        payload = {"chars": len(str(payload.get("summary") or ""))}
                    items.append(
                        {
                            "run_id": run.id,
                            "attempt": run.attempt,
                            "agent": agent_names.get(run.agent_id),
                            "seq": event.seq,
                            "ts": event.ts,
                            "kind": event.kind,
                            "payload": payload,
                        }
                    )
            return {
                "objective": task.objective or task.title,
                "created_at": task.created_at,
                "items": items,
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/tasks/{ref}/context")
    def add_task_context(name: str, ref: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Attach paths to an existing task, declaring read scope for the in-repo ones."""
        paths = body.get("paths") or []
        if not isinstance(paths, list) or not paths:
            raise HTTPException(status_code=422, detail="paths must be a non-empty list")
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            context_mod.attach(store, project, task, [str(p) for p in paths], require_valid=True)
            store.conn.commit()
            return task_detail(store, project, ref)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except context_mod.ContextError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    @app.delete("/api/projects/{name}/tasks/{ref}/context")
    def remove_task_context(name: str, ref: str, path: str) -> dict[str, Any]:
        """Detach one item, and the read scope it implied."""
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            if not context_mod.detach(store, project, task, path):
                raise HTTPException(status_code=404, detail=f"{path!r} is not attached to {ref}")
            store.conn.commit()
            return task_detail(store, project, ref)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/tasks/{ref}/scope")
    def add_task_scope(name: str, ref: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Add a file scope glob (e.g. 'src/**' or '**') to a task."""
        glob = body.get("glob") or body.get("path_glob")
        if not glob or not isinstance(glob, str):
            raise HTTPException(status_code=422, detail="glob must be a non-empty string")
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            tf = store.add_scope(task.id, glob.strip(), ScopeMode.WRITE)
            return {"ok": True, "scope": tf.model_dump()}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    # -----------------------------------------------------------------------
    # What was sent, and what changed
    # -----------------------------------------------------------------------

    @app.get("/api/projects/{name}/tasks/{ref}/prompt")
    def task_prompt(name: str, ref: str) -> dict[str, Any]:
        """The execution instructions, rendered by the same code that sends them.

        Server-rendered on purpose. A preview assembled in the browser would be a
        second implementation of the context packet, and the first time the two
        drifted the screen would be answering "what did I send?" with something
        nobody sent.
        """
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            return prompt_mod.preview_task_prompt(store, project, task)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/tasks/{ref}/diff")
    def task_diff(name: str, ref: str, path: str | None = None) -> dict[str, Any]:
        """What this task actually changed, base commit to branch head.

        Read from the project repository rather than the worktree: the worktree is
        reclaimed on a retention schedule and the branch is not, so this keeps
        answering after the scratch directory is gone.
        """
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            repo = Path(project.repo_path)
            if not task.branch or not task.base_commit:
                return {
                    "available": False,
                    "reason": "this task has no branch yet, so nothing has changed",
                    "files": [], "text": "", "base": task.base_commit, "head": task.branch,
                }
            if not gitutil.branch_exists(repo, task.branch):
                return {
                    "available": False,
                    "reason": f"the branch {task.branch} no longer exists in the repository",
                    "files": [], "text": "", "base": task.base_commit, "head": task.branch,
                }
            summary = gitutil.diff_summary(repo, task.base_commit, task.branch)
            text = gitutil.diff_text(
                repo, task.base_commit, task.branch, paths=(path,) if path else ()
            )
            scope = store.list_scope(task.id)
            writable = [s_.path_glob for s_ in scope if s_.mode is ScopeMode.WRITE]
            return {
                "available": True,
                "reason": "",
                "base": task.base_commit,
                "head": task.branch,
                "files": [
                    {
                        "path": change.path,
                        "change": change.change,
                        "insertions": change.insertions,
                        "deletions": change.deletions,
                        "in_scope": _in_any_scope(store, project, task, change.path),
                    }
                    for change in summary.files
                ],
                "insertions": summary.insertions,
                "deletions": summary.deletions,
                "churn": summary.churn,
                "write_scope": writable,
                "text": text,
                "path": path,
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except gitutil.GitError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    # -----------------------------------------------------------------------
    # Conversation (schema v5)
    #
    # The chat surface. Same rule as the rest of this file: no logic lives here.
    # Every route composes what the store returns, or delegates to
    # `ConversationEngine` - the same path the CLI uses - so the dashboard cannot
    # produce a conversation by a route the rest of the system does not know
    # about.
    # -----------------------------------------------------------------------

    @app.get("/api/usage/plan")
    def plan_usage(refresh: bool = False, provider: str = "claude_code") -> dict[str, Any]:
        """A CLI provider's *plan* consumption: the account, across every session.

        The percentage is always the CLI's own - `claude --print /usage` or
        `agy --print /usage` - which is free (a local command: zero tokens, zero
        turns, zero cost) and uses that CLI's session rather than anything this
        process holds.

        One endpoint for both because they answer the same question and feed the
        same panel. The alternative was a second route and a second response
        shape, which is how two panels end up disagreeing about what a window
        is. Each provider's quota is read independently, so a Gemini panel is
        unaffected by Claude having none and vice versa.

        Installation-wide, like `/api/models` - a subscription belongs to the
        machine, not to one repository. Deliberately separate from a thread's
        own telemetry: one is what the account has spent against its limits, the
        other is what one conversation cost, and a panel that blends them makes
        each look like the other.

        `refresh=true` bypasses the report cache; each CLI call costs seconds,
        so every other read is served from the cached answer.
        """
        from . import accounts

        tier = tiers.current.get()
        # The same seal a turn meets: the account this tier would answer as,
        # or nothing. Without it a Work screen with no Work account read the
        # machine's shared ~/.claude login - somebody else's usage entirely.
        try:
            account = accounts.account_for_turn(provider, tier)
        except TierRefused as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        def claude_reader(**kwargs: Any) -> Any:
            # That account's own login folder - its transcripts, its plan and
            # its `/usage` - never ~/.claude. Per-chat account panels may follow.
            return claudeusage.read_plan_usage(account=account, **kwargs)

        readers = {
            "claude_code": claude_reader,
            "gemini_cli": geminiusage.read_plan_usage,
        }
        reader = readers.get(provider)
        if reader is None:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"no plan usage for provider {provider!r}; "
                    f"known: {', '.join(sorted(readers))}"
                ),
            )
        # Read through the cache, which serves the last known figures at once
        # and refreshes behind them. Running the CLI on the request costs 2.5s
        # for Claude and 8.5s for Antigravity, which the panel spent as a
        # skeleton every time somebody opened it.
        cache = _usage_cache(provider, account.key if account else "", tier)
        payload, refreshing = cache.read(reader, force=refresh)
        return {**payload, "refreshing": refreshing}

    @app.get("/api/models")
    def models() -> list[dict[str, Any]]:
        """The model registry, with availability resolved.

        Project-independent: a model is a property of this installation, not of a
        repository. The UI reads this rather than carrying a hardcoded list, so
        adding a model is a row and never a frontend release.
        """
        store = opened()
        try:
            registry_mod.sync_builtin_models(store)
            rows = [o.as_dict() for o in registry_mod.options(store, enabled_only=True)]
            # The version a Claude Code alias last resolved to, as the CLI
            # reported it. Absent until that alias has answered once.
            versions = modelversions.read()
            for row in rows:
                caps = row.get("capabilities") or {}
                pinned = modelversions.parse(caps.get("model"))
                if row["provider"] == "claude_code" and pinned:
                    row["version"] = pinned[1]  # an exact id says its own version
                elif row["provider"] == "claude_code" and caps.get("alias") in versions:
                    row["version"] = versions[caps["alias"]]
            return rows
        finally:
            store.close()

    def _thread_dict(store: Store, thread: Thread) -> dict[str, Any]:
        return {
            **thread.model_dump(mode="json"),
            "usage": store.thread_usage(thread.id),
        }

    @app.get("/api/projects/{name}/memory")
    def memory(name: str, q: str = "", limit: int = 100) -> dict[str, Any]:
        """Durable project knowledge (§12), read-only.

        Read-only for the same reason the Logs surface is: memory is written by
        *verified tasks*, never by hand and never mid-run. A "add a fact" button
        here would be a second writer with none of `harvest`'s guarantees, and a
        confident wrong entry poisons every future context packet.

        Revoked entries are returned alongside live ones rather than hidden. A
        belief that turned out to be wrong is itself a fact, and seeing what was
        invalidated - and why - is how somebody judges whether the layer is
        working.
        """
        store = opened()
        try:
            project = resolve(store, name)
            rows = (
                memory_mod.search(store, project, q, limit=limit)
                if q.strip()
                else store.list_memory(project.id, include_invalidated=True, limit=limit)
            )
            # Contradictions are surfaced, never adjudicated (§12.2): which of
            # two disagreeing facts is true is not something a term overlap can
            # decide. Reported as pairs, lowest id first so a pair appears once.
            seen: set[tuple[int, int]] = set()
            conflicts: list[dict[str, Any]] = []
            for entry in rows:
                if not entry.is_live:
                    continue
                for other in memory_mod.contradictions(
                    store, project, entry.statement, entry.kind
                ):
                    if other.id == entry.id:
                        continue
                    pair = (min(entry.id, other.id), max(entry.id, other.id))
                    if pair in seen:
                        continue
                    seen.add(pair)
                    conflicts.append(
                        {
                            "left": entry.model_dump(mode="json"),
                            "right": other.model_dump(mode="json"),
                        }
                    )
            return {
                "entries": [m.model_dump(mode="json") for m in rows],
                "live": sum(1 for m in rows if m.is_live),
                "revoked": sum(1 for m in rows if not m.is_live),
                "conflicts": conflicts,
                # Suggestions a conversation made. Listed separately rather than
                # mixed in, because they are not facts yet and a screen that
                # blurred the two would make the confirmation step meaningless.
                "proposals": [
                    m.model_dump(mode="json") for m in store.list_proposals(project.id)
                ],
            }
        finally:
            store.close()

    @app.post("/api/projects/{name}/memory/{memory_id}/confirm")
    def confirm_memory(
        name: str, memory_id: int, body: dict[str, Any] = Body(default={})
    ) -> dict[str, Any]:
        """A person agrees a proposal is true.

        This is the *only* way something a conversation suggested becomes
        retrievable. §12.2 forbids an agent writing unverified facts about its
        own work; it does not forbid a person stating something durable in a
        chat. The confirmation is what tells those two apart, and it carries a
        name for the same reason a scope grant does.
        """
        store = opened()
        try:
            resolve(store, name)
            entry = store.confirm_memory(memory_id, by=str(body.get("by") or "dashboard"))
            return entry.model_dump(mode="json")
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.delete("/api/projects/{name}/memory/{memory_id}")
    def discard_proposal(name: str, memory_id: int) -> dict[str, Any]:
        """Throw away a proposal nobody agreed with.

        The only deletion in this layer, and not an exception to "nothing is
        ever deleted": that rule protects what the project *believed*, and a
        proposal was never believed. A confirmed memory is still only ever
        invalidated.
        """
        store = opened()
        try:
            resolve(store, name)
            return {"discarded": store.discard_proposal(memory_id)}
        finally:
            store.close()

    @app.get("/api/projects/{name}/threads")
    def list_threads(name: str, archived: bool = False) -> list[dict[str, Any]]:
        store = opened()
        try:
            project = resolve(store, name)
            return [
                _thread_dict(store, t)
                for t in store.list_threads(project.id, include_archived=archived)
            ]
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads")
    def create_thread(name: str, body: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        store = opened()
        try:
            project = resolve(store, name)
            registry_mod.sync_builtin_models(store)
            engine = ConversationEngine(store, project)
            thread = engine.start(
                title=str(body.get("title") or ""),
                model_key=body.get("model_key") or None,
            )
            return _thread_dict(store, thread)
        except ConversationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/threads/{ref}")
    def thread_detail(name: str, ref: str) -> dict[str, Any]:
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            return {
                "thread": _thread_dict(store, thread),
                "messages": [
                    message_view(m, project.repo_path) for m in store.list_messages(thread.id)
                ],
                "context": [
                    c.model_dump(mode="json")
                    for c in store.list_thread_context(thread.id)
                ],
                # Work that came out of this conversation - spawned or adopted -
                # so the chat can say where it went without a second request.
                "tasks": [
                    {"ref": t.ref, "title": t.title, "state": t.state.value}
                    for t in store.tasks_for_thread(thread.id)
                ],
                # The coach reviews behind sent messages, for the transcript's
                # "Refined by Gemini" marker. Unsent ones are nobody's business here.
                "coach_reviews": [
                    coach_mod.view(r)
                    for r in store.prompt_reviews_for_thread(thread.id)
                    if r.get("message_id") is not None
                ],
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    # ---- the Gemini prompt coach (plan phase 4) ---------------------------

    @app.get("/api/projects/{name}/threads/{ref}/coach")
    def coach_status(name: str, ref: str) -> dict[str, Any]:
        """Whether the coach can review a draft in this chat, and why not."""
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            return {**coach_mod.availability(store, project, thread).as_dict(), "chat": thread.coach}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}/coach")
    async def coach_review(name: str, ref: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Review a draft. Never fails a send: every problem comes back as a
        status the composer reads as "send it as written".

        `status` is `unavailable` (with `reason`), `not_needed` (the automatic
        pre-filter judged it clear - no Gemini call, no row) or `reviewed` (with
        `review`, whose verdict may be `timed_out` or `error`).
        """
        draft = str(body.get("draft") or "").strip()
        trigger = str(body.get("trigger") or "manual")
        if trigger not in coach_mod.TRIGGERS:
            raise HTTPException(status_code=422, detail="trigger must be auto or manual")
        if not draft:
            raise HTTPException(status_code=422, detail="draft is empty")
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            avail = coach_mod.availability(store, project, thread)
            if not avail.available:
                return {"status": "unavailable", "reason": avail.reason}
            if trigger == "auto":
                if not avail.auto:
                    return {"status": "not_needed", "reasons": ["automatic coach is off"]}
                ongoing = bool(store.list_messages(thread.id))
                check = coach_mod.prefilter(draft, ongoing=ongoing, files=coach_mod.file_list(project))
                if not check.weak:
                    return {"status": "not_needed", "reasons": check.reasons}
            timeout = (
                float(store.get_setting("prompt_coach_timeout", coach_mod.DEFAULT_AUTO_TIMEOUT) or coach_mod.DEFAULT_AUTO_TIMEOUT)
                if trigger == "auto"
                else coach_mod.MANUAL_TIMEOUT
            )
            job = coach_mod.plan(store, project, thread, draft, account_key=avail.account_key or "", timeout=timeout)
            review = store.create_prompt_review(
                thread.id,
                tier=project.tier,
                trigger=trigger,
                original=draft,
                account_key=avail.account_key,
                coach_model=job.model or None,
            )
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

        # The connection is closed while Gemini thinks: a review can take the
        # whole budget, and holding the database for it would serve nobody.
        verdict = await asyncio.to_thread(coach_mod.run, job)
        own = opened()
        try:
            current = own.prompt_review(review["id"])
            fields: dict[str, Any] = {
                "verdict": verdict.verdict,
                "score": verdict.score,
                "issues": verdict.issues,
                "questions": verdict.questions,
                "latency_ms": verdict.latency_ms,
                "input_tokens": verdict.input_tokens,
                "output_tokens": verdict.output_tokens,
                "error": verdict.error,
            }
            # The person may have pressed "Send as written" while Gemini thought;
            # what they decided stands.
            if current.get("outcome") is None and verdict.verdict == "timed_out":
                fields["outcome"] = "timed_out"
            saved = own.update_prompt_review(review["id"], **fields)
            if verdict.verdict in ("error", "timed_out"):
                apilog.warning("coach.review_failed", (verdict.error or verdict.verdict)[:200], verdict=verdict.verdict)
            return {"status": "reviewed", "review": coach_mod.view(saved)}
        finally:
            own.close()

    @app.post("/api/projects/{name}/threads/{ref}/coach/{review_id}/finalize")
    def coach_finalize(name: str, ref: str, review_id: int, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """The refined prompt for these answers. Deterministic - no model call."""
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            review = store.prompt_review(review_id)
            if review["thread_id"] != thread.id:
                raise NotFound(f"no prompt review {review_id} in {ref}")
            answers = coach_mod.clean_answers(review["questions"], body.get("answers"))
            final = coach_mod.finalize(review["original"], review["questions"], answers)
            saved = store.update_prompt_review(review_id, answers=answers, final=final)
            return {"final": final, "review": coach_mod.view(saved)}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}/model")
    def select_model(name: str, ref: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Change the model for the next turn. The conversation is untouched.

        Reports whether the switch costs a cold prompt cache, because it does and
        the UI should be able to say so rather than leaving it to the bill.
        """
        key = body.get("model_key")
        if not key or not isinstance(key, str):
            raise HTTPException(status_code=422, detail="model_key is required")
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            engine = ConversationEngine(store, project)
            cold_cache = engine.switches_cache(thread, key)
            updated = engine.select_model(thread, key)
            return {**_thread_dict(store, updated), "cold_cache": cold_cache}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ConversationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    # ---- automatic fallback on a usage limit (plan phase 7) ---------------

    @app.get("/api/projects/{name}/threads/{ref}/fallback")
    def get_fallback(name: str, ref: str) -> dict[str, Any]:
        """This chat's fallback: on or off, why it cannot be on (Work), and
        which model each direction would continue on."""
        from . import fallback as fallback_mod

        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            return fallback_mod.view(store, project, thread)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}/fallback")
    def set_fallback(name: str, ref: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Turn fallback on or off for this chat (`on`: bool) and choose its own
        model (`fallback_model`: a Claude Code or Gemini CLI model key, or null
        to follow the setting). Refused where it cannot work (Work projects)."""
        from . import fallback as fallback_mod

        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            on = bool(body.get("on")) if "on" in body else thread.fallback == "on"
            model_key = body.get("fallback_model", thread.fallback_model) or None
            if on:
                allowed = fallback_mod.availability(project)
                if not allowed.available:
                    raise HTTPException(status_code=422, detail=allowed.reason)
            if model_key is not None:
                model = store.find_model(str(model_key))
                if (
                    model is None
                    or not model.enabled
                    or fallback_mod.provider_of(store, model) not in fallback_mod.OTHER
                ):
                    raise HTTPException(
                        status_code=422,
                        detail=f"{model_key!r} is not an enabled Claude Code or Gemini model",
                    )
            updated = store.set_thread_fallback(thread.id, "on" if on else "", model_key)
            return fallback_mod.view(store, project, updated)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    # ---- permission modes and held calls (plan phase 6) -------------------

    @app.post("/api/projects/{name}/threads/{ref}/mode")
    def set_permission_mode(name: str, ref: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Set how this chat's edits are decided: `ask`, `auto` or `plan`.

        Takes effect on the next tool call for the hook (it reads the mode per
        call) and on the next turn for Claude Code's own mode, which is fixed
        per process: the runtime restarts it and resumes the native session.
        """
        from . import permissions as permissions_mod

        mode = str(body.get("mode") or "")
        if mode not in permissions_mod.MODES:
            raise HTTPException(status_code=422, detail=f"mode must be one of {', '.join(permissions_mod.MODES)}")
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            return _thread_dict(store, store.set_thread_permission_mode(thread.id, mode))
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/threads/{ref}/permissions")
    def pending_permissions(name: str, ref: str) -> dict[str, Any]:
        """Tool calls in this chat waiting for the person's answer."""
        from . import permissions as permissions_mod

        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            return {
                "pending": [
                    permissions_mod.view(r) for r in store.list_permission_requests(thread.id)
                ]
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}/permissions/{request_id}")
    def answer_permission(
        name: str, ref: str, request_id: int, body: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        """Answer a held call: `decision` is `once`, `path` (grant the suggested
        path for this chat, then allow) or `deny`. The first answer wins; a
        request already settled is returned unchanged."""
        from . import permissions as permissions_mod

        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            row = permissions_mod.answer(
                store, thread, request_id, str(body.get("decision") or ""), "you, in the chat"
            )
            return permissions_mod.view(row)
        except (NotFound, LookupError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}/account")
    def select_account(name: str, ref: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Choose which of this tier's Claude accounts answers the chat from the
        next turn (`account_key`, or null for the tier's default).

        A person's choice, made here and nowhere else - nothing switches
        accounts on its own. Reports `catch_up`: whether the next turn starts a
        fresh session on that login and re-sends the conversation, which costs
        more, so the UI can say so before it happens.
        """
        key = body.get("account_key")
        if key is not None and not isinstance(key, str):
            raise HTTPException(status_code=422, detail="account_key must be a string or null")
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            engine = ConversationEngine(store, project)
            updated = engine.select_account(thread, key or None)
            from . import accounts

            try:
                chosen = accounts.account_for_turn("claude_code", project.tier, updated.account_key)
            except TierRefused:
                chosen = None
            catch_up = bool(
                chosen is not None
                and store.list_messages(thread.id)
                and engine.starts_fresh_on(updated, "claude_code", chosen.key)
            )
            return {
                **_thread_dict(store, updated),
                "account": chosen.as_dict() if chosen else None,
                "catch_up": catch_up,
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ConversationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}")
    def update_thread(name: str, ref: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Rename, archive, pin, or switch the automatic coach. Only the fields
        present are written."""
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            if "coach" in body:
                coach = body.get("coach") or ""
                if coach not in ("", "off"):
                    raise HTTPException(status_code=422, detail="coach must be '' or 'off'")
                thread = store.set_thread_coach(thread.id, coach)
                if set(body) == {"coach"}:
                    return _thread_dict(store, thread)
            updated = store.update_thread(
                thread.id,
                title=body.get("title"),
                archived=body.get("archived"),
                pinned=body.get("pinned"),
                # A name typed by a person outranks every automatic one.
                title_source="user" if body.get("title") else None,
            )
            return _thread_dict(store, updated)
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.delete("/api/projects/{name}/threads/{ref}")
    def delete_thread(name: str, ref: str) -> dict[str, Any]:
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            return {"deleted": store.delete_thread(thread.id)}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}/fork")
    def fork_thread(name: str, ref: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Edit-and-resend: a new chat with this chat's messages before `before_seq`.

        `before_seq` must be a message the person wrote, so the fork never
        starts in the middle of a turn (a tool call without its result).
        """
        try:
            before = int(body.get("before_seq"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="before_seq is required") from None
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            target = next((m for m in store.list_messages(thread.id) if m.seq == before), None)
            if target is None or target.role is not MessageRole.USER:
                raise HTTPException(status_code=422, detail="a chat can only be edited from a message you wrote")
            return _thread_dict(store, store.fork_thread(thread.id, before))
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/commands")
    def project_commands(name: str) -> list[dict[str, Any]]:
        """The project's own slash commands (`.claude/commands/**/*.md`), read-only."""
        from . import commands as commands_mod

        store = opened()
        try:
            project = resolve(store, name)
        finally:
            store.close()
        return commands_mod.project_commands(project.repo_path)

    # ---- voice input (docs/PLAN-CHAT-PARITY.md §4) -------------------------

    @app.get("/api/voice")
    def voice_status() -> dict[str, Any]:
        """Is local speech-to-text installed and its model on disk. Never downloads."""
        from . import voice

        return voice.status()

    @app.post("/api/voice/download")
    def voice_download() -> dict[str, Any]:
        """Fetch the speech model. The page calls this only after the person
        approved a dialog stating its size; it returns at once and the download
        runs in the background (poll `GET /api/voice`)."""
        from . import voice

        try:
            result = voice.start_download()
        except voice.VoiceError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        apilog.info("voice.download_started", "speech model download started", model=voice.MODEL)
        return result

    @app.post("/api/transcribe")
    async def transcribe(request: Request) -> dict[str, Any]:
        """Audio bytes in, text out, on this machine. The audio is never written
        to disk or logged; only its size and duration are."""
        from . import voice

        audio = await request.body()
        language = request.query_params.get("language") or None
        try:
            result = await asyncio.to_thread(voice.transcribe, audio, language)
        except voice.VoiceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        apilog.info("voice.transcribed", "audio transcribed", bytes=len(audio), seconds=result["duration"])
        return result

    @app.get("/api/chats/empty")
    def empty_chats() -> dict[str, Any]:
        """Chats with no messages, in the active tier - shown before removing any."""
        store = opened()
        try:
            rows = store.empty_threads()
            return {"count": len(rows), "chats": rows}
        finally:
            store.close()

    @app.post("/api/chats/empty/remove")
    def remove_empty_chats() -> dict[str, Any]:
        """Delete the chats `GET /api/chats/empty` lists. Each is re-checked for
        messages at delete time, so a chat that was just used is kept."""
        store = opened()
        try:
            rows = store.empty_threads()
            removed = store.delete_empty_threads(r["id"] for r in rows)
            apilog.info("chats.empty_removed", f"{removed} empty chat(s) removed", count=removed)
            return {"removed": removed}
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}/context")
    def attach_thread_context(
        name: str, ref: str, body: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        """Attach a file, directory or document to the conversation.

        Resolution is `context.resolve`, the same function the task composer
        uses, so what counts as a directory or a document is decided in one
        place for both surfaces.
        """
        raw = body.get("path")
        if not raw or not isinstance(raw, str):
            raise HTTPException(status_code=422, detail="path is required")
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            item = context_mod.resolve(project, raw)
            if not item.valid:
                raise HTTPException(status_code=422, detail=item.reason)
            row = store.add_thread_context(
                thread.id, item.kind, item.path, label=item.display,
                note=str(body.get("note") or ""),
            )
            return row.model_dump(mode="json")
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except context_mod.ContextError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            store.close()

    @app.delete("/api/projects/{name}/threads/{ref}/context")
    def detach_thread_context(name: str, ref: str, path: str) -> dict[str, Any]:
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            return {"detached": store.remove_thread_context(thread.id, path)}
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/threads/{ref}/diff")
    def thread_diff(name: str, ref: str, path: str | None = None) -> dict[str, Any]:
        """What has changed in the working tree this conversation edits.

        A thread has no branch and no base commit - it edits the tree the person
        is looking at (docs/PIVOT-ARCHITECTURE.md §E) - so the comparison is
        HEAD against the tree, which covers staged and unstaged work alike.

        That means the diff is *not* attributable: a change the person made in
        their own editor appears here beside one the model made, and nothing in
        git can tell them apart. `attributable: false` says so, and the UI must
        repeat it rather than captioning this "what the conversation changed".

        `in_scope` is answered by the same `ScopePolicy` the tool gateway
        enforces, so a file the model was allowed to write never reads as a
        violation here.
        """
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            repo = Path(project.repo_path)
            if not repo.exists():
                return {
                    "available": False,
                    "reason": f"the repository at {repo} is not there any more",
                    "files": [], "text": "", "base": None, "head": None,
                    "attributable": False,
                }
            text = gitutil.diff_text(repo, "HEAD", paths=(path,) if path else ())
            rows = store.list_thread_scope(thread.id)
            writable = [r.path_glob for r in rows if r.mode is ScopeMode.WRITE]

            # One listing for this view and for adoption (`adopt.py`), so the
            # files a person reviews here are the files they can adopt. New files
            # come from `status`, never from `--intent-to-add`: that would stage
            # something in somebody's own index as a side effect of *looking*.
            # Artifact dirs are not filtered here - this view shows every
            # uncommitted change in the repository, whoever made it.
            tree = adopt_mod.working_tree_changes(
                repo, adopt_mod.thread_policy(store, thread), untracked_under=path
            )
            untracked = [c.path for c in tree.files if c.untracked]
            files = [
                {
                    "path": change.path,
                    "change": change.change,
                    "orig_path": change.orig_path,
                    "insertions": change.insertions,
                    "deletions": change.deletions,
                    "in_scope": change.in_scope,
                    **({"untracked": True} if change.untracked else {}),
                }
                for change in tree.files
            ]
            # The tier these changes would reach if they became a task, by the
            # rule the review gate applies - so the chat never shows a tier the
            # gate would later disagree with.
            risk = assess_paths(
                RiskTier.LOW, [c.path for c in tree.files], tree.churn
            ).as_dict()
            if untracked:
                listed = "\n".join(f"  {p_}" for p_ in untracked[:50])
                more = "" if len(untracked) <= 50 else f"\n  ... and {len(untracked) - 50} more"
                text = (
                    f"{text}\n\nUntracked files (no diff - git has not seen them yet):\n"
                    f"{listed}{more}\n"
                )

            if not files:
                return {
                    "available": False,
                    "reason": "the working tree is clean - nothing has changed since the last commit",
                    "files": [], "text": "", "base": "HEAD", "head": "working tree",
                    "write_scope": writable,
                    "attributable": False,
                }
            return {
                "available": True,
                "reason": "",
                "base": "HEAD",
                "head": "working tree",
                "files": files,
                "insertions": tree.insertions,
                "deletions": tree.deletions,
                "churn": tree.churn,
                "write_scope": writable,
                "risk": risk,
                "text": text,
                "path": path,
                # Nobody can say which of these edits were the model's.
                "attributable": False,
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except gitutil.GitError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}/checks")
    def thread_checks(name: str, ref: str) -> dict[str, Any]:
        """Run the project's allowlisted checks against the working tree.

        The same `VerificationRunner` the task lifecycle uses and the same
        allowlist the `run_checks` tool invokes - never a command supplied by
        the caller, which is the entire value of this over a terminal.

        A project with nothing configured is told so rather than passing:
        "nothing to check" is not a pass on this surface either.

        Judged the way a task is (section 11.6): against a baseline, so a check
        that was already red before this conversation touched anything is
        reported as still failing rather than blamed on it, and a failure is
        confirmed by repeating it before it counts. With no baseline recorded
        the only defensible bar is all-green, and the answer says that is the
        bar it used.
        """
        store = opened()
        try:
            project = resolve(store, name)
            store.thread_by_ref(project.id, ref)
            runner = VerificationRunner(store, project)
            if not runner.commands():
                return {
                    "ran": False,
                    "reason": (
                        "This project has no verification commands configured, so "
                        "there is nothing to run. Add them in Settings."
                    ),
                    "checks": [],
                    "seconds": 0.0,
                    "passed": False,
                }
            repo = Path(project.repo_path)
            run = runner.run_checks(repo, confirm_retries=DEFAULT_CONFIRM_RETRIES)
            head = gitutil.head_sha(repo)
            exact = bool(head) and store.has_baseline(project.id, head)
            baseline = (
                store.baseline_for_commit(project.id, head)
                if exact
                else store.latest_baseline(project.id)
            )
            if baseline is not None:
                split = baseline.classify(run.failing)
                passed = not split["newly_failing"]
                reason = "" if exact else (
                    f"Compared with the baseline recorded at {baseline.commit_sha[:12]}, "
                    "not at HEAD: a failure that began between the two reads as new."
                )
            else:
                split = {
                    "newly_failing": run.failing,
                    "still_failing": [],
                    "newly_passing": [],
                }
                passed = run.all_passed
                reason = (
                    "No baseline is recorded, so this is judged against all-green: a "
                    "check that was already failing reads as new. Record a baseline "
                    "in Settings."
                )
            return {
                "ran": True,
                "reason": reason,
                "passed": passed,
                "compared": baseline is not None,
                "baseline_commit": baseline.commit_sha if baseline else None,
                "baseline_exact": exact,
                "newly_failing": split["newly_failing"],
                "still_failing": split["still_failing"],
                "newly_passing": split["newly_passing"],
                "flaky": run.flaky,
                "seconds": run.seconds,
                "checks": [
                    {
                        "kind": str(check.kind.value),
                        "command": check.command,
                        "passed": check.passed,
                        "seconds": check.seconds,
                        "failing": check.failing[:20],
                        "timed_out": check.timed_out,
                        "flaky": check.flaky,
                        "stderr_tail": check.stderr_tail[-800:],
                    }
                    for check in run.checks
                ],
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    # ---- adopting a conversation's changes as a task ----------------------

    def _adopt_preview(name: str, ref: str, selection: list[str] | None) -> dict[str, Any]:
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            return adopt_mod.preview(store, project, thread, selection).as_dict()
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/threads/{ref}/adopt")
    def adopt_preview(name: str, ref: str) -> dict[str, Any]:
        """What turning this conversation's working-tree changes into a task
        would do, for the default selection (everything inside its grants)."""
        return _adopt_preview(name, ref, None)

    @app.post("/api/projects/{name}/threads/{ref}/adopt/preview")
    def adopt_preview_for(
        name: str, ref: str, body: dict[str, Any] = Body(default={})
    ) -> dict[str, Any]:
        """The same preview for a selection the person has changed.

        Asked of the backend on every change rather than recomputed in the
        browser: whether a selection needs approval is the review gate's rule,
        and a copy of it in the UI is the one that would drift.
        """
        raw = body.get("paths")
        selection = [str(p) for p in raw] if isinstance(raw, list) else None
        return _adopt_preview(name, ref, selection)

    @app.post("/api/projects/{name}/threads/{ref}/adopt")
    def adopt_changes(
        name: str, ref: str, body: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        """Turn selected working-tree changes into a task, then start its gates.

        The task is created, committed and left in VERIFYING here, in the
        request, because the copy has to reflect what the person just reviewed.
        The gates - install, checks, review, integration - take minutes, so they
        run in a detached `pegasus task settle`, exactly as a run is detached.
        """
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            if runtimes.thread_busy(thread_key(thread.id, project.tier)):
                # Mid-turn, the model may be half way through writing a file.
                raise HTTPException(
                    status_code=409,
                    detail="a reply is still being written - wait for it to finish",
                )
            raw = body.get("paths")
            if not isinstance(raw, list):
                raise HTTPException(status_code=400, detail="paths must be a list")
            picks: list[adopt_mod.Pick] = []
            for item in raw:
                if isinstance(item, dict) and item.get("path"):
                    picks.append(
                        adopt_mod.Pick(
                            path=str(item["path"]),
                            fingerprint=item.get("fingerprint"),
                            checked="fingerprint" in item,
                        )
                    )
                elif isinstance(item, str) and item:
                    picks.append(adopt_mod.Pick(path=item))
            adopted = adopt_mod.adopt(
                store,
                project,
                thread,
                title=str(body.get("title") or ""),
                picks=picks,
                objective=str(body.get("objective") or ""),
                by=str(body.get("by") or "dashboard"),
                expected_head=body.get("head") or None,
            )
            spawned = execution.spawn_settle(store, project, adopted.task)
            return {
                "ref": adopted.task.ref,
                "state": store.get_task_by_id(adopted.task.id).state.value,
                "commit": adopted.commit,
                "files": adopted.files,
                "widened": adopted.widened,
                "riders": adopted.riders,
                "settle": {
                    "started": spawned.started,
                    "reason": spawned.reason,
                    "pid": spawned.pid,
                },
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except adopt_mod.AdoptError as exc:
            detail: dict[str, Any] | str = str(exc)
            if exc.task_ref:
                detail = {"message": str(exc), "task_ref": exc.task_ref}
            raise HTTPException(status_code=exc.status, detail=detail) from exc
        except gitutil.GitError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/tasks/{ref}/settle")
    def settle_task(name: str, ref: str) -> dict[str, Any]:
        """Start (or retry) the gates for work already on the task's branch.

        The retry for an adoption whose settle process failed to start or died,
        and for a task that stopped at NO_CHECKS before checks were configured.
        """
        store = opened()
        try:
            project = resolve(store, name)
            task = store.get_task(project.id, ref)
            refusal = TaskPipeline(store, project).settle_refusal(task)
            if refusal:
                raise HTTPException(status_code=409, detail=refusal)
            spawned = execution.spawn_settle(store, project, task)
            if not spawned.started:
                raise HTTPException(status_code=409, detail=spawned.reason)
            return {
                "ok": True,
                "ref": task.ref,
                "state": store.get_task_by_id(task.id).state.value,
                "status": "settling",
                "pid": spawned.pid,
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.get("/api/projects/{name}/threads/{ref}/scope")
    def thread_scope(name: str, ref: str) -> dict[str, Any]:
        """What this conversation may write.

        Exposed because a boundary nobody can see is one nobody can check. The
        person granting it is the person who has to be able to read it back.
        """
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            rows = store.list_thread_scope(thread.id)
            return {
                "write": [r.model_dump(mode="json") for r in rows if r.mode is ScopeMode.WRITE],
                "shell_policy": str(store.get_setting("shell_policy", "guarded")),
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.post("/api/projects/{name}/threads/{ref}/scope")
    def grant_thread_scope(
        name: str, ref: str, body: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        """Widen what this conversation may write.

        Deliberately not the same call as attaching context: showing a model a
        file and letting it change that file are different acts, and one
        endpoint for both would make "@ Context" quietly mean "and you may edit
        this".
        """
        glob = body.get("path_glob")
        if not glob or not isinstance(glob, str):
            raise HTTPException(status_code=422, detail="path_glob is required")
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            row = store.grant_thread_scope(
                thread.id,
                glob,
                ScopeMode.WRITE,
                granted_by=str(body.get("granted_by") or "dashboard"),
            )
            return row.model_dump(mode="json")
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.delete("/api/projects/{name}/threads/{ref}/scope")
    def revoke_thread_scope(name: str, ref: str, path_glob: str) -> dict[str, Any]:
        store = opened()
        try:
            project = resolve(store, name)
            thread = store.thread_by_ref(project.id, ref)
            return {
                "revoked": store.revoke_thread_scope(thread.id, path_glob, ScopeMode.WRITE)
            }
        except NotFound as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            store.close()

    @app.websocket("/api/ws/threads/{name}/{ref}")
    async def converse(websocket: WebSocket, name: str, ref: str) -> None:
        """One conversation's live turn.

        A second socket rather than a second architecture. The project socket
        tails the *durable* event log by row id and is right for work happening
        in other processes; a turn's deltas are ephemeral, in this process, and
        belong to one thread - putting them in the `event` table would be the
        "events and logs answer different questions" mistake one layer up.

        What is durable is still the authority: every turn is persisted as it
        completes, so a client that misses deltas has only to re-read the thread.
        That is the same relationship the project socket has with its table.
        """
        await websocket.accept()
        store = opened()
        try:
            project = store.get_project(name)
            thread = store.thread_by_ref(project.id, ref)
        except Exception as exc:
            # 4404: the chat (or project) is gone. A distinct close code tells the
            # page to stop reconnecting - retrying a deleted chat forever is what
            # left the composer on "Connecting..." after a delete.
            gone = isinstance(exc, NotFound)
            await websocket.send_json(
                {"type": "error", "detail": str(exc), "gone": gone, "info": userfacing.explain(str(exc))}
            )
            await websocket.close(code=4404 if gone else 1011)
            store.close()
            return

        from . import permissions as permissions_mod

        engine = ConversationEngine(store, project, runtimes=runtimes)
        # One in-flight turn per socket. Held so a `cancel` message can reach the
        # process a runtime provider started - terminating the turn's coroutine
        # alone would leave the CLI running with nobody reading it.
        running: asyncio.Task | None = None
        # Title calls run after a turn; held so they are not garbage-collected mid-flight.
        titling: set[asyncio.Task] = set()
        cancel = CancelToken()
        stopping = False

        def provider_of(model_key: str | None) -> str | None:
            row = store.conn.execute(
                "SELECT p.name FROM model m JOIN provider p ON p.id = m.provider_id WHERE m.key = ?",
                (model_key or "",),
            ).fetchone()
            return str(row["name"]) if row else None

        def wire(chunk: Any) -> dict[str, Any]:
            """`_wire_chunk`, plus a plain-language reading of any error."""
            event = _wire_chunk(chunk)
            if event.get("type") == "error":
                event["info"] = userfacing.explain(
                    event.get("detail"),
                    provider_of(store.thread(thread.id).model_key),
                    project.repo_path,
                )
            return event

        async def _preflight(model_key: str | None) -> dict[str, Any] | None:
            """Why a turn cannot work right now, explained - or None."""
            if not Path(project.repo_path).is_dir():
                return userfacing.explain("[WinError 267] The directory name is invalid", None, project.repo_path)
            provider = provider_of(model_key)
            from . import accounts

            # The tier seal, before any prompt is built (guardrail 3).
            try:
                account = accounts.account_for_turn(
                    provider, project.tier, store.thread(thread.id).account_key
                )
            except TierRefused as exc:
                return userfacing.explain(str(exc), provider)
            if provider in userfacing.SIGN_IN_PROVIDERS and account is not None:
                # The cache first; a "no" is confirmed fresh before refusing, so
                # somebody who just signed in from a terminal is not turned away.
                if accounts.peek(account.key) is False:
                    fresh = await asyncio.to_thread(accounts.status, account.key, 0)
                    if fresh.signed_in is False:
                        if not fresh.installed:
                            return userfacing.explain("[WinError 2] The system cannot find the file specified", provider)
                        return userfacing.explain("Not logged in", provider, account=account.key)
            return None

        async def runtime_status(chunk: Any) -> None:
            # Lifecycle changes between turns (a prewarm finishing, a crash).
            await websocket.send_json(wire(chunk))

        rkey = thread_key(thread.id, project.tier)
        unsubscribe = runtimes.subscribe(rkey, runtime_status)

        async def warm() -> None:
            try:
                await engine.prewarm(store.thread(thread.id))
            except Exception as exc:  # a failed prewarm only means a cold first turn
                apilog.warning(
                    "RUNTIME_PREWARM_FAILED", str(exc), error_type=type(exc).__name__
                )

        # Claude Code pays its startup at spawn, so it starts as the thread opens
        # rather than when the first message is already waiting on it.
        prewarming = asyncio.create_task(warm())

        async def drive(
            text: str,
            show_thinking: bool,
            effort: str | None,
            images: list[ContentBlock],
            coached: dict[str, Any] | None = None,
        ) -> None:
            # One turn per *thread*, not per socket: a second tab, or a model
            # switch mid-turn, waits for this one rather than interleaving.
            async with runtimes.thread_lock(rkey):
                await turn(text, show_thinking, effort, images, coached)

        def link_review(coached: dict[str, Any] | None, message_id: int, text: str) -> None:
            """Tie the sent message to the coach review behind it. Best effort:
            a review that cannot be recorded must never cost the turn."""
            if not coached:
                # Sent while Gemini was still reading it ("Send as written" during
                # the wait): the page never learned the review's id, so the
                # undecided review of this exact text is the one that was skipped.
                try:
                    row = store.conn.execute(
                        "SELECT id FROM prompt_review WHERE thread_id = ? AND outcome IS NULL "
                        "AND message_id IS NULL AND original = ? ORDER BY id DESC LIMIT 1",
                        (thread.id, text),
                    ).fetchone()
                    if row is not None:
                        store.update_prompt_review(int(row["id"]), message_id=message_id, final=text, outcome="skipped")
                except Exception as exc:
                    apilog.warning("coach.link_failed", str(exc)[:200])
                return
            try:
                review_id = int(coached.get("review_id"))
                outcome = str(coached.get("outcome") or "")
                if outcome not in coach_mod.OUTCOMES:
                    return
                review = store.prompt_review(review_id)
                if review["thread_id"] != thread.id or review.get("message_id") is not None:
                    return
                store.update_prompt_review(review_id, message_id=message_id, final=text, outcome=outcome)
            except Exception as exc:
                apilog.warning("coach.link_failed", str(exc)[:200])

        async def turn(
            text: str,
            show_thinking: bool,
            effort: str | None,
            images: list[ContentBlock],
            coached: dict[str, Any] | None = None,
        ) -> None:
            thread_now = store.thread(thread.id)
            user_message = engine.say(thread_now, text, images)
            link_review(coached, user_message.id, text)
            await websocket.send_json(
                {"type": "message", "message": user_message.model_dump(mode="json")}
            )
            await websocket.send_json({"type": "turn_start"})

            gateway = ToolGateway.for_thread(store, project, thread_now)

            def packet(for_thread: Any) -> str:
                # The §7 context packet, for a conversation. Built per turn because
                # attachments, grants and the working tree all change between them -
                # its *content* is stable enough to stay cacheable, but reading it
                # from a snapshot would describe a repository that no longer exists.
                # A function, because a usage-limit fallback rebuilds it for the
                # model it continues on: the packet differs by model.
                model = store.find_model(for_thread.model_key or "")
                capabilities = model.capabilities if model else {}
                return prompt_mod.build_conversation_prompt(
                    store,
                    project,
                    for_thread,
                    can_write=bool(gateway.policy.write_rules),
                    # A runtime provider is told about the CLI instead of being
                    # offered tool schemas it cannot accept.
                    runtime=bool(capabilities.get("runtime")),
                    enforced=registry_mod.write_boundary(store, model) is not WriteBoundary.ADVISORY,
                    # No shell means no way to list the tree: the packet hands over the paths.
                    shell=registry_mod.shell_available(store, model),
                )

            system = packet(thread_now)
            watcher = asyncio.create_task(watch_permissions(thread_now.id))
            try:
                async for chunk in engine.respond(
                    thread_now,
                    system=system,
                    system_for=packet,
                    # Both come from the composer's own controls. They were
                    # drawn there and wired to nothing, which is the failure
                    # this codebase already names once: a control that changes
                    # nothing teaches somebody not to trust the ones that do.
                    show_thinking=show_thinking,
                    effort=effort,
                    gateway=gateway,
                    cancel=cancel,
                ):
                    await websocket.send_json(wire(chunk))
            except asyncio.CancelledError:
                # Whatever text arrived is already stored: the assistant row is
                # written before the provider is contacted and closed on every
                # ending, so a stopped turn keeps its partial answer.
                await websocket.send_json(
                    {"type": "error", "detail": "Stopped at your request."}
                )
            finally:
                watcher.cancel()
                # A call still held when the turn is over has nobody left to
                # answer for: refused, never left to be allowed later.
                permissions_mod.deny_pending(store, thread_now.id, "stopped")
            await websocket.send_json(
                {
                    "type": "turn_end",
                    "messages": [
                        message_view(m, project.repo_path)
                        for m in store.list_messages(thread_now.id, after_seq=user_message.seq)
                    ],
                    "usage": store.thread_usage(thread_now.id),
                }
            )
            # After the turn, never inside it: a title must not delay or fail an answer.
            job = titles_mod.plan(store, project, store.thread(thread_now.id))
            if job is not None:
                task = asyncio.create_task(name_chat(job, thread_now.id))
                titling.add(task)
                task.add_done_callback(titling.discard)

        async def watch_permissions(thread_id: int) -> None:
            """Show the page each call the hook holds in this turn, and when
            one is settled (answered here, in another tab, or timed out).

            The hook is another process; the database is where it leaves its
            question, so this reads it. Only requests made after the turn began.
            """
            row = store.conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM permission_request WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            floor = int(row[0]) if row else 0
            known: dict[int, str] = {}
            while True:
                try:
                    rows = store.list_permission_requests(
                        thread_id, pending_only=False, after_id=floor
                    )
                    for r in rows:
                        before = known.get(r["id"])
                        if before == r["status"]:
                            continue
                        if before is None and r["status"] == "pending":
                            await websocket.send_json(
                                {"type": "permission", "request": permissions_mod.view(r)}
                            )
                        elif before == "pending":
                            await websocket.send_json(
                                {"type": "permission_settled", "request": permissions_mod.view(r)}
                            )
                        known[r["id"]] = r["status"]
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # never costs the turn
                    apilog.warning("permission.watch_failed", str(exc)[:200])
                await asyncio.sleep(0.3)

        async def name_chat(job: titles_mod.TitleJob, thread_id: int) -> None:
            try:
                title = await asyncio.to_thread(titles_mod.run, job)
                if not title:
                    return
                # Its own connection: the person may have left the chat (closing
                # this socket's) while the model was thinking, and the title
                # should still be saved.
                own = opened()
                try:
                    saved = titles_mod.apply(own, thread_id, title)
                finally:
                    own.close()
                if saved:
                    try:
                        await websocket.send_json({"type": "title", "title": title})
                    except Exception:
                        pass  # the socket is gone; the list re-reads on its next poll
            except Exception as exc:  # best effort: the excerpt title stays
                apilog.warning("chat.title_failed", str(exc)[:200])

        try:
            while True:
                request = await websocket.receive_json()

                if request.get("type") in ("cancel", "pause"):
                    # Stops the runtime's process tree first, then the coroutine
                    # reading it. The other order leaves an orphan.
                    #
                    # Pause and cancel stop the same way - a turn is one
                    # streamed request and there is nothing to keep running.
                    # What differs is what the person is told next: a paused
                    # turn keeps its partial answer and offers to continue,
                    # because "I stopped it to add something" and "I do not
                    # want this" are different intentions and the transcript
                    # should not read the same for both.
                    paused = request.get("type") == "pause"
                    stopping = True
                    # First, so a hook waiting on the person lets go and the
                    # CLI can stop: a held call is refused, never kept.
                    permissions_mod.deny_pending(store, thread.id, "stopped")
                    await cancel.cancel()
                    if running is not None and not running.done():
                        running.cancel()
                    await websocket.send_json(
                        {"type": "stopped", "paused": paused}
                    )
                    continue

                if request.get("type") != "say":
                    continue
                text = str(request.get("text") or "").strip()
                try:
                    images = attachments_mod.validate_images(request.get("images"))
                except attachments_mod.AttachmentError as exc:
                    # Refused whole, before anything is stored: a message that
                    # lost one of its pictures would be answered as if it never had it.
                    await websocket.send_json({"type": "error", "detail": str(exc)})
                    continue
                if not text and not images:
                    continue
                # Per turn, not per thread: asking for a cheap answer to one
                # question and a careful one to the next is the normal case,
                # and storing it on the thread would make the last choice
                # silently govern every later turn.
                show_thinking = bool(request.get("thinking", True))
                raw_effort = request.get("effort")
                effort = str(raw_effort).lower() if raw_effort else None
                # Checked against what *this* model says it takes, falling back
                # to the union only where a model declares nothing. A level one
                # provider understands is not a level all of them do.
                thread_model = store.find_model(store.thread(thread.id).model_key or "")
                allowed = TURN_EFFORTS
                if thread_model is not None:
                    declared = thread_model.capabilities.get("effort_levels")
                    if isinstance(declared, list) and declared:
                        allowed = frozenset(str(x).lower() for x in declared)
                if effort is not None and effort not in allowed:
                    # Refused rather than dropped: a value the provider would
                    # reject is a bug in the caller, and swallowing it means the
                    # turn quietly runs at a level nobody asked for.
                    await websocket.send_json(
                        {"type": "error", "detail": f"unknown effort {effort!r}"}
                    )
                    continue
                if running is not None and not running.done() and stopping:
                    # Stop, then send at once: the stopped turn is still ending.
                    # Waiting for it briefly beats refusing the new message.
                    try:
                        await asyncio.wait_for(asyncio.shield(running), timeout=15)
                    except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                        pass
                if (running is not None and not running.done()) or runtimes.thread_busy(rkey):
                    await websocket.send_json(
                        {"type": "error", "detail": "A turn is already running."}
                    )
                    continue
                # Refused before anything is stored, with what to do about it:
                # the composer keeps the draft until a turn starts, so the person
                # fixes the cause and presses Enter again. Before this the turn
                # ran and failed with "[WinError 267]" or "OAuth session expired".
                blocker = await _preflight(store.thread(thread.id).model_key)
                if blocker is not None:
                    await websocket.send_json({"type": "error", "detail": blocker["technical"], "info": blocker})
                    continue
                stopping = False
                cancel = CancelToken()
                # Started, not awaited. Awaiting it here would block this loop
                # inside the turn, so the `cancel` message sent *during* that
                # turn would not be read until the turn had already finished -
                # which is every cancel that matters.
                coached = request.get("coach") if isinstance(request.get("coach"), dict) else None
                running = asyncio.create_task(drive(text, show_thinking, effort, images, coached))
                continue

        except WebSocketDisconnect:
            pass
        finally:
            # A socket that closed mid-turn must take the turn's runtime with
            # it. Without this a person closing the tab leaves a CLI running,
            # billing, and writing to their repository with nobody watching.
            unsubscribe()
            if not prewarming.done():
                prewarming.cancel()
            if running is not None and not running.done():
                permissions_mod.deny_pending(store, thread.id, "stopped")
                await cancel.cancel()
                running.cancel()
            store.close()

    @app.websocket("/api/ws/{name}")
    async def live(websocket: WebSocket, name: str) -> None:
        """Tail the durable event log.

        Polling a table rather than subscribing to a bus, deliberately: the runs
        being watched happen in other processes, so an in-process bus would show an
        empty screen while agents worked.
        """
        await websocket.accept()
        store = opened()
        try:
            project = store.get_project(name)
        except Exception as exc:
            await websocket.send_json({"type": "error", "detail": str(exc)})
            await websocket.close()
            store.close()
            return

        cursor = 0
        rows = store.recent_events(project.id, limit=25)
        if rows:
            cursor = rows[-1][0].id
        await websocket.send_json(
            {
                "type": "snapshot",
                "overview": overview(store, project),
                "events": [
                    {"event": e.model_dump(mode="json"), "task_ref": ref, "attempt": attempt}
                    for e, ref, attempt in rows
                ],
            }
        )
        try:
            while True:
                await asyncio.sleep(POLL_SECONDS)
                fresh = store.events_since(project.id, cursor)
                if fresh:
                    cursor = fresh[-1][0].id
                    await websocket.send_json(
                        {
                            "type": "events",
                            "events": [
                                {
                                    "event": e.model_dump(mode="json"),
                                    "task_ref": ref,
                                    "attempt": attempt,
                                }
                                for e, ref, attempt in fresh
                            ],
                        }
                    )
                await websocket.send_json(
                    {"type": "tick", "overview": overview(store, project)}
                )
        except WebSocketDisconnect:
            pass
        finally:
            store.close()

    dist = _ui_dist()
    if dist.exists():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

        @app.get("/{full_path:path}")
        def spa(full_path: str) -> Any:
            """Serve the built single-page app, falling back to its index so a
            deep link refreshes rather than 404s.

            `/api/*` is excluded from that fallback. Without this, an endpoint
            the running process does not have - a browser holding a newer
            bundle than the server, which happens every time the UI is rebuilt
            without restarting - returned `index.html` with status 200. The
            frontend saw `response.ok`, tried to parse HTML as JSON, and
            reported a generic failure, so "this route does not exist" arrived
            looking like "the data is broken". A wrong answer that validates is
            worse than an error: it sends whoever is debugging to the wrong
            layer entirely.
            """
            if full_path.startswith("api/"):
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"no API route /{full_path}. If the dashboard was left "
                        "running while the UI was rebuilt, restart it."
                    ),
                )
            candidate = dist / full_path
            if full_path and candidate.is_file():
                return FileResponse(candidate)
            if "assets/" in full_path:
                asset_candidate = dist / "assets" / Path(full_path).name
                if asset_candidate.is_file():
                    return FileResponse(asset_candidate)
            return FileResponse(dist / "index.html")

    return app


def ui_is_built() -> bool:
    return (_ui_dist() / "index.html").exists()


def serve(
    host: str = "127.0.0.1",
    port: int = 8787,
    db_path: Path | str | None = None,
    reload: bool = False,
    *,
    token: str | None = None,
    supervisor_pid: int | None = None,
) -> None:
    """Run the dashboard. Localhost by default: this exposes a project's whole
    state, and `token` is the only thing standing between it and every web page
    open in the same browser (see apiguard.py).

    `supervisor_pid` is for a supervisor such as the desktop shell: when that
    process dies, however it dies, we shut down cleanly instead of running
    forever on a port nobody knows (docs/DESKTOP-PLAN.md, finding 5). See
    `proc.wait_for_process_exit` for why this is neither a stdin watch nor
    "watch my parent".
    """
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover
        raise ApiError(MISSING_FASTAPI) from exc
    if reload:
        # The reload worker builds the app from an import string in another
        # process, so the token travels through the environment it inherits.
        if token:
            os.environ[apiguard.TOKEN_ENV] = token
        # The loop is named explicitly: under reload uvicorn would choose the
        # Windows selector loop, which cannot start the CLI behind a chat turn.
        uvicorn.run(
            "pegasus.api:create_app", host=host, port=port, log_level="info", reload=True, factory=True,
            loop="pegasus.proc:subprocess_loop_factory",
        )
        return

    app = create_app(db_path, token=token, host=host)
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))

    def request_shutdown() -> None:
        # The same flag Ctrl+C sets: uvicorn finishes in-flight requests, runs
        # the shutdown handlers (runtimes.shutdown among them) and returns.
        server.should_exit = True

    app.state.request_shutdown = request_shutdown

    if supervisor_pid:
        from .proc import wait_for_process_exit

        def watch_supervisor() -> None:
            try:
                wait_for_process_exit(supervisor_pid)
            except Exception:  # unable to watch is treated as gone, as documented there
                pass
            request_shutdown()

        threading.Thread(target=watch_supervisor, name="pegasus-supervisor-watch", daemon=True).start()

    server.run()
