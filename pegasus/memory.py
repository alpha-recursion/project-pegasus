"""Long-term project memory (README section 12).

The memory layer is a separate store from task state on purpose (Decision 3), and
the hardest question about it is not how to store things - the tables have existed
since build step 2 - but **what deserves to be stored at all**.

Risk 7 settles that: current code always outranks stale memory. Taken seriously,
that rule decides the contents. Anything re-derivable from the repository - which
files implement a feature, what a signature is, where a component lives - must be
*recomputed*, because a stale answer is worse than no answer. What deserves durable
memory is what the repository cannot answer (section 12.1):

    why a technology or approach was chosen
    what was tried and rejected, and why
    which bug classes keep recurring
    constraints that exist for reasons not visible in the source

That is a smaller and far more valuable layer than a full project graph, and it is
exactly what `decision` rows already contain - which is why harvesting is the main
way memory gets written rather than an agent being asked to summarize itself.

Section 12.2 fixes the write authority, and every rule in it is enforced here:

  * **Written by verified tasks, never mid-run.** A working agent is at its least
    reliable about its own work, and a confident wrong entry poisons every future
    context packet. `harvest` runs when a task reaches COMPLETED; `remember`
    refuses a source task that has not.
  * **Provenance always.** Task, run and commit, so a reader can go and check.
  * **Reverting, reopening or superseding a task revokes what it produced.** If the
    work is no longer in the repository, the reasoning behind it is no longer a
    fact about the project.
  * **Contradictions surface rather than coexisting silently.** A new entry that
    disagrees with a live one is linked to it, and both are reported.
  * **Confidence is recorded, and loses to current code.** The prompt says so in
    as many words, because an agent given a memory and a file that disagree has to
    know which wins.

Nothing is ever deleted. A revoked memory is invalidated with a reason: a belief
that turned out to be wrong is itself a fact about the project, and deleting it
would silently change the provenance of every packet that ever carried it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .db.store import Store
from .enums import TaskState, MemoryKind, MessageRole
from .models import Memory, Project, Task, Thread

#: Relations between facts. Kept few and meaningful; an ontology nobody maintains
#: is worse than three relations that are actually written.
CONTRADICTS = "CONTRADICTS"
SUPPORTS = "SUPPORTS"
DERIVED_FROM = "DERIVED_FROM"

#: Tasks whose memory is revoked when they reach one of these. The work is no
#: longer part of the project, so the reasoning behind it is no longer a fact.
REVOKING_STATES: frozenset[TaskState] = frozenset(
    {TaskState.REOPENED, TaskState.SUPERSEDED, TaskState.CANCELLED}
)

#: Confidence for an entry harvested from a verified task's own decision record.
#: High but not certain: the task's checks passed, which makes the *change* sound,
#: not necessarily the reasoning the agent gave for it.
HARVEST_CONFIDENCE = 0.7

#: Words too common to identify anything. Without this, "the" matches every entry
#: and retrieval returns the whole store in confidence order.
STOPWORDS = frozenset(
    """a an and are as at be by for from has have in into is it its of on or that
    the this to was were will with add fix update change make use using support
    task should must can new old""".split()
)

#: How many entries reach a context packet. Retrieval that returns everything is
#: the whole-repository problem again, one layer down.
MAX_RELEVANT = 8

#: How many of a conversation's own user turns are searched for relevant memory.
#: A long thread that has moved on should not keep pulling in memory about its
#: first question, and the whole transcript as a query matches everything -
#: which is the same as matching nothing.
RECENT_TURNS = 3

#: Shared significant words at which two statements are treated as talking about
#: the same thing. Deliberately a blunt instrument: this flags a pair *for a human*
#: rather than deciding which of them is true.
CONTRADICTION_OVERLAP = 0.6


class MemoryError_(Exception):
    """Named with a trailing underscore so it cannot shadow the builtin."""


MemoryError = MemoryError_


@dataclass
class Written:
    """A new entry and whatever it disagreed with."""

    memory: Memory
    contradicts: list[Memory] = field(default_factory=list)

    @property
    def conflicted(self) -> bool:
        return bool(self.contradicts)


# ---------------------------------------------------------------------------
# Terms
# ---------------------------------------------------------------------------


def terms(text: str) -> list[str]:
    """Significant words, lowercased and de-duplicated in order."""
    out: list[str] = []
    for word in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", text.lower()):
        if word in STOPWORDS or word in out:
            continue
        out.append(word)
    return out


def fts_query(text: str, limit: int = 12) -> str:
    """Build an FTS5 MATCH expression from free text.

    Quoted terms joined by OR: a task objective is a sentence, not a query, and
    requiring every word (the AND default) would match nothing at all.
    """
    words = terms(text)[:limit]
    return " OR ".join(f'"{word}"' for word in words)


def _overlap(left: str, right: str) -> float:
    a, b = set(terms(left)), set(terms(right))
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def remember(
    store: Store,
    project: Project,
    kind: MemoryKind,
    statement: str,
    detail: str = "",
    confidence: float = 0.5,
    task: Task | None = None,
    run_id: int | None = None,
    commit: str | None = None,
    paths: list[str] | None = None,
) -> Written:
    """Write one durable fact, with provenance, refusing an unverified source.

    A task that has not completed has not been verified, and section 12.2 is
    explicit that memory is written by verified tasks only. A person writing
    directly - `pegasus memory add` with no task - is a different thing and is
    allowed: the rule exists because an agent mid-run is an unreliable narrator,
    not because humans need permission.
    """
    statement = statement.strip()
    if not statement:
        raise MemoryError_("a memory needs a statement")
    if task is not None and task.state is not TaskState.COMPLETED:
        raise MemoryError_(
            f"{task.ref} is {task.state.value}, not COMPLETED; memory is written by "
            "verified tasks, never mid-run"
        )

    conflicts = contradictions(store, project, statement, kind)
    entry = store.add_memory(
        project.id,
        kind,
        statement,
        detail=detail,
        confidence=confidence,
        source_task_id=task.id if task else None,
        source_run_id=run_id,
        source_commit=commit or (task.base_commit if task else None),
        source_paths=paths or [],
    )
    for other in conflicts:
        # Linked rather than resolved. Which of two contradicting facts is true is
        # not something a term overlap can decide, and guessing would be the
        # confident-and-wrong failure this layer exists to avoid.
        store.add_memory_edge(entry.id, other.id, CONTRADICTS)
    return Written(memory=entry, contradicts=conflicts)


def contradictions(
    store: Store, project: Project, statement: str, kind: MemoryKind | None = None
) -> list[Memory]:
    """Live entries that appear to be about the same thing and say something else.

    Surfacing, not adjudicating (section 12.2). The test is blunt on purpose: it
    flags a pair for a person rather than deciding which is true.
    """
    query = fts_query(statement)
    if not query:
        return []
    found: list[Memory] = []
    for candidate in store.search_memory(project.id, query, limit=20):
        if kind is not None and candidate.kind is not kind:
            continue
        if candidate.statement.strip().lower() == statement.strip().lower():
            continue  # the same fact said twice is not a contradiction
        if _overlap(statement, candidate.statement) >= CONTRADICTION_OVERLAP:
            found.append(candidate)
    return found


def harvest(store: Store, project: Project, task: Task) -> list[Memory]:
    """Turn a completed task's decisions into durable memory.

    This is the main way memory is written, and it is why the layer is cheap: the
    `decision` table already holds exactly what section 12.1 says deserves
    remembering - why an approach was chosen and what was rejected - captured live
    by `RunRecorder.decision` rather than reconstructed afterwards.

    Silently does nothing for a task that is not COMPLETED, because it is called
    from the completion path and a guard that raises there would turn a policy
    into an outage.
    """
    if task.state is not TaskState.COMPLETED:
        return []

    already = {m.statement for m in store.memory_from_task(task.id)}
    checkpoint = store.latest_checkpoint(task.id)
    paths = list(checkpoint.files_changed) if checkpoint else []
    commit = (checkpoint.git_state.get("head") if checkpoint else None) or task.base_commit

    written: list[Memory] = []
    for decision in store.list_decisions(task.id):
        if decision.statement in already:
            continue
        result = remember(
            store,
            project,
            MemoryKind.DECISION,
            decision.statement,
            detail=decision.rationale,
            confidence=HARVEST_CONFIDENCE,
            task=task,
            run_id=decision.run_id,
            commit=commit,
            paths=paths,
        )
        written.append(result.memory)
        # Two decision rows can carry the same statement; the second is not new.
        already.add(decision.statement)
    return written


def revoke_for_task(store: Store, task: Task, reason: str = "") -> list[Memory]:
    """Revoke what a task taught, because the task no longer stands.

    Reverting, reopening or superseding takes the work out of the project, and the
    reasoning behind work that is no longer there is not a fact about the project
    (section 12.2). Invalidated with a reason rather than deleted.
    """
    reason = reason or f"{task.ref} was {task.state.value}; its work no longer stands"
    revoked: list[Memory] = []
    for entry in store.memory_from_task(task.id, include_invalidated=False):
        revoked.append(store.invalidate_memory(entry.id, reason))
    return revoked


def invalidate(store: Store, memory_id: int, reason: str) -> Memory:
    return store.invalidate_memory(memory_id, reason)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def search(store: Store, project: Project, query: str, limit: int = 20) -> list[Memory]:
    """Free-text search over live memory."""
    expression = fts_query(query)
    if not expression:
        return []
    return store.search_memory(project.id, expression, limit=limit)


def relevant(store: Store, project: Project, task: Task, limit: int = MAX_RELEVANT) -> list[Memory]:
    """The memory a task should be given, and nothing else.

    Two signals, because either alone misses half the answer: the words of the
    objective (what the task is about) and the files the memory came from against
    the task's declared scope (what the task will touch). A constraint recorded
    while editing `src/reports/api.py` is relevant to the next task editing it even
    when the two objectives share no vocabulary at all.
    """
    from .scope import ScopePolicy  # local: scope imports the store, and this is a leaf

    text = f"{task.title} {task.objective}"
    by_words = search(store, project, text, limit=limit * 3)

    policy = ScopePolicy.from_scope(store.list_scope(task.id))
    rules = policy.write_rules + policy.read_rules
    by_paths = [
        entry
        for entry in store.list_memory(project.id, limit=200)
        if any(rule.matches(path) for path in entry.source_paths for rule in rules)
    ]

    ranked: list[Memory] = []
    for entry in [*by_paths, *by_words]:
        if entry.source_task_id == task.id:
            # Its own conclusions are not context for itself.
            continue
        if all(entry.id != seen.id for seen in ranked):
            ranked.append(entry)
    ranked.sort(key=lambda m: m.confidence, reverse=True)
    return ranked[:limit]


def relevant_to_thread(
    store: Store, project: Project, thread: Thread, limit: int = MAX_RELEVANT
) -> list[Memory]:
    """The memory a conversation should be given, and nothing else.

    The same two signals `relevant` uses for a task, read from what a thread has
    instead of what a task declares:

        words   the recent user turns, rather than a title and objective
        paths   what the person attached, plus whatever they granted write
                access to - the conversation's equivalent of declared scope

    Only the *recent* turns are searched. A long conversation that has moved on
    should not keep pulling in memory about its first question, and the whole
    transcript as a query matches everything, which is the same as matching
    nothing.

    Kept beside `relevant` rather than generalised into one function taking a
    protocol: the two carry genuinely different inputs, and a shared signature
    would need both to pretend to have a title.
    """
    from .scope import ScopePolicy  # local: scope imports the store, and this is a leaf

    messages = store.list_messages(thread.id)
    recent = [m for m in messages if m.role is MessageRole.USER][-RECENT_TURNS:]
    text = " ".join(m.text for m in recent if m.text)
    by_words = search(store, project, text, limit=limit * 3) if text.strip() else []

    attached = {row.path for row in store.list_thread_context(thread.id)}
    policy = ScopePolicy.from_scope(store.list_thread_scope(thread.id))
    rules = policy.write_rules + policy.read_rules
    by_paths = [
        entry
        for entry in store.list_memory(project.id, limit=200)
        if any(
            path in attached or any(rule.matches(path) for rule in rules)
            for path in entry.source_paths
        )
    ]

    ranked: list[Memory] = []
    for entry in [*by_paths, *by_words]:
        if all(entry.id != seen.id for seen in ranked):
            ranked.append(entry)
    ranked.sort(key=lambda m: m.confidence, reverse=True)
    return ranked[:limit]


def as_lines(entries: list[Memory]) -> list[str]:
    """Memory rendered for a prompt, provenance included.

    The provenance is not decoration: an agent told *why* something was decided and
    *where to check* can verify it, and Risk 7 requires that it can - current code
    outranks any of this.
    """
    lines: list[str] = []
    for entry in entries:
        head = f"[{entry.kind.value.lower()}] {entry.statement}"
        if entry.detail:
            head += f" — {entry.detail}"
        provenance = []
        if entry.source_commit:
            provenance.append(f"commit {entry.source_commit[:12]}")
        if entry.source_paths:
            provenance.append(", ".join(entry.source_paths[:3]))
        if provenance:
            head += f"  ({'; '.join(provenance)})"
        lines.append(head)
    return lines
