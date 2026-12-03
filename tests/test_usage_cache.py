"""The cache that keeps a usage panel instant.

Reading a plan means running a vendor CLI: measured at 2.5s for `claude` and
8.5s for `agy` on a real machine. The panels polled every 120s against a 15s
cache, so nearly every poll paid that in full and expanding a panel always did.

These tests pin the three properties that fix it, and the one that must not
break: a missing answer still blocks rather than inventing a number.
"""

from __future__ import annotations

import threading
import time

import pytest

from pegasus.usagecache import UsageCache


class FakeUsage:
    """Stands in for a PlanUsage - the cache only ever calls `as_dict`."""

    def __init__(self, marker: str) -> None:
        self.marker = marker

    def as_dict(self) -> dict[str, str]:
        return {"marker": self.marker}


@pytest.fixture
def counter():
    """A compute function that records how often it actually ran."""

    calls: list[str] = []

    def make(marker: str = "first", delay: float = 0.0):
        def compute():
            calls.append(marker)
            if delay:
                time.sleep(delay)
            return FakeUsage(marker)

        return compute

    make.calls = calls  # type: ignore[attr-defined]
    return make


def settle(cache: UsageCache, timeout: float = 5.0) -> None:
    """Wait for any background refresh to finish."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with cache._lock:
            if not cache._refreshing:
                return
        time.sleep(0.01)
    raise AssertionError("background refresh did not finish")


def test_the_first_read_computes_because_there_is_nothing_to_show(pegasus_home, counter):
    cache = UsageCache("t")
    payload, refreshing = cache.read(counter("first"))

    assert payload == {"marker": "first"}
    assert refreshing is False
    assert counter.calls == ["first"]


def test_a_fresh_answer_is_served_without_running_the_cli(pegasus_home, counter):
    cache = UsageCache("t")
    cache.read(counter("first"))
    payload, refreshing = cache.read(counter("second"))

    assert payload == {"marker": "first"}
    assert refreshing is False
    # The whole point: the second read cost nothing.
    assert counter.calls == ["first"]


def test_a_stale_answer_is_served_at_once_and_refreshed_behind_it(pegasus_home, counter):
    """The property that removes the wait: stale figures were true when they
    were taken, and showing them beats 8.5s of skeleton."""
    cache = UsageCache("t", fresh_seconds=0.0)
    cache.read(counter("first"))

    payload, refreshing = cache.read(counter("second"))

    assert payload == {"marker": "first"}, "must serve what it had, immediately"
    assert refreshing is True, "and say that it is catching up"

    settle(cache)
    later, _ = cache.read(counter("third"))
    assert later == {"marker": "second"}, "the refresh replaced it"


def test_only_one_refresh_runs_at_a_time(pegasus_home, counter):
    """Two panels polling together must not each spawn their own CLI."""
    cache = UsageCache("t", fresh_seconds=0.0)
    cache.read(counter("first"))

    compute = counter("slow", delay=0.3)
    for _ in range(5):
        cache.read(compute)

    settle(cache)
    assert counter.calls.count("slow") == 1


def test_the_answer_survives_a_restart(pegasus_home, counter):
    """An in-memory cache is empty exactly when somebody first opens the page.

    A second `UsageCache` with the same name is what a restarted dashboard
    looks like to this code.
    """
    UsageCache("t").read(counter("first"))

    restarted = UsageCache("t")
    payload, refreshing = restarted.read(counter("second"))

    assert payload == {"marker": "first"}
    assert refreshing is False
    assert counter.calls == ["first"], "a restart must not re-run the CLI"


def test_force_bypasses_the_cache(pegasus_home, counter):
    """What the refresh button asks for."""
    cache = UsageCache("t")
    cache.read(counter("first"))

    payload, refreshing = cache.read(counter("second"), force=True)

    assert payload == {"marker": "second"}
    assert refreshing is False


def test_a_failed_refresh_leaves_the_previous_figures_standing(pegasus_home, counter):
    """They were true when they were taken. Blanking the panel because a later
    read failed would lose a real answer to a transient one."""
    cache = UsageCache("t", fresh_seconds=0.0)
    cache.read(counter("first"))

    def explode():
        raise RuntimeError("the CLI fell over")

    payload, _ = cache.read(explode)
    assert payload == {"marker": "first"}

    settle(cache)
    still, _ = cache.read(counter("later"))
    assert still == {"marker": "first"}


def test_a_corrupt_cache_file_is_ignored_rather_than_raised(pegasus_home, counter):
    cache = UsageCache("t")
    cache.read(counter("first"))
    cache._path().write_text("{ not json", encoding="utf-8")

    fresh = UsageCache("t")
    payload, _ = fresh.read(counter("recomputed"))
    assert payload == {"marker": "recomputed"}


def test_a_background_refresh_never_escapes_into_the_request(pegasus_home, counter):
    """The thread is a daemon and swallows its own errors; a usage panel must
    not be able to take down the process it decorates."""
    cache = UsageCache("t", fresh_seconds=0.0)
    cache.read(counter("first"))

    before = threading.active_count()

    def explode():
        raise RuntimeError("boom")

    cache.read(explode)  # must not raise
    settle(cache)
    # The worker exited rather than lingering.
    assert threading.active_count() <= before
