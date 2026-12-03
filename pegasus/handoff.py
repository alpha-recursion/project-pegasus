"""Human-readable handoff packages (README section 19).

Checkpoints are the durable, machine-readable fold used to resume an agent.  A
handoff is intentionally a different artifact: a compact explanation for a
human choosing or briefing the next agent.  It renders facts already held by the
task database and Git state; it never asks a stopped agent to narrate its work.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .checkpoint import MAX_ITEMS
from .db.store import Store
from .models import Checkpoint, Decision, Memory, Task, Verification


class HandoffError(Exception):
    pass


@dataclass(frozen=True)
class HandoffPackage:
    task: Task
    checkpoint: Checkpoint
    decisions: list[Decision]
    verification: Verification | None
    memory: list[Memory] = field(default_factory=list)


def build(store: Store, task: Task) -> HandoffPackage:
    """Build a package from durable task state, or fail if there is none.

    A handoff without a checkpoint would look useful while omitting the actual
    continuity state.  Refuse instead of silently starting the next agent from
    nothing.
    """
    checkpoint = store.latest_checkpoint(task.id)
    if checkpoint is None:
        raise HandoffError(f"{task.ref} has no checkpoint; nothing can be handed off")
    return HandoffPackage(
        task=task,
        checkpoint=checkpoint,
        decisions=store.list_decisions(task.id),
        verification=store.latest_verification(task.id),
        # Read from the store rather than from the checkpoint's id list: an entry
        # revoked since the checkpoint was written must not reappear in a handoff
        # as though it still stood.
        memory=store.memory_from_task(task.id, include_invalidated=False),
    )


def _bounded(items: list[str], label: str) -> list[str]:
    if len(items) <= MAX_ITEMS:
        return items
    return [*items[:MAX_ITEMS], f"... and {len(items) - MAX_ITEMS} more {label}"]


def _section(lines: list[str], title: str, items: list[str], empty: str = "None recorded.") -> None:
    content = (
        [f"## {title}", *(f"- {item}" for item in _bounded(items, title.lower()))]
        if items
        else [f"## {title}", empty]
    )
    lines.extend(content)
    lines.append("")


def _git_lines(state: dict[str, Any]) -> list[str]:
    if not state:
        return ["Git state was unavailable when this checkpoint was written."]
    lines: list[str] = []
    if state.get("branch"):
        lines.append(f"Branch: `{state['branch']}`")
    if state.get("head"):
        lines.append(f"HEAD: `{str(state['head'])[:12]}`")
    commits = state.get("commits_since_base") or []
    lines.extend(f"Commit: {commit}" for commit in _bounded(list(commits), "commits"))
    diff = state.get("diff") or {}
    if diff.get("files"):
        lines.append(
            f"Diff: {len(diff['files'])} file(s), {diff.get('churn', 0)} changed line(s)"
        )
    if state.get("tracked") or state.get("untracked"):
        lines.append("The worktree had uncommitted changes at checkpoint time.")
    return lines or ["No Git changes were recorded at checkpoint time."]


def _verification_lines(verification: Verification | None) -> list[str]:
    if verification is None:
        return ["No verification has been recorded."]
    if verification.passed is None:
        verdict = "not decided"
    else:
        verdict = "passed" if verification.passed else "failed"
    lines = [f"Latest task verification {verdict}."]
    if verification.baseline_id is None:
        lines.append("No captured baseline was used.")
    for label, values in (
        ("Newly failing", verification.newly_failing),
        ("Still failing", verification.still_failing),
        ("Flaky", verification.flaky),
    ):
        lines.extend(f"{label}: {value}" for value in _bounded(values, "checks"))
    return lines


def render(package: HandoffPackage) -> str:
    """Render the fixed handoff contents as compact Markdown for people.

    The explicitly excluded sources (conversation events, old prompts and full
    repository/diff contents) are never read here, rather than merely omitted at
    the final formatting step.
    """
    task, checkpoint = package.task, package.checkpoint
    lines = [
        f"# Handoff: {task.ref} — {task.title}",
        "",
        "## Objective",
        task.objective or task.title,
        "",
        "## Current phase",
        task.state.value,
        "",
    ]
    _section(lines, "Completed work", checkpoint.done)
    _section(lines, "Unfinished work", checkpoint.undone)
    decisions = [
        decision.statement + (f" — {decision.rationale}" if decision.rationale else "")
        for decision in package.decisions
    ]
    _section(lines, "Important decisions", decisions)
    _section(lines, "Files changed", checkpoint.files_changed)
    _section(lines, "Git commit and state", _git_lines(checkpoint.git_state))
    _section(lines, "Test status", _verification_lines(package.verification))
    _section(lines, "Blockers", checkpoint.blockers)
    memory_refs = [
        f"#{entry.id} [{entry.kind.value.lower()}] {entry.statement}"
        for entry in package.memory
    ]
    _section(
        lines,
        "Relevant memory references",
        memory_refs,
        "None — this task has not contributed any durable project memory.",
    )
    lines.extend(
        [
            "## Resume rule",
            "Treat this package as orientation, not evidence. Inspect the task branch and rerun "
            "the configured verification before modifying anything.",
            "",
        ]
    )
    return "\n".join(lines)
