from __future__ import annotations

import pytest

from pegasus.enums import EXIT_TO_TASK_STATE, ExitClass, TaskState as T
from pegasus.lifecycle import (
    IllegalTransition,
    TRANSITIONS,
    can_transition,
    check_transition,
    is_terminal,
)


def test_every_state_has_a_transition_entry():
    """A state missing from the table would be a dead end the scheduler cannot leave."""
    assert set(TRANSITIONS) == set(T)


def test_transitions_only_name_real_states():
    for source, targets in TRANSITIONS.items():
        for target in targets:
            assert isinstance(target, T), f"{source} -> {target}"


def test_happy_path_is_walkable():
    path = [
        T.DISCOVERED,
        T.PLANNED,
        T.READY,
        T.ASSIGNED,
        T.RUNNING,
        T.CHECKPOINTED,
        T.VERIFYING,
        T.REVIEWING,
        T.COMPLETED,
    ]
    for current, target in zip(path, path[1:]):
        check_transition(current, target)


def test_adopted_work_enters_at_verification_and_nothing_schedulable_skips_the_run():
    """Changes adopted from a conversation arrived already written, so PLANNED
    may go straight to VERIFYING. READY may not: READY is what the scheduler
    starts, and a READY task reaching VERIFYING would have skipped its run."""
    assert can_transition(T.PLANNED, T.VERIFYING)
    assert not can_transition(T.READY, T.VERIFYING)
    assert not can_transition(T.DISCOVERED, T.VERIFYING)


def test_illegal_transition_raises_and_explains():
    with pytest.raises(IllegalTransition) as excinfo:
        check_transition(T.DISCOVERED, T.COMPLETED)
    assert "DISCOVERED" in str(excinfo.value) and "PLANNED" in str(excinfo.value)


def test_completion_is_reversible():
    """A later task can reveal an earlier one was wrong (README section 18)."""
    assert can_transition(T.COMPLETED, T.REOPENED)
    assert is_terminal(T.COMPLETED)


def test_quota_exhaustion_is_resumable_not_fatal():
    assert can_transition(T.QUOTA_EXHAUSTED, T.READY)
    assert not is_terminal(T.QUOTA_EXHAUSTED)


def test_budget_exceeded_is_resumable():
    assert can_transition(T.BUDGET_EXCEEDED, T.READY)


def test_superseded_is_a_dead_end():
    assert TRANSITIONS[T.SUPERSEDED] == frozenset()


def test_every_exit_class_routes_somewhere():
    assert set(EXIT_TO_TASK_STATE) == set(ExitClass)


def test_failure_states_are_distinct_routes():
    """Collapsing these into one state is the mistake the design forbids."""
    distinct = {
        EXIT_TO_TASK_STATE[ExitClass.QUOTA_LIMIT],
        EXIT_TO_TASK_STATE[ExitClass.AUTH_ERROR],
        EXIT_TO_TASK_STATE[ExitClass.CRASH],
        EXIT_TO_TASK_STATE[ExitClass.TIMEOUT],
        EXIT_TO_TASK_STATE[ExitClass.VERIFICATION_FAILURE],
    }
    assert len(distinct) == 5
