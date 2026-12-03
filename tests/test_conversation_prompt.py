"""The context packet, for a conversation.

This is what connects the memory layer to the chat surface, and its absence was
a real hole: chat turns were being sent with no system prompt at all, so a model
answered about software in general rather than about *this* repository - with
none of the durable knowledge the memory layer exists to accumulate.

The tests here are mostly about *selectivity*. A packet that carried everything
would be the whole-repository problem one layer down, and a packet that carried
nothing is what was already there.
"""

from __future__ import annotations

import pytest

from pegasus.db.store import Store
from pegasus.enums import BlockKind, ContextKind, MemoryKind, MessageRole, ScopeMode
from pegasus.memory import RECENT_TURNS, relevant_to_thread
from pegasus.models import ContentBlock
from pegasus.prompt import ADVISORY_BOUNDARY, build_conversation_prompt, write_policy


@pytest.fixture
def thread(store: Store, project):
    return store.create_thread(project.id)


def ask(store: Store, thread, text: str):
    return store.append_message(
        thread.id, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text=text)]
    )


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------


def test_memory_reaches_a_conversation_at_all(store, project, thread):
    """The hole this closed. Before it, `relevant` took a Task and chat had no
    task, so nothing the project had learned ever reached a chat turn."""
    store.add_memory(
        project.id, MemoryKind.CONSTRAINT, "sessions must not be stored in cookies"
    )
    ask(store, thread, "how do sessions work here?")

    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert "sessions must not be stored in cookies" in packet


def test_retrieval_is_selective_not_exhaustive(store, project, thread):
    """A packet carrying every fact is the whole-repository problem one layer
    down. Relevance is what makes the layer worth having."""
    store.add_memory(
        project.id, MemoryKind.CONSTRAINT, "sessions must not be stored in cookies",
        source_paths=["auth.py"],
    )
    store.add_memory(
        project.id, MemoryKind.GOTCHA, "the invoice exporter chokes on unicode",
        source_paths=["billing/export.py"],
    )
    ask(store, thread, "how do sessions work?")

    found = relevant_to_thread(store, project, store.thread(thread.id))

    assert [m.statement for m in found] == ["sessions must not be stored in cookies"]


def test_an_attached_path_pulls_in_its_memory(store, project, thread):
    """The second signal. A constraint recorded while editing a file is relevant
    to a conversation about that file even when the words share no vocabulary -
    which is the same rule `relevant` applies to a task's declared scope.
    """
    store.add_memory(
        project.id, MemoryKind.GOTCHA, "this module is load-bearing for billing",
        source_paths=["auth.py"],
    )
    store.add_thread_context(thread.id, ContextKind.FILE, "auth.py")
    ask(store, thread, "what is going on in here")  # deliberately says nothing useful

    found = relevant_to_thread(store, project, store.thread(thread.id))

    assert [m.statement for m in found] == ["this module is load-bearing for billing"]


def test_granted_scope_pulls_in_its_memory(store, project, thread):
    """A conversation's write grants are its equivalent of a task's declared
    scope, and carry the same signal about what it is going to touch."""
    store.add_memory(
        project.id, MemoryKind.CONVENTION, "reports use the shared query builder",
        source_paths=["src/reports/api.py"],
    )
    store.grant_thread_scope(thread.id, "src/reports/**", ScopeMode.WRITE)
    ask(store, thread, "unrelated words entirely")

    found = relevant_to_thread(store, project, store.thread(thread.id))

    assert [m.statement for m in found] == ["reports use the shared query builder"]


def test_only_recent_turns_are_searched(store, project, thread):
    """A long conversation that has moved on should not keep pulling in memory
    about its first question."""
    store.add_memory(project.id, MemoryKind.GOTCHA, "kubernetes ingress is flaky")
    ask(store, thread, "tell me about kubernetes ingress")
    for i in range(RECENT_TURNS):
        ask(store, thread, f"now about invoices, question {i}")

    found = relevant_to_thread(store, project, store.thread(thread.id))

    assert found == []


def test_a_revoked_memory_never_reaches_a_conversation(store, project, thread):
    """Revoked means the project stopped believing it. Keeping it visible in the
    Memory screen is provenance; sending it to a model would be repeating a
    belief that was withdrawn."""
    entry = store.add_memory(
        project.id, MemoryKind.CONSTRAINT, "sessions must not be stored in cookies"
    )
    store.invalidate_memory(entry.id, "policy changed")
    ask(store, thread, "how do sessions work?")

    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert "cookies" not in packet


# ---------------------------------------------------------------------------
# The packet
# ---------------------------------------------------------------------------


def test_the_packet_states_that_code_outranks_memory(store, project, thread):
    """Code outranks memory, in as many words. An agent handed a remembered constraint and a
    file that disagree has to know which wins; leaving it implicit is how a
    stale entry becomes a bug."""
    store.add_memory(project.id, MemoryKind.CONSTRAINT, "something remembered")
    ask(store, thread, "something remembered")

    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert "current code always outranks" in packet.lower()


def test_attachments_come_before_memory(store, project, thread):
    """What the person chose themselves is the one section they will check to
    see whether the machine understood them, so it is read first."""
    store.add_memory(project.id, MemoryKind.CONSTRAINT, "remembered thing",
                     source_paths=["auth.py"])
    store.add_thread_context(thread.id, ContextKind.FILE, "auth.py")

    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert packet.index("What the person attached") < packet.index("has learned")


def test_an_empty_section_is_omitted_rather_than_left_blank(store, project, thread):
    """A heading with nothing under it tells the model there was nothing to say,
    which is not the same as not raising the subject."""
    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert "What the person attached" not in packet
    assert "has learned" not in packet


def test_the_write_boundary_is_explained_not_just_listed(store, project, thread):
    """The model needs to know a refusal comes from PEGASUS rather than from its
    own judgement, or it will try to work around it."""
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE)

    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert "src/**" in packet
    assert "refused by PEGASUS" in packet


def test_a_read_only_conversation_is_told_how_to_ask(store, project, thread):
    # Read-only means Auto-accept edits with nothing granted. A new chat starts
    # on Ask (v19), which can edit after asking, so it is not read-only.
    store.set_thread_permission_mode(thread.id, "auto")
    packet = build_conversation_prompt(
        store, project, store.thread(thread.id), can_write=False
    )

    assert "read the project and answer questions" in packet
    assert "grant" in packet


def test_an_advisory_model_is_never_told_pegasus_refuses_its_writes(store, project, thread):
    """On the Gemini CLI path nothing refuses a write. Telling the model PEGASUS
    would is exactly what licenses it to stop being careful."""
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE)

    packet = build_conversation_prompt(store, project, store.thread(thread.id), enforced=False)

    assert "src/**" in packet
    assert "refused by PEGASUS" not in packet
    assert ADVISORY_BOUNDARY in packet
    assert "even if a tool would let you" in packet


def test_an_advisory_model_with_no_grant_is_told_not_to_write(store, project, thread):
    packet = build_conversation_prompt(
        store, project, store.thread(thread.id), can_write=False, enforced=False
    )

    assert "do not create, edit, move or delete any file" in packet
    assert ADVISORY_BOUNDARY in packet
    assert "refused by PEGASUS" not in packet


def test_the_enforced_wording_is_untouched_by_the_advisory_one(store, project, thread):
    """Claude Code and the API path are held by a hook and the gateway; their
    packet must read exactly as it did before advisory wording existed."""
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE)
    fresh = store.thread(thread.id)

    enforced = build_conversation_prompt(store, project, fresh, enforced=True)

    assert enforced == build_conversation_prompt(store, project, fresh)
    assert ADVISORY_BOUNDARY not in enforced


def test_the_restated_policy_is_the_packets_own_section(store, project, thread):
    """A resumed Gemini turn is sent this instead of the packet, so both must say the same thing."""
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE)
    fresh = store.thread(thread.id)

    policy = write_policy(store, fresh, enforced=False)

    assert policy.startswith("## What you may change")
    assert policy in build_conversation_prompt(store, project, fresh, enforced=False)


def test_the_packet_carries_live_git_state(store, project, thread):
    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert "## Git state" in packet
    assert "branch:" in packet


def test_a_broken_repository_does_not_take_the_conversation_with_it(
    store, project, thread, monkeypatch
):
    """Git state is useful, not essential. A packet that failed to build because
    a repository was mid-rebase would make the chat unusable for the exact
    reason somebody most needs it."""
    import pegasus.gitutil as gitutil

    monkeypatch.setattr(
        gitutil, "status", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("mid-rebase"))
    )

    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert "## Git state" not in packet
    assert project.name in packet
