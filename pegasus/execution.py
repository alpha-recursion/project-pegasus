"""Where a run's execution actually lives, and what owns its lifetime.

The dashboard used to start agents with FastAPI's `BackgroundTasks`, which runs
them inside the web process. That makes the HTTP server the owner of every
agent's lifetime, and it is wrong in four separate ways:

    the web process restarts     every supervised agent is orphaned mid-edit
    a deploy or reload           the same, on a schedule
    one wedged agent             holds a worker thread the API needs
    two clicks on Run            two runs of one task, racing on one worktree

None of those are hypothetical: a run takes minutes to hours, and a web process
is the shortest-lived thing in the system.

`Scheduler.execute` already had this right - it launches each slot as its own
`pegasus run` subprocess - and the fix here is to make that the *only* way
execution starts, rather than a second implementation the CLI happened to use.
So this module owns one question: **start this task's run as a process that
outlives whoever asked for it, or explain why it must not start.**

Three properties it holds:

**The durable record decides, not the caller.** A task with a live run does not
get a second one, and that is checked against the database rather than against
any in-process bookkeeping - because the competing request usually comes from a
*different* process. Two dashboards, a CLI and a scheduler tick all read the same
rows.

**Nothing is owned by the request.** The child is started detached, in its own
session (POSIX) or with its own console (Windows), so the API can restart
underneath a run without touching it. The run's own supervision loop is what
stops it, and a durable stop request is how anyone asks.

**A launch failure is diagnosable.** The child's stdout and stderr go to a file
named after the task, because a process that dies before it can open the database
cannot record why it died anywhere else. That file is the only unbounded thing
here, and it is on disk rather than in a row.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config, obslog, proc
from .db.store import Store
from .enums import OPEN_RUN_STATES, TaskState
from .models import Project, Run, Task

log = obslog.get_logger("execution")

#: Task states that mean a person deliberately stopped this work. Nothing here
#: may start one, whatever it was asked to do - a paused task that a stray
#: request could restart is not paused.
REFUSES_TO_START: dict[TaskState, str] = {
    TaskState.PAUSED: "is paused; resume it rather than starting a new run",
    TaskState.CANCELLED: "was cancelled",
    TaskState.COMPLETED: "is complete; reopen it first",
    TaskState.SUPERSEDED: "was superseded",
}


class ExecutionError(Exception):
    pass


@dataclass
class Spawned:
    """A launched run, or a refusal that says why."""

    started: bool
    reason: str = ""
    pid: int | None = None
    log_path: Path | None = None
    #: The run already in flight, when that is why this one was refused.
    existing: Run | None = None


def active_run(store: Store, task: Task) -> Run | None:
    """The task's live run, if it has one.

    "Live" is the run's own state, not a heartbeat: a run that stopped beating is
    still a run somebody has to close, and reconciliation is what closes it.
    Starting a second run beside a stale first one would put two agents on one
    worktree, which is the collision worktrees exist to prevent.
    """
    for run in store.live_runs(task.project_id):
        if run.task_id == task.id:
            return run
    return None


def run_log_path(project: Project, task: Task) -> Path:
    """Where a spawned run's raw output goes.

    Per task rather than per run: a run id does not exist until the child has
    started and written its own row, and the file has to be open before that.
    """
    directory = config.home() / "logs" / "runs"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{project.name}-{task.ref}.log"


def spawn_run(
    store: Store,
    project: Project,
    task: Task,
    agent: str | None = None,
    timeout: int | None = None,
    unsafe_no_scope: bool = False,
    resume: bool = False,
) -> Spawned:
    """Start `pegasus run` (or `pegasus continue`) as a detached child process.

    Returns rather than raises on a refusal, because every caller here is an HTTP
    handler that has to turn the answer into a status code rather than a
    traceback.
    """
    task = store.get_task_by_id(task.id)

    refusal = REFUSES_TO_START.get(task.state)
    if refusal:
        log.warning(
            "RUN_SPAWN_REFUSED",
            f"{task.ref} {refusal}",
            task_state=task.state.value,
            project_id=project.id,
            task_ref=task.ref,
        )
        return Spawned(False, f"{task.ref} {refusal}")

    existing = active_run(store, task)
    if existing is not None:
        # The guard that makes double-clicking Run harmless. Checked against the
        # database because the other request is usually in another process.
        reason = (
            f"{task.ref} already has run #{existing.attempt} in flight "
            f"({existing.state.value}); pause it before starting another"
        )
        log.warning(
            "RUN_SPAWN_DUPLICATE",
            reason,
            project_id=project.id,
            task_ref=task.ref,
            run_id=existing.id,
        )
        return Spawned(False, reason, existing=existing)

    command = [
        sys.executable, "-m", "pegasus",
        "continue" if resume else "run",
        task.ref,
        "--project", project.name,
    ]
    if agent:
        command += ["--agent", agent]
    if unsafe_no_scope:
        command.append("--unsafe-no-scope")
    if timeout and not resume:
        command += ["--timeout", str(timeout)]

    spawned = _launch(project, task, command)
    if spawned.started:
        log.info(
            "RUN_SPAWNED",
            f"{task.ref} launched as pid {spawned.pid}",
            project_id=project.id,
            task_ref=task.ref,
            task_id=task.id,
            agent=agent,
            pid=spawned.pid,
            resume=resume,
            log_file=str(spawned.log_path),
        )
    return spawned


def spawn_settle(
    store: Store, project: Project, task: Task, install: bool = True
) -> Spawned:
    """Start `pegasus task settle` as a detached child: the gates, with no agent.

    The same launch as a run, for the same reason: verification and integration
    take minutes, and a web process is the shortest-lived thing in the system.
    Refused for a task a person stopped, and for one already being settled - the
    child re-checks the second under its own lock, so this probe only turns a
    double click into a clear answer instead of a second process that exits.
    """
    from . import locks

    task = store.get_task_by_id(task.id)
    refusal = REFUSES_TO_START.get(task.state)
    if refusal and task.state is not TaskState.COMPLETED:
        return Spawned(False, f"{task.ref} {refusal}")
    if task.state is TaskState.COMPLETED:
        return Spawned(False, f"{task.ref} is complete; there is nothing left to settle")
    if not locks.is_free(locks.settle_lock(project.name, task.ref)):
        return Spawned(False, f"{task.ref} is already being settled")

    command = [
        sys.executable, "-m", "pegasus",
        "task", "settle", task.ref,
        "--project", project.name,
    ]
    if not install:
        command.append("--no-install")
    spawned = _launch(project, task, command)
    if spawned.started:
        log.info(
            "SETTLE_SPAWNED",
            f"{task.ref} settling as pid {spawned.pid}",
            project_id=project.id,
            task_ref=task.ref,
            task_id=task.id,
            pid=spawned.pid,
            log_file=str(spawned.log_path),
        )
    return spawned


def _launch(project: Project, task: Task, command: list[str]) -> Spawned:
    """Start `command` detached, with its output in the task's log file."""
    path = run_log_path(project, task)
    try:
        handle = path.open("ab")
    except OSError as exc:
        return Spawned(False, f"could not open a log for {task.ref}: {exc}")

    try:
        process = proc.popen(
            command,
            cwd=Path(project.repo_path),
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "PEGASUS_LOG_CONSOLE": "0"},
            **_detach_flags(),
        )
    except OSError as exc:
        handle.close()
        log.error(
            "RUN_SPAWN_FAILED", f"could not launch a process for {task.ref}: {exc}",
            project_id=project.id, task_ref=task.ref, error_type=type(exc).__name__,
        )
        return Spawned(False, f"could not launch a process for {task.ref}: {exc}")
    finally:
        # The child holds its own duplicate of the descriptor; ours would
        # otherwise keep the file open for the life of the web process.
        try:
            handle.close()
        except OSError:
            pass
    return Spawned(True, "started", pid=process.pid, log_path=path)


def _detach_flags() -> dict[str, int]:
    """Platform flags that stop the child dying with its parent.

    On POSIX `proc.popen` already sets `start_new_session`, which is what detaches
    it. On Windows a child shares the parent's console by default and receives
    its Ctrl-C and shutdown, so it needs its own process group and no console -
    otherwise stopping the API stops every agent it ever started.
    """
    if not proc.IS_WINDOWS:
        return {}
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
        subprocess, "DETACHED_PROCESS", 0
    )
    return {"creationflags": flags}
