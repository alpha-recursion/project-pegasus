"""Stopping a process means stopping all of it.

The bug these pin: every deadline in this system is enforced by killing
something, and all three call sites were killing only the process they held a
handle on. A check that shells out to a test runner, which spawns its own
subprocess, looks like this:

    pegasus -> cmd.exe / sh -> runner -> a test's own child

Terminating the shell left the rest running, and because those grandchildren
still held the inherited stdout pipe, the read kept blocking until they finished
anyway - so a one-second timeout on a thirty-second command took thirty seconds
and then reported a timeout. The deadline was recorded, not enforced.

The grandchild here proves it is alive by appending to a file. After the tree is
stopped, the file stops growing; that is both portable and quick, unlike waiting
for something that should never happen.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from pegasus import proc

#: Appends a tick every 50ms for up to 30 seconds. A file that keeps growing after
#: the tree was stopped is a survivor.
TICKER = '''import pathlib, sys, time
target = pathlib.Path(sys.argv[1])
for _ in range(600):
    with target.open("a", encoding="utf-8") as handle:
        handle.write("tick\\n")
    time.sleep(0.05)
'''

#: Starts the ticker as a *grandchild* and then waits on it, so the tree is three
#: deep: the test's Popen, this, and the ticker.
SPAWNER = '''import subprocess, sys
child = subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])
child.wait()
'''


@pytest.fixture
def scripts(tmp_path: Path) -> tuple[Path, Path, Path]:
    ticker = tmp_path / "ticker.py"
    ticker.write_text(TICKER, encoding="utf-8")
    spawner = tmp_path / "spawner.py"
    spawner.write_text(SPAWNER, encoding="utf-8")
    return ticker, spawner, tmp_path / "ticks.txt"


def wait_for_file(path: Path, timeout: float = 5.0) -> bool:
    """Wait until the grandchild has actually started working."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size > 0:
            return True
        time.sleep(0.05)
    return False


def stopped_growing(path: Path, settle: float = 1.0) -> bool:
    """Whether the process writing to `path` has stopped."""
    time.sleep(settle)
    before = path.stat().st_size
    time.sleep(settle)
    return path.stat().st_size == before


# --- the grandchild dies ----------------------------------------------------


def test_terminating_a_tree_stops_a_grandchild(scripts):
    """The case the whole module exists for. Killing the process we have a handle
    on is not the same as stopping the work it started."""
    ticker, spawner, ticks = scripts
    process = proc.popen([sys.executable, str(spawner), str(ticker), str(ticks)])

    assert wait_for_file(ticks), "the grandchild never started"

    proc.terminate_tree(process, grace=1.0)

    assert stopped_growing(ticks), "the grandchild outlived the tree it was in"


def test_terminating_a_tree_is_safe_on_a_process_that_already_exited(scripts):
    """A caller cleaning up after a failure should not have to check first, and on
    POSIX the group may still hold orphans worth sweeping."""
    ticker, _spawner, _ticks = scripts
    process = proc.popen([sys.executable, "-c", "pass"])
    process.wait(timeout=10)

    proc.terminate_tree(process, grace=1.0)  # must not raise


def test_terminating_a_tree_twice_is_harmless(scripts):
    ticker, spawner, ticks = scripts
    process = proc.popen([sys.executable, str(spawner), str(ticker), str(ticks)])
    assert wait_for_file(ticks)

    proc.terminate_tree(process, grace=1.0)
    proc.terminate_tree(process, grace=1.0)

    assert stopped_growing(ticks)


# --- the timeout is a deadline, not a note ---------------------------------


def test_a_timeout_actually_cuts_the_command_short(scripts):
    """The regression: a 1s timeout on a 30s command used to take 30 seconds,
    because the grandchild held the pipe open until it finished on its own."""
    ticker, spawner, ticks = scripts
    started = time.monotonic()

    result = proc.run(
        [sys.executable, str(spawner), str(ticker), str(ticks)], timeout=1.0
    )
    elapsed = time.monotonic() - started

    # A result, not an exception: every caller here wants to record a timeout and
    # carry on rather than abort a run.
    assert result.timed_out and not result.ok
    assert elapsed < 10, f"the deadline was not enforced: took {elapsed:.1f}s"
    assert stopped_growing(ticks), "the grandchild survived the timeout"


# --- the ordinary paths still work -----------------------------------------


def test_a_command_that_succeeds_returns_its_output():
    result = proc.run([sys.executable, "-c", "print('hello')"], timeout=30)
    assert result.ok
    assert result.returncode == 0
    assert "hello" in result.stdout
    assert not result.timed_out and result.error is None


def test_a_command_that_fails_returns_its_code_and_stderr():
    result = proc.run(
        [sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"],
        timeout=30,
    )
    assert result.returncode == 3
    assert "boom" in result.stderr
    assert not result.timed_out


def test_a_command_that_cannot_start_is_reported_not_raised():
    """A missing binary is something to record against the run, not an exception
    that takes the orchestrator down with it."""
    result = proc.run(["definitely-not-a-real-binary-xyz"], timeout=5)
    assert result.error is not None
    assert not result.ok


def test_shell_commands_work_the_same_way():
    """Both the verification runner and the worktree manager run shell strings."""
    result = proc.run(f'"{sys.executable}" -c "print(1 + 1)"', timeout=30, shell=True)
    assert result.ok and "2" in result.stdout


def test_a_command_finishing_inside_its_deadline_is_not_reported_as_timed_out():
    result = proc.run([sys.executable, "-c", "import time; time.sleep(0.2)"], timeout=30)
    assert not result.timed_out and result.ok


# --- the guard that stops this killing the orchestrator ---------------------


@pytest.mark.skipif(proc.IS_WINDOWS, reason="process groups are POSIX-only")
def test_children_are_started_in_their_own_process_group():
    """Without this the child shares our group, and signalling the group would
    kill the orchestrator and every other run it is supervising."""
    import os

    process = proc.popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        assert os.getpgid(process.pid) != os.getpgid(0)
    finally:
        proc.terminate_tree(process, grace=1.0)


def test_no_raw_subprocess_call_can_flash_a_console_window():
    """The engine has no console, so on Windows every child it starts opens one
    unless `CREATE_NO_WINDOW` is passed - seen as a blink on opening a project,
    switching chat and refreshing models. `proc.run` / `proc.popen` pass it; a raw
    `subprocess.run` must pass `**proc.hidden()` (or its own creationflags).

    This reads the source rather than running anything, so it catches a new call
    on any platform, long before someone on Windows sees the blink.
    """
    import ast

    root = Path(proc.__file__).parent
    watched = {"run", "Popen", "check_output", "check_call", "call"}
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if path.name == "proc.py":
            continue  # defines the wrapper; its own calls are checked by hand
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            owner = node.func.value
            if not (isinstance(owner, ast.Name) and owner.id == "subprocess" and node.func.attr in watched):
                continue
            has_flags = any(kw.arg == "creationflags" for kw in node.keywords)
            spreads_hidden = any(
                kw.arg is None
                and isinstance(kw.value, ast.Call)
                and getattr(kw.value.func, "attr", getattr(kw.value.func, "id", "")) == "hidden"
                for kw in node.keywords
            )
            if not (has_flags or spreads_hidden):
                offenders.append(f"{path.relative_to(root.parent)}:{node.lineno}")
    assert not offenders, "subprocess call(s) without CREATE_NO_WINDOW (use proc.run or **proc.hidden()): " + ", ".join(offenders)


def test_hidden_is_empty_off_windows_and_a_flag_on_it():
    flags = proc.hidden()
    if proc.IS_WINDOWS:
        assert flags == {"creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        assert flags == {}
