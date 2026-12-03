"""The integration lock: one gate per project, released when its holder dies.

The property worth paying a subprocess for is the second one. A lock that
survives a crashed holder turns one dead process into a project whose merges
never run again, which is why this is an OS file lock and not a row with an
expiry - and only a real process that really dies can show the kernel let go.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from pegasus import locks
from pegasus.locks import FileLock, LockBusy

HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from pegasus.locks import FileLock
    lock = FileLock(Path(sys.argv[1]), name="test lock")
    lock.acquire(holder={"task": "T-009"})
    print("held", flush=True)
    time.sleep(120)
    """
)


def test_a_held_lock_refuses_a_second_holder_and_names_the_first(tmp_path):
    path = tmp_path / "gate.lock"
    first = FileLock(path, name="gate")
    first.acquire(holder={"task": "T-001"})
    try:
        with pytest.raises(LockBusy) as refused:
            FileLock(path, name="gate").acquire(timeout=0)
        # "Busy" alone sends somebody looking; the task in the way is the answer.
        assert "T-001" in str(refused.value)
        assert refused.value.holder["task"] == "T-001"
    finally:
        first.release()


def test_a_released_lock_can_be_taken_again(tmp_path):
    path = tmp_path / "gate.lock"
    with FileLock(path):
        pass
    second = FileLock(path)
    second.acquire(timeout=0)
    second.release()
    assert not path.with_name(path.name + ".holder").exists()


def test_a_waiter_is_told_once_and_then_gets_the_lock(tmp_path):
    """The waiting caller logs that it is queued, rather than appearing to hang."""
    import threading

    path = tmp_path / "gate.lock"
    first = FileLock(path)
    first.acquire(holder={"task": "T-001"})
    told: list[object] = []
    threading.Timer(0.6, first.release).start()

    second = FileLock(path)
    second.acquire(timeout=10, on_wait=told.append)
    second.release()

    assert len(told) == 1
    assert (told[0] or {}).get("task") == "T-001"


def test_the_kernel_releases_the_lock_when_its_holder_dies(tmp_path):
    """A crashed gate must not wedge integration for good. Killing the holder
    outright - no finally, no release - is the case a lease with a TTL gets
    wrong and a file lock gets right."""
    path = tmp_path / "gate.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(path)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(LockBusy):
            FileLock(path).acquire(timeout=0)
    finally:
        holder.kill()
        holder.wait(timeout=30)

    deadline = time.monotonic() + 10
    taken = FileLock(path)
    while True:
        try:
            taken.acquire(timeout=0)
            break
        except LockBusy:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)
    taken.release()


def test_is_free_is_a_probe_that_leaves_the_lock_free(tmp_path):
    lock = FileLock(tmp_path / "gate.lock")
    assert locks.is_free(lock)
    assert locks.is_free(lock)
    lock.acquire()
    try:
        assert not locks.is_free(FileLock(tmp_path / "gate.lock"))
    finally:
        lock.release()


def test_the_integration_lock_lives_under_pegasus_home_not_the_repository(pegasus_home):
    """Nothing is written into the target repository - locks included."""
    lock = locks.integration_lock("target")
    assert Path(lock.path).is_relative_to(pegasus_home)
    assert "target" in lock.path.name
