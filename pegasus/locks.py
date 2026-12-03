"""Cross-process mutual exclusion that dies with its holder.

The integration gate merges into one shared checkout and runs the suite there.
Two gates doing that at once - a scheduler's `pegasus run` finishing while a
person approves another task, or adopts a conversation's changes - interleave a
merge, a verification and a `reset --hard` on the same directory. Nothing
serialized that before this module, because nothing in-process can: the callers
are separate processes by design (`execution.py`).

**An OS file lock, not a row in the database.** A database lease needs an
expiry, and the gate holds its lock across dependency installs and a test suite
whose duration nothing bounds - any TTL is either too short (two holders) or too
long (a crashed holder blocks integration for an hour). The kernel releases a
file lock when the process holding it exits, however it exits, so there is no
expiry to guess. It is the same reason liveness is the heartbeat and not the pid
everywhere else: ask the thing that actually knows.

Who holds it is written beside the lock, in a sidecar, so a refusal can name the
task in the way instead of saying "busy". The sidecar is advisory: a crashed
holder leaves a stale one behind, and the next holder simply overwrites it.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import config

if os.name == "nt":  # pragma: no cover - exercised on whichever platform runs the suite
    import msvcrt
else:  # pragma: no cover
    import fcntl

#: How often a waiting caller retries. A lock held for minutes does not need a
#: tight loop; one held for a moment should not cost a full second of latency.
POLL_SECONDS = 0.25


class LockBusy(Exception):
    """The lock is held by somebody else and the caller would not wait longer."""

    def __init__(self, name: str, holder: dict[str, Any] | None) -> None:
        self.name = name
        self.holder = holder or {}
        who = self.holder.get("task") or f"pid {self.holder.get('pid', '?')}"
        since = self.holder.get("since")
        detail = f"{who} since {since}" if since else who
        super().__init__(f"{name} is busy with {detail}")


@dataclass
class FileLock:
    """One named exclusive lock backed by a file under `PEGASUS_HOME/locks`."""

    path: Path
    name: str = "lock"

    def __post_init__(self) -> None:
        self._handle: Any = None

    @property
    def holder_path(self) -> Path:
        return self.path.with_name(self.path.name + ".holder")

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(
        self,
        timeout: float | None = None,
        holder: dict[str, Any] | None = None,
        on_wait: Callable[[dict[str, Any] | None], None] | None = None,
    ) -> None:
        """Take the lock, waiting up to `timeout` seconds (None waits forever).

        `on_wait` is called once, the first time the lock turns out to be held,
        so a caller can say it is waiting rather than appearing to hang.
        """
        if self._handle is not None:
            raise RuntimeError(f"{self.name} is already held by this object")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        told = False
        while True:
            handle = open(self.path, "a+b")
            if _try_lock(handle):
                self._handle = handle
                self._write_holder(holder)
                return
            handle.close()
            current = self.current_holder()
            if not told and on_wait is not None:
                on_wait(current)
                told = True
            if deadline is not None and time.monotonic() >= deadline:
                raise LockBusy(self.name, current)
            time.sleep(POLL_SECONDS)

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            self.holder_path.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            _unlock(handle)
        finally:
            handle.close()

    def current_holder(self) -> dict[str, Any] | None:
        """Who the sidecar says holds the lock. Advisory; may be stale."""
        try:
            return json.loads(self.holder_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _write_holder(self, holder: dict[str, Any] | None) -> None:
        record = {
            "pid": os.getpid(),
            "since": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            **(holder or {}),
        }
        try:
            self.holder_path.write_text(json.dumps(record), encoding="utf-8")
        except OSError:
            # Naming the holder is a courtesy; failing to must not fail the lock.
            pass

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _try_lock(handle: Any) -> bool:
    try:
        if os.name == "nt":
            # Byte 0, whatever the file's length: Windows allows locking past EOF.
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(handle: Any) -> None:
    try:
        if os.name == "nt":
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        # Closing the handle releases it regardless; an unlock error is noise.
        pass


def settle_lock(project_name: str, task_ref: str) -> FileLock:
    """Held by `pegasus task settle` for as long as it works on one task.

    Two settles of one task would run the checks twice in the same worktree at
    once and each report the other's half-written output; a double-clicked
    "Retry checks" is enough to start both.
    """
    return FileLock(
        config.home() / "locks" / f"{project_name}-{task_ref}-settle.lock",
        name=f"settling {task_ref}",
    )


def adopt_lock(project_name: str, thread_ref: str) -> FileLock:
    """Held while one conversation's changes are being adopted.

    Two adopt requests for one conversation - a double click lands on two
    worker threads - would both pass the duplicate check before either had
    committed anything, and make two tasks of one change.
    """
    return FileLock(
        config.home() / "locks" / f"{project_name}-{thread_ref}-adopt.lock",
        name=f"adopting from {thread_ref}",
    )


def is_free(lock: FileLock) -> bool:
    """Whether nobody holds `lock` right now. A probe, so only ever advisory:
    the answer can change the moment it is returned. The holder's own
    `acquire` is what actually excludes."""
    try:
        lock.acquire(timeout=0)
    except LockBusy:
        return False
    lock.release()
    return True


def integration_lock(project_name: str) -> FileLock:
    """The lock around one project's integration gate.

    Keyed by project name because the shared integration checkout it protects
    is (`PEGASUS_HOME/worktrees/<project>/_integration`).
    """
    return FileLock(
        config.home() / "locks" / f"{project_name}-integration.lock",
        name=f"integration for {project_name}",
    )
