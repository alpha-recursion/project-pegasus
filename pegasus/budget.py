"""Run budgets and circuit breakers.

Quota exhaustion is the problem that motivates the whole project, so its
countermeasure belongs beside the first adapter rather than in a later dashboard.
Tracking is not the requirement - **enforcement** is. Without a cap, one agent
stuck in a read-edit-fail loop consumes a day's capacity on a single task, which is
the most visible possible failure of the system's central promise (README
section 18.1).

Three caps, at three scopes:

    per run       wall clock, tokens, cost      stops one agent looping
    per provider  daily tokens, daily cost      stops one account being drained
    global        consecutive failures          stops the whole graph burning down

Hitting a budget is **not** a failure of the work. The run is terminated,
checkpointed and the task marked BUDGET_EXCEEDED, which is a resumable state - the
next run picks up from the checkpoint, possibly on a different provider.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from .db.store import Store, utcnow
from .enums import EventKind, ExitClass, RunState
from .events import RunRecorder
from .models import Run, Task

#: Defaults, overridable per project via settings and per task on the task row.
#: Deliberately finite: an unlimited default is how a quota gets drained overnight.
DEFAULT_MAX_WALL_SECONDS = 3600
DEFAULT_MAX_TOKENS: int | None = None
DEFAULT_MAX_COST: float | None = None
DEFAULT_MAX_CONSECUTIVE_FAILURES = 5

#: Fraction of a budget at which a warning is logged, so the log shows a run
#: approaching its cap rather than only the moment it hit one.
WARN_AT = 0.8


class Cap(StrEnum):
    """Which limit was reached. Each is a different conversation with the operator,
    so they are not collapsed into one 'over budget'."""

    WALL_CLOCK = "WALL_CLOCK"
    TOKENS = "TOKENS"
    COST = "COST"
    PROVIDER_DAILY_TOKENS = "PROVIDER_DAILY_TOKENS"
    PROVIDER_DAILY_COST = "PROVIDER_DAILY_COST"
    RETRIES = "RETRIES"
    CONSECUTIVE_FAILURES = "CONSECUTIVE_FAILURES"


@dataclass(frozen=True)
class Verdict:
    """The answer to 'may this run continue?'"""

    ok: bool
    cap: Cap | None = None
    used: float = 0.0
    limit: float | None = None
    reason: str = ""

    def __bool__(self) -> bool:
        return self.ok

    @property
    def fraction(self) -> float:
        if not self.limit:
            return 0.0
        return self.used / self.limit


OK = Verdict(ok=True, reason="within budget")


@dataclass
class Budget:
    """The effective caps for one run, after task and project defaults are resolved."""

    max_wall_seconds: int | None
    max_tokens: int | None
    max_cost: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_wall_seconds": self.max_wall_seconds,
            "max_tokens": self.max_tokens,
            "max_cost": self.max_cost,
        }


def resolve(store: Store, task: Task) -> Budget:
    """Task budget wins; the project default fills the gaps.

    `None` on the task means "inherit", which is why the columns are nullable -
    0 is a real value meaning "not allowed to spend anything".
    """
    return Budget(
        max_wall_seconds=(
            task.max_wall_seconds
            if task.max_wall_seconds is not None
            else store.get_setting("default_max_wall_seconds", DEFAULT_MAX_WALL_SECONDS)
        ),
        max_tokens=(
            task.max_tokens
            if task.max_tokens is not None
            else store.get_setting("default_max_tokens", DEFAULT_MAX_TOKENS)
        ),
        max_cost=(
            task.max_cost
            if task.max_cost is not None
            else store.get_setting("default_max_cost", DEFAULT_MAX_COST)
        ),
    )


class BudgetGuard:
    """Checked by the adapter's loop, after every usage report and periodically.

    The guard decides; it does not kill processes. Terminating the agent is the
    adapter's job because only the adapter holds the handle - `trip` records the
    decision and routes the task, and the adapter stops the process.
    """

    def __init__(self, store: Store, run: Run) -> None:
        self.store = store
        self.run = run
        self.task = store.get_task_by_id(run.task_id)
        self.budget = resolve(store, self.task)
        self._warned: set[Cap] = set()

    # ---- reading the meters ----------------------------------------------

    def elapsed_seconds(self) -> float:
        started = datetime.fromisoformat(self.run.started_at)
        return (datetime.now().astimezone() - started).total_seconds()

    def refresh(self) -> Run:
        self.run = self.store.get_run(self.run.id)
        return self.run

    # ---- the checks -------------------------------------------------------

    def check(self) -> Verdict:
        """Evaluate every cap. The first one breached wins, and run-scoped caps are
        checked before account-scoped ones so the message names the nearest cause."""
        self.refresh()

        elapsed = self.elapsed_seconds()
        if self.budget.max_wall_seconds is not None and elapsed >= self.budget.max_wall_seconds:
            return Verdict(
                False,
                Cap.WALL_CLOCK,
                elapsed,
                self.budget.max_wall_seconds,
                f"run exceeded {self.budget.max_wall_seconds}s wall clock",
            )

        tokens = self.run.total_tokens
        if self.budget.max_tokens is not None and tokens >= self.budget.max_tokens:
            return Verdict(
                False,
                Cap.TOKENS,
                tokens,
                self.budget.max_tokens,
                f"run exceeded {self.budget.max_tokens} tokens",
            )

        if self.budget.max_cost is not None and self.run.cost >= self.budget.max_cost:
            return Verdict(
                False,
                Cap.COST,
                self.run.cost,
                self.budget.max_cost,
                f"run exceeded a cost cap of {self.budget.max_cost}",
            )

        return self._check_provider()

    def _check_provider(self) -> Verdict:
        """Per-account daily caps. Parallelism spends the same quota continuity is
        meant to protect, so the account is a budgeted resource in its own right."""
        agent = self.store.conn.execute(
            "SELECT provider_id FROM agent WHERE id = ?", (self.run.agent_id,)
        ).fetchone()
        if agent is None:
            return OK
        provider = self.store.get_provider(int(agent["provider_id"]))
        if provider.daily_token_budget is None and provider.daily_cost_budget is None:
            return OK

        used = self.store.provider_usage_today(provider.id)
        if (
            provider.daily_token_budget is not None
            and used["tokens"] >= provider.daily_token_budget
        ):
            return Verdict(
                False,
                Cap.PROVIDER_DAILY_TOKENS,
                used["tokens"],
                provider.daily_token_budget,
                f"{provider.name}/{provider.account_label} hit its daily token budget",
            )
        if provider.daily_cost_budget is not None and used["cost"] >= provider.daily_cost_budget:
            return Verdict(
                False,
                Cap.PROVIDER_DAILY_COST,
                used["cost"],
                provider.daily_cost_budget,
                f"{provider.name}/{provider.account_label} hit its daily cost budget",
            )
        return OK

    def record_and_check(
        self, input_tokens: int = 0, output_tokens: int = 0, cost: float = 0.0
    ) -> Verdict:
        """The adapter's inner loop: report what was just spent, then ask.

        Routed through RunRecorder rather than the store directly, so spend appears
        in the event log like everything else. Two ways to record usage would mean
        a log whose completeness depended on which one an adapter happened to call.
        """
        RunRecorder(self.store, self.run.id).usage(input_tokens, output_tokens, cost)
        verdict = self.check()
        if verdict.ok:
            self._maybe_warn()
        return verdict

    def _maybe_warn(self) -> None:
        """Log a run approaching a cap, once per cap, so the event log shows the
        approach and not only the wall."""
        for cap, used, limit in (
            (Cap.WALL_CLOCK, self.elapsed_seconds(), self.budget.max_wall_seconds),
            (Cap.TOKENS, float(self.run.total_tokens), self.budget.max_tokens),
            (Cap.COST, self.run.cost, self.budget.max_cost),
        ):
            if not limit or cap in self._warned:
                continue
            if used >= limit * WARN_AT:
                self._warned.add(cap)
                self.store.append_event(
                    self.run.id,
                    EventKind.BUDGET_WARNING,
                    {"cap": cap.value, "used": used, "limit": limit},
                )

    # ---- acting on a breach ----------------------------------------------

    def trip(self, verdict: Verdict) -> Run:
        """Record the breach and route the task.

        BUDGET_EXCEEDED, not FAILED: the work is not wrong, it ran out of room. The
        task stays resumable and the next run continues from the checkpoint - which
        the checkpoint fold writes at build step 10, from the log this run already
        produced.
        """
        if verdict.ok:
            raise ValueError("trip() called on a passing verdict")

        self.store.append_event(
            self.run.id,
            EventKind.BUDGET_EXCEEDED,
            {
                "cap": verdict.cap.value if verdict.cap else None,
                "used": verdict.used,
                "limit": verdict.limit,
                "reason": verdict.reason,
            },
        )
        self.store.conn.execute(
            "UPDATE run SET state = ? WHERE id = ?", (RunState.TERMINATING.value, self.run.id)
        )
        # TIMEOUT is the normalized exit for "stopped because it ran out of room",
        # and EXIT_TO_TASK_STATE routes it to BUDGET_EXCEEDED.
        self.run = self.store.finish_run(self.run.id, ExitClass.TIMEOUT, verdict.reason)
        return self.run


# ---------------------------------------------------------------------------
# Circuit breakers
# ---------------------------------------------------------------------------


def retries_exhausted(store: Store, task: Task) -> Verdict:
    """Per-task retry cap. Stops one task consuming attempts forever."""
    if task.attempt_count > task.max_retries:
        return Verdict(
            False,
            Cap.RETRIES,
            task.attempt_count,
            task.max_retries,
            f"{task.ref} has used {task.attempt_count} attempts, cap is {task.max_retries}",
        )
    return OK


def scheduling_halted(store: Store, project_id: int) -> Verdict:
    """Global consecutive-failure threshold.

    A per-task cap cannot see a systemic problem - a broken credential or a wedged
    machine fails every task once and looks like bad luck. Counting *consecutive*
    failures across the project catches that, and halting is the correct response
    because continuing spends quota on a fault no agent can fix.

    The streak is counted from the last operator reset, because otherwise a
    tripped breaker is permanent: clearing it requires a success, and no run can
    start to succeed while it is halted.
    """
    threshold = store.get_setting(
        "max_consecutive_failures", DEFAULT_MAX_CONSECUTIVE_FAILURES
    )
    streak = store.consecutive_failures(
        project_id, after_run_id=breaker_watermark(store, project_id)
    )
    if streak >= threshold:
        return Verdict(
            False,
            Cap.CONSECUTIVE_FAILURES,
            streak,
            threshold,
            f"{streak} consecutive failed runs; scheduling halted",
        )
    return OK


def reset_breaker(store: Store, project_id: int, by: str = "") -> int:
    """Clear the consecutive-failure streak. An explicit operator action.

    The breaker halts scheduling after N consecutive failures, and the streak
    clears when a run succeeds. That is a deadlock: no run can start to succeed
    while scheduling is halted, so a tripped breaker was permanent. Every real
    recovery route went through editing the threshold, which is the one thing that
    must not be the fix - it turns the safety limit off rather than acknowledging
    it.

    So this records *when the operator looked*, and the streak is counted only
    from there. Nothing is deleted and no run is relabelled: the failures stay in
    the history exactly as they happened, and a fresh failure after the reset
    starts a new streak that can trip the breaker again.

    Returns how many failures were cleared, so the caller can say what it did.
    """
    cleared = store.consecutive_failures(
        project_id, after_run_id=breaker_watermark(store, project_id)
    )
    # A run id, not a timestamp: `ended_at` has second granularity, so a failure
    # landing in the same second as the reset would be skipped forever.
    store.set_setting(_watermark_key(project_id), store.max_run_id(project_id))
    store.set_setting(_reset_at_key(project_id), utcnow())
    if by:
        store.set_setting(f"breaker_reset_by:{project_id}", by)
    return cleared


def _watermark_key(project_id: int) -> str:
    return f"breaker_reset_run:{project_id}"


def _reset_at_key(project_id: int) -> str:
    return f"breaker_reset_at:{project_id}"


def breaker_watermark(store: Store, project_id: int) -> int | None:
    """The run id an operator last reset past, if ever."""
    value = store.get_setting(_watermark_key(project_id), None)
    return int(value) if value else None


def breaker_reset_at(store: Store, project_id: int) -> str | None:
    """When an operator last cleared this project's breaker, if ever."""
    value = store.get_setting(_reset_at_key(project_id), None)
    return str(value) if value else None


def status(store: Store, project_id: int) -> dict[str, Any]:
    """Everything the operator needs to answer 'why has nothing started?'"""
    halted = scheduling_halted(store, project_id)
    providers = []
    for provider in store.list_providers():
        used = store.provider_usage_today(provider.id)
        providers.append(
            {
                "name": f"{provider.name}/{provider.account_label}",
                "max_concurrent": provider.max_concurrent,
                "tokens_today": used["tokens"],
                "daily_token_budget": provider.daily_token_budget,
                "cost_today": used["cost"],
                "daily_cost_budget": provider.daily_cost_budget,
                "exhausted": not _within(used, provider),
            }
        )
    return {
        "scheduling_halted": not halted.ok,
        "halt_reason": halted.reason if not halted.ok else None,
        "consecutive_failures": store.consecutive_failures(
            project_id, after_run_id=breaker_watermark(store, project_id)
        ),
        "breaker_reset_at": breaker_reset_at(store, project_id),
        "threshold": store.get_setting(
            "max_consecutive_failures", DEFAULT_MAX_CONSECUTIVE_FAILURES
        ),
        "providers": providers,
    }


def _within(used: dict[str, float], provider: Any) -> bool:
    if provider.daily_token_budget is not None and used["tokens"] >= provider.daily_token_budget:
        return False
    if provider.daily_cost_budget is not None and used["cost"] >= provider.daily_cost_budget:
        return False
    return True
