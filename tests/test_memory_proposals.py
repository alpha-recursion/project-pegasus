"""Memory a conversation suggested, and the confirmation that makes it real.

The memory rules forbid an agent mid-run writing facts about its own work, because a
confident wrong entry poisons every future context packet. It does *not* forbid
memory originating in a conversation - a person stating something durable there
is the same act as `pegasus memory add`, and the rule's own words are that it
exists "because an agent mid-run is an unreliable narrator, not because humans
need permission".

A proposal is what separates those two. The safety property under test is
narrow and absolute: **a proposal never reaches a context packet.** Everything
else here supports that.
"""

from __future__ import annotations

import pytest

from pegasus.db.store import Store
from pegasus.enums import BlockKind, MemoryKind, MessageRole, ScopeMode
from pegasus.memory import relevant_to_thread, search
from pegasus.models import ContentBlock
from pegasus.prompt import build_conversation_prompt
from pegasus.tools import ToolGateway


@pytest.fixture
def gateway(store: Store, project, pegasus_home):
    thread = store.create_thread(project.id)
    return ToolGateway.for_thread(store, project, thread)


def propose(gateway, statement: str, why: str = "", paths: list[str] | None = None):
    return gateway.execute(
        "remember", {"statement": statement, "why": why, "paths": paths or []}
    )


# ---------------------------------------------------------------------------
# The safety property
# ---------------------------------------------------------------------------


def test_a_proposal_never_reaches_a_context_packet(gateway, store, project):
    """The rule the whole design rests on. A model suggesting something must not
    be able to feed itself that suggestion on the next turn."""
    propose(gateway, "sessions must never use cookies", "compliance")

    thread = store.thread(gateway.thread.id)
    store.append_message(
        thread.id, MessageRole.USER,
        [ContentBlock(kind=BlockKind.TEXT, text="tell me about sessions and cookies")],
    )

    assert relevant_to_thread(store, project, store.thread(thread.id)) == []
    assert "cookies" not in build_conversation_prompt(store, project, store.thread(thread.id))


def test_no_retrieval_path_returns_a_proposal(gateway, store, project):
    """Both paths into a packet are checked, not just the one the feature used.

    `list_memory` and `search_memory` are the only two ways memory reaches a
    prompt, and the filter is defaulted in *both* so a suggestion cannot arrive
    through whichever one somebody forgot about.
    """
    propose(gateway, "the exporter chokes on unicode", "found in 2026")

    assert store.list_memory(project.id) == []
    assert search(store, project, "exporter unicode") == []
    # ...but it exists, and is findable when explicitly asked for.
    assert len(store.list_memory(project.id, include_proposals=True)) == 1
    assert len(store.list_proposals(project.id)) == 1


def test_confirming_makes_it_retrievable(gateway, store, project):
    """The other half. A boundary that never opens is a feature nobody can use."""
    propose(gateway, "sessions must never use cookies", "compliance")
    proposal = store.list_proposals(project.id)[0]

    store.confirm_memory(proposal.id, by="dev")

    thread = store.thread(gateway.thread.id)
    store.append_message(
        thread.id, MessageRole.USER,
        [ContentBlock(kind=BlockKind.TEXT, text="tell me about sessions and cookies")],
    )
    packet = build_conversation_prompt(store, project, store.thread(thread.id))

    assert "sessions must never use cookies" in packet


def test_confirmation_is_attributable(gateway, store, project):
    """A fact that shapes every future context packet should carry the name of
    whoever vouched for it - the same reason a scope grant carries `granted_by`."""
    propose(gateway, "a durable fact")
    proposal = store.list_proposals(project.id)[0]

    confirmed = store.confirm_memory(proposal.id, by="dev")

    assert confirmed.confirmed_by == "dev"
    assert confirmed.confirmed_at is not None
    assert confirmed.is_confirmed
    assert not confirmed.is_proposal


def test_a_proposal_records_which_conversation_suggested_it(gateway, store, project):
    propose(gateway, "a durable fact")

    assert store.list_proposals(project.id)[0].proposed_by == gateway.thread.ref


# ---------------------------------------------------------------------------
# Discarding
# ---------------------------------------------------------------------------


def test_a_proposal_can_be_discarded(gateway, store, project):
    """The only deletion in this layer, and not an exception to "nothing is ever
    deleted" - that rule protects what the project *believed*, and a proposal was
    never believed by anybody."""
    propose(gateway, "something wrong")
    proposal = store.list_proposals(project.id)[0]

    assert store.discard_proposal(proposal.id) is True
    assert store.list_memory(project.id, include_proposals=True) == []


def test_a_confirmed_memory_cannot_be_discarded(gateway, store, project):
    """Once the project believes something, it is invalidated with a reason -
    never removed. Deleting it would silently rewrite the provenance of every
    packet that ever carried it."""
    propose(gateway, "a durable fact")
    proposal = store.list_proposals(project.id)[0]
    store.confirm_memory(proposal.id, by="dev")

    assert store.discard_proposal(proposal.id) is False
    assert len(store.list_memory(project.id)) == 1


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


def test_the_tool_says_the_proposal_is_not_yet_real(gateway):
    """The model has to tell the person to go and look, or a proposal sits
    unconfirmed forever and the feature is worse than not having it."""
    outcome = propose(gateway, "a durable fact", "because reasons")

    assert outcome.is_error is False
    assert "confirm" in outcome.content.lower()
    assert "not used" in outcome.content.lower()


def test_proposing_the_same_thing_twice_is_a_no_op(gateway, store, project):
    """A model that re-proposes every turn would fill the triage screen with
    duplicates and train the person to ignore it."""
    propose(gateway, "a durable fact")
    second = propose(gateway, "a durable fact")

    assert "already recorded" in second.content
    assert len(store.list_proposals(project.id)) == 1


def test_a_proposal_is_less_confident_than_a_harvested_fact(gateway, store, project):
    """A harvested fact came from work whose checks passed; this came from a
    conversation. The confidence should say so even after confirmation."""
    from pegasus.memory import HARVEST_CONFIDENCE

    propose(gateway, "a durable fact")

    assert store.list_proposals(project.id)[0].confidence < HARVEST_CONFIDENCE


def test_an_empty_statement_is_refused(gateway):
    assert gateway.execute("remember", {"statement": "   "}).is_error


def test_remember_is_offered_as_a_tool(gateway):
    assert "remember" in {spec.name for spec in gateway.specs()}


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_memory_written_before_v8_counts_as_confirmed(store, project):
    """Existing rows were written by `harvest` or by hand, both of which already
    carried the authority the column now records. Backfilling them as proposals
    would have silently emptied every context packet on upgrade."""
    entry = store.add_memory(project.id, MemoryKind.CONVENTION, "an older fact")

    assert entry.is_confirmed
    assert store.list_memory(project.id) == [entry]


# ---------------------------------------------------------------------------
# Reachability on a runtime provider
#
# The gap that made all of this moot: Claude Code was offered *no* PEGASUS tools
# at all, and it is the only provider that works without an API key. A
# conversation ran sixteen turns and left the memory layer empty, not because
# anything was broken but because nothing could reach it.
# ---------------------------------------------------------------------------


def test_a_runtime_provider_keeps_the_tools_only_pegasus_has(gateway):
    """Claude Code brings its own Read, Edit and Bash - offering PEGASUS's
    alongside them describes a second, worse tool set for the same jobs. But
    `remember` and `spawn_task` exist nowhere else, so withholding those made
    them unreachable."""
    runtime = {spec.name for spec in gateway.specs(runtime=True)}
    api = {spec.name for spec in gateway.specs(runtime=False)}

    assert {"remember", "spawn_task", "task_status"} <= runtime
    # ...and nothing it already does better.
    assert {"read_file", "edit_file", "terminal", "search"} & runtime == set()
    assert {"read_file", "edit_file", "terminal", "search"} <= api


def test_a_runtime_provider_is_told_the_cli_exists(store, project, gateway):
    """Its CLI has a fixed tool set and cannot be handed schemas, so the route
    that works is the shell it already has. A capability nobody is told about is
    unreachable - the same failure that left `decision` empty for the whole
    build."""
    packet = build_conversation_prompt(
        store, project, store.thread(gateway.thread.id), runtime=True
    )

    assert "pegasus memory propose" in packet
    assert gateway.thread.ref in packet


def test_an_api_provider_is_not_told_about_the_cli(store, project, gateway):
    """It has the real tools. Telling it to shell out instead would route a
    tool call around the gateway that exists to mediate it."""
    packet = build_conversation_prompt(
        store, project, store.thread(gateway.thread.id), runtime=False
    )

    assert "pegasus memory propose" not in packet
