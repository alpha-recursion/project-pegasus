"""Starting and stopping child processes, so that stopping one means stopping all of it.

Every deadline in this system is enforced by killing something: a check that
exceeds `timeout_seconds`, an install command that hangs, an agent that runs past
its wall-clock budget. All three were killing only the process they had a handle
on, which is not the same as stopping the work:

    pegasus -> cmd.exe / sh -> pytest -> a test's own subprocess

Terminating the shell leaves everything below it running, and because those
grandchildren still hold the inherited stdout pipe, the parent's `communicate()`
keeps blocking until they finish anyway. A one-second timeout on a thirty-second
command therefore took thirty seconds and reported a timeout - the deadline was
recorded, not enforced. "Budgets are enforcement, not tracking" (README section
18.1) was quietly false.

The fix is per-platform, so it lives here once rather than three times:

  * **POSIX** - children are started with `start_new_session=True`, which puts each
    in its own process group, and the group is signalled with `os.killpg`. Without
    the new session the child shares *our* group, and killing it would kill the
    orchestrator too. There is an explicit guard against exactly that.
  * **Windows** - there is no process group to signal, so the tree is walked by
    `taskkill /T`, first as a request and then with `/F`.

Both paths ask before they insist. A process given no chance to exit loses
whatever it had not yet flushed, and for an agent those last events are the ones a
checkpoint most needs.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

IS_WINDOWS = sys.platform == "win32"

#: Seconds between asking a process tree to stop and forcing it. Generous,
#: because the caller asking is usually the orchestrator cutting an agent short
#: and those last flushed events are what a checkpoint most needs.
DEFAULT_GRACE = 10.0

#: The same, for a command that blew its own deadline. Short on purpose: it was
#: already given the time it asked for and ignored it, and on Windows the polite
#: pass is ignored by console applications anyway, so a long grace here is a wait
#: nobody benefits from.
TIMEOUT_GRACE = 2.0

#: Seconds allowed for the tree to disappear after the forced kill. Short: if
#: SIGKILL or `taskkill /F` has not worked, waiting longer will not help, and
#: blocking the orchestrator on it makes one stuck process everyone's problem.
REAP_TIMEOUT = 5.0


@dataclass
class ProcResult:
    """What a finished command did. Shaped like `subprocess.CompletedProcess`,
    plus the two failures callers actually have to tell apart."""

    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    #: Set when the command could not be started at all, rather than failing.
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and self.error is None


def hidden() -> dict[str, Any]:
    """`creationflags` that stop Windows opening a console window for a child.

    The engine runs with no console of its own, so every console program it starts
    (git, claude, agy, taskkill) would otherwise flash a window for as long as it
    runs. Empty elsewhere, so it can always be splatted into `subprocess.run`.
    """
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WINDOWS else {}


def popen(command: Any, **kwargs: Any) -> subprocess.Popen:
    """`subprocess.Popen`, started so that its whole tree can be stopped later.

    On POSIX this means a new session, which is what makes `os.killpg` safe. On
    Windows CREATE_NO_WINDOW avoids flashing console windows, while `taskkill /T`
    walks parent links cleanly for process tree cleanup.
    """
    if not IS_WINDOWS:
        kwargs.setdefault("start_new_session", True)
    else:
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return subprocess.Popen(command, **kwargs)


async def popen_async(command: Any, **kwargs: Any) -> asyncio.subprocess.Process:
    """The asyncio twin of `popen`, started with the same tree guarantees.

    Here rather than in the caller because the rule this module exists to
    enforce - every child is started so that its *whole tree* can be stopped -
    does not stop applying just because the reader is a coroutine. An agent
    streamed into a web socket is exactly the case where an orphaned process
    tree survives longest and is noticed latest.

    Takes a sequence, never a shell string: an async stream reader has no use
    for a shell, and not having one removes the intermediate process that made
    tree-killing necessary in the first place.
    """
    if not IS_WINDOWS:
        kwargs.setdefault("start_new_session", True)
    else:
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    try:
        return await asyncio.create_subprocess_exec(*command, **kwargs)
    except NotImplementedError as exc:
        # Raised with no message, so the chat showed "NotImplementedError:" and
        # nothing to act on. Windows' selector loop cannot spawn a process.
        raise RuntimeError(
            "This event loop cannot start subprocesses (Windows SelectorEventLoop, which "
            "uvicorn uses under --reload). Start the server with "
            "`--loop pegasus.proc:subprocess_loop_factory`, or use `pegasus dashboard --reload`."
        ) from exc


def subprocess_loop_factory() -> asyncio.AbstractEventLoop:
    """An event loop that can start subprocesses, for `uvicorn --loop`.

    uvicorn on Windows picks the selector loop whenever it supervises a reloading
    worker, and that loop raises NotImplementedError from every
    `create_subprocess_exec` - so every CLI-backed conversation turn failed. The
    proactor loop is the Windows one that supports them; elsewhere the default
    loop already does.
    """
    if IS_WINDOWS:
        return asyncio.ProactorEventLoop()
    return asyncio.new_event_loop()


async def terminate_tree_async(
    process: asyncio.subprocess.Process, grace: float = DEFAULT_GRACE
) -> None:
    """Stop an asyncio child and everything it started.

    Mirrors `terminate_tree` and shares its rules: ask first, then insist, and
    never signal our own process group. It cannot simply call the sync version -
    an `asyncio.subprocess.Process` is not a `Popen` and awaiting its exit needs
    the event loop - but the decisions are the same ones, kept side by side here
    rather than reimplemented at a call site.
    """
    if process.returncode is not None:
        return

    if IS_WINDOWS:
        # No process group to signal; walk the tree by pid as the sync path does.
        await asyncio.to_thread(_taskkill, process.pid, force=False)
    else:
        try:
            group = os.getpgid(process.pid)
        except (ProcessLookupError, PermissionError):
            group = None
        # The same guard the sync path carries: signalling our own group would
        # take down the orchestrator and every run it supervises.
        if group is not None and group != os.getpgrp():
            try:
                os.killpg(group, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        else:
            process.terminate()

    try:
        await asyncio.wait_for(process.wait(), timeout=grace)
        return
    except (TimeoutError, asyncio.TimeoutError):
        pass

    if IS_WINDOWS:
        await asyncio.to_thread(_taskkill, process.pid, force=True)
    else:
        try:
            group = os.getpgid(process.pid)
            if group != os.getpgrp():
                os.killpg(group, signal.SIGKILL)
            else:
                process.kill()
        except (ProcessLookupError, PermissionError):
            pass
    try:
        await asyncio.wait_for(process.wait(), timeout=REAP_TIMEOUT)
    except (TimeoutError, asyncio.TimeoutError):
        # Not stopped by us. Recorded as such by the caller; waiting longer on a
        # process that survived a forced kill helps nobody.
        pass


def _taskkill(pid: int, force: bool) -> None:
    args = ["taskkill", "/PID", str(pid), "/T"]
    if force:
        args.append("/F")
    try:
        subprocess.run(args, capture_output=True, timeout=REAP_TIMEOUT, **hidden())
    except (OSError, subprocess.SubprocessError):
        pass


def terminate_tree(process: subprocess.Popen, grace: float = DEFAULT_GRACE) -> None:
    """Stop `process` and everything it started. Ask first, then insist.

    Safe to call on a process that has already exited: on POSIX its group may
    still hold orphans, and sweeping it is the only way they get cleaned up.
    """
    if IS_WINDOWS:
        _stop_windows_tree(process, grace)
    else:
        _stop_posix_group(process, grace)


def terminate_pid_tree(pid: int) -> bool:
    """Stop a process tree we hold no handle on, by pid. Best effort.

    Used only by the watchdog, for a run whose supervisor is already gone and
    which therefore has no `Popen` object anywhere. That is the whole reason this
    exists as a separate function: everything else in this module works from a
    handle, which is both safer and the normal case.

    **A pid is not proof of identity.** Pids are reused, which is exactly why
    liveness in this system is a heartbeat and never a pid, so this refuses the
    two cases where a mistake would be unrecoverable - our own process, and its
    process group - and treats every other failure as "it is already gone".
    Returning False means "not stopped by us", never "an error occurred".
    """
    if pid <= 0 or pid == os.getpid():
        return False

    if IS_WINDOWS:
        # `taskkill /T` walks the parent links, which is what stops the agent's
        # own children rather than only the supervisor.
        _taskkill(pid, force=True)
        return True

    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    # The same guard `_stop_posix_group` has: signalling our own group would
    # take down the orchestrator and every other run it supervises.
    if pgid == os.getpgid(0):
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False
    try:
        os.killpg(pgid, signal.SIGKILL)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def pid_image(pid: int) -> str | None:
    """The executable name a live pid is running (lowercased), or None if no
    such process. The identity check `terminate_pid_tree` cannot make itself:
    a recorded pid whose image changed has been reused and must not be killed.
    """
    if pid <= 0:
        return None
    if IS_WINDOWS:
        # Probing with os.kill(pid, 0) would *terminate* the process on Windows.
        result = run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], timeout=REAP_TIMEOUT)
        line = result.stdout.strip().splitlines()[0] if result.ok and result.stdout.strip() else ""
        if not line.startswith('"'):
            return None
        return line.split('","', 1)[0].strip('"').lower() or None
    result = run(["ps", "-p", str(pid), "-o", "comm="], timeout=REAP_TIMEOUT)
    name = result.stdout.strip() if result.ok else ""
    return os.path.basename(name).lower() or None


def wait_for_process_exit(pid: int, poll: float = 1.0) -> None:
    """Block until process `pid` has gone, then return.

    For a supervised server (the desktop shell's engine) that must not outlive
    its supervisor. The supervisor passes its *own* pid rather than this
    watching our parent: on Windows a venv's `python.exe` is a launcher that
    starts the real interpreter as a child, so our parent is the launcher, which
    lives exactly as long as we do and would never be seen to exit.

    Two mechanisms were rejected before this one:

    - Watching a piped stdin. On Windows a thread blocked in a synchronous read
      of stdin makes every later subprocess launch hang, because `Popen`
      duplicates the stdin handle and that waits on the pending read - the
      engine printed its address and never served, since startup runs `git`.
    - Probing a pid. Pids are reused, and `os.kill(pid, 0)` *terminates* on
      Windows.

    So on Windows the process is opened *once*, at startup while the supervisor
    is certainly alive (it just started us), and the handle is waited on: a
    handle pins the process's identity, so pid reuse cannot fool it. On POSIX a
    venv's python is a symlink, so the supervisor is our parent and an orphan
    is re-parented - `getppid()` changing is the signal; a supervisor that is
    not our parent is polled with signal 0, which is a probe there. Returns at
    once if the process cannot be watched at all, which the caller treats as
    "gone" - a server that cannot tell is safer stopped than running
    unsupervised on a port nobody knows.
    """
    parent = pid
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        SYNCHRONIZE, INFINITE = 0x00100000, 0xFFFFFFFF
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, parent)
        if not handle:
            return
        try:
            kernel32.WaitForSingleObject(handle, INFINITE)
        finally:
            kernel32.CloseHandle(handle)
        return

    import time

    if os.getppid() == parent:
        while os.getppid() == parent:
            time.sleep(poll)
        return
    while True:
        try:
            os.kill(parent, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass  # alive, owned by somebody else
        time.sleep(poll)


def run(
    command: Any,
    timeout: float | None = None,
    input: str | None = None,
    **kwargs: Any,
) -> ProcResult:
    """Run a command to completion, enforcing `timeout` on its whole tree.

    Unlike `subprocess.run`, a timeout here is a result rather than an exception,
    and it is a *real* deadline: the tree is killed, which closes the inherited
    pipes, which is what lets the read finish. A command that could not start at
    all comes back as `error` rather than raising, because every caller in this
    codebase wants to record that and carry on rather than abort a run.
    """
    kwargs.setdefault("stdout", subprocess.PIPE)
    kwargs.setdefault("stderr", subprocess.PIPE)
    kwargs.setdefault("text", True)
    kwargs.setdefault("encoding", "utf-8")
    kwargs.setdefault("errors", "replace")
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE

    try:
        process = popen(command, **kwargs)
    except OSError as exc:
        return ProcResult(returncode=-1, error=str(exc))

    try:
        stdout, stderr = process.communicate(input=input, timeout=timeout)
        return ProcResult(process.returncode, stdout or "", stderr or "")
    except subprocess.TimeoutExpired:
        terminate_tree(process, grace=TIMEOUT_GRACE)
        # The tree is gone, so the pipes are closed and this returns rather than
        # waiting out the command it was supposed to have cut short.
        try:
            stdout, stderr = process.communicate(timeout=REAP_TIMEOUT)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
        return ProcResult(
            returncode=process.returncode if process.returncode is not None else -1,
            stdout=stdout or "",
            stderr=stderr or "",
            timed_out=True,
        )


# ---------------------------------------------------------------------------
# Platform specifics
# ---------------------------------------------------------------------------


def _stop_posix_group(process: subprocess.Popen, grace: float) -> None:
    try:
        pgid = os.getpgid(process.pid)
    except (ProcessLookupError, OSError):
        return

    # The guard that matters: if the child somehow shares our process group -
    # `popen` was bypassed, or `start_new_session` was overridden - signalling the
    # group would kill the orchestrator and every other run it is supervising.
    if pgid == os.getpgid(0):
        _stop_single(process, grace)
        return

    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, REAP_TIMEOUT)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return
        try:
            process.wait(timeout=wait)
            if sig is signal.SIGKILL:
                return
            # The leader is gone; sweep the group anyway, because a grandchild
            # that outlived it is exactly the case this exists for.
        except subprocess.TimeoutExpired:
            continue
    return


def _stop_windows_tree(process: subprocess.Popen, grace: float) -> None:
    if process.poll() is None:
        _taskkill(process.pid, force=False)
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
    # Unconditional: a console application usually ignores the polite request, and
    # even one that exited may have left children behind that /T can still reach
    # while the parent's record survives.
    _taskkill(process.pid, force=True)
    try:
        process.wait(timeout=REAP_TIMEOUT)
    except subprocess.TimeoutExpired:
        pass


def _taskkill(pid: int, force: bool) -> None:
    args = ["taskkill", "/PID", str(pid), "/T"]
    if force:
        args.append("/F")
    try:
        subprocess.run(args, capture_output=True, timeout=REAP_TIMEOUT, **hidden())
    except (OSError, subprocess.SubprocessError):
        # taskkill missing or refusing is not worth raising over: the caller is
        # already in the middle of cleaning up a failure.
        pass


def _stop_single(process: subprocess.Popen, grace: float) -> None:
    """Fallback for a process we must not signal by group."""
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=REAP_TIMEOUT)
        except subprocess.TimeoutExpired:
            pass
