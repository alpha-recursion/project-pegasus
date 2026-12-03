"""The conversation layer's durable half (schema v5).

These tests state the rules the pivot depends on. The load-bearing one is that
PEGASUS owns conversation continuity: a transcript must survive its model, its
provider, and the registry row that described either. Everything else here
follows from that.

The engine, the router and the provider adapters are tested elsewhere; this
module is about what is *stored*, because a wrong answer here is a wrong answer
that persists.
"""

from __future__ import annotations

import pytest

from pegasus.db.store import NotFound, Store
from pegasus.enums import (
    MODEL_BOUND_BLOCKS,
    BlockKind,
    ContextKind,
    MessageRole,
    ModelSource,
    TurnState,
)
from pegasus.models import ContentBlock


@pytest.fixture
def provider_id(store: Store) -> int:
    row = store.conn.execute(
        "INSERT INTO provider (name, account_label, created_at) "
        "VALUES ('anthropic', 'default', datetime('now')) RETURNING id"
    ).fetchone()
    store.conn.commit()
    return int(row[0])


@pytest.fixture
def model(store: Store, provider_id: int):
    return store.upsert_model(
        "claude-opus-5",
        provider_id,
        "Claude Opus 5",
        context_window=1_000_000,
        input_price=5.0,
        output_price=25.0,
        capabilities={"tools": True, "vision": True, "reasoning": True},
    )


@pytest.fixture
def thread(store: Store, project, model):
    return store.create_thread(project.id, title="First", model_key=model.key)


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


def test_threads_and_tasks_allocate_refs_independently(store: Store, project):
    """C-001 and T-001 coexist.

    They are different objects with different lifetimes, so one allocator for
    both would make the first conversation on a project with three tasks be
    called C-004 - which reads as if three conversations had been deleted.
    """
    task = store.create_task(project.id, "some work")
    first = store.create_thread(project.id)
    second = store.create_thread(project.id)

    assert task.ref == "T-001"
    assert (first.ref, second.ref) == ("C-001", "C-002")


def test_a_patch_leaves_untouched_fields_alone(store: Store, thread):
    """Selecting a model must not clear a title somebody set in another tab.

    The dashboard is one of several writers - a second tab, the CLI - so a PATCH
    that wrote every column would silently revert whatever it did not know about.
    """
    store.update_thread(thread.id, title="Renamed")
    after = store.update_thread(thread.id, model_key="claude-sonnet-5")

    assert after.title == "Renamed"
    assert after.model_key == "claude-sonnet-5"


def test_archiving_hides_a_thread_without_destroying_it(store: Store, project, thread):
    """Same rule as everywhere else in PEGASUS: nothing is deleted to tidy up."""
    store.update_thread(thread.id, archived=True)

    assert store.list_threads(project.id) == []
    assert [t.ref for t in store.list_threads(project.id, include_archived=True)] == [
        thread.ref
    ]
    assert store.thread(thread.id).is_archived

    store.update_thread(thread.id, archived=False)
    assert [t.ref for t in store.list_threads(project.id)] == [thread.ref]


def test_deleting_a_thread_takes_its_messages_with_it(store: Store, thread):
    """A message with no thread is unreachable, so the cascade is the schema's
    job rather than every caller's."""
    store.append_message(thread.id, MessageRole.USER)
    assert store.delete_thread(thread.id) is True
    assert store.conn.execute("SELECT COUNT(*) FROM message").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Messages and the normalized format
# ---------------------------------------------------------------------------


def test_every_block_kind_survives_a_round_trip(store: Store, thread):
    """The normalized format is the thing model switching rests on.

    If a block cannot be stored and read back unchanged, then a conversation
    cannot be replayed to a second provider - which is the entire feature. Every
    kind is exercised because the one that is never tested is the one that gets
    dropped by a careless `from_row`.
    """
    blocks = [
        ContentBlock(kind=BlockKind.TEXT, text="hello"),
        ContentBlock(kind=BlockKind.THINKING, text="reasoning", meta={"sig": "abc"}),
        ContentBlock(
            kind=BlockKind.TOOL_USE,
            tool_id="t1",
            tool_name="read_file",
            tool_input={"path": "src/app.py"},
        ),
        ContentBlock(kind=BlockKind.TOOL_RESULT, tool_id="t1", content="print(1)"),
        ContentBlock(kind=BlockKind.CODE, text="print(1)", language="python"),
        ContentBlock(kind=BlockKind.IMAGE, media_type="image/png", data="iVBOR"),
        ContentBlock(kind=BlockKind.FILE, media_type="application/pdf", path="/tmp/a.pdf"),
    ]
    message = store.append_message(thread.id, MessageRole.ASSISTANT, blocks)

    read_back = store.message(message.id).content
    assert [b.kind for b in read_back] == [b.kind for b in blocks]
    assert read_back == blocks


def test_a_transcript_outlives_the_model_registry_row(store: Store, thread, model):
    """Deleting a model must never rewrite what a past conversation says.

    `model_key` is a plain string with no foreign key for exactly this reason -
    the same call the `log` table makes with `task_ref`. A cascade here would
    quietly turn "Opus answered this" into "nothing answered this".
    """
    message = store.append_message(
        thread.id,
        MessageRole.ASSISTANT,
        [ContentBlock(kind=BlockKind.TEXT, text="hi")],
        model_key=model.key,
        provider="anthropic",
    )

    store.conn.execute("DELETE FROM model WHERE key = ?", (model.key,))
    store.conn.commit()

    after = store.message(message.id)
    assert after.model_key == "claude-opus-5"
    assert after.provider == "anthropic"
    assert store.find_model("claude-opus-5") is None


def test_sequence_numbers_are_dense_and_ordered(store: Store, thread):
    """Messages are read back in the order they were said.

    The allocator lives on the thread row and moves in the same transaction as
    the insert, so a user sending while a tool result lands cannot produce two
    turns claiming the same position.
    """
    for i in range(5):
        role = MessageRole.USER if i % 2 == 0 else MessageRole.ASSISTANT
        store.append_message(thread.id, role, [ContentBlock(kind=BlockKind.TEXT, text=str(i))])

    messages = store.list_messages(thread.id)
    assert [m.seq for m in messages] == [1, 2, 3, 4, 5]
    assert [m.text for m in messages] == ["0", "1", "2", "3", "4"]


def test_listing_after_a_sequence_returns_only_what_is_new(store: Store, thread):
    """What the websocket needs: everything since the client last heard."""
    for i in range(4):
        store.append_message(thread.id, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text=str(i))])

    assert [m.seq for m in store.list_messages(thread.id, after_seq=2)] == [3, 4]


def test_a_failed_turn_is_still_recorded(store: Store, thread, model):
    """Every ending is recorded, not just the good one.

    A turn that vanishes because the provider errored is the one most worth
    diagnosing, and a transcript with a gap where an answer should be is how a
    user loses trust in the whole thing. This mirrors the rule the run layer
    already follows for agents that die.
    """
    started = store.append_message(
        thread.id, MessageRole.ASSISTANT, model_key=model.key, state=TurnState.STREAMING
    )
    assert store.message(started.id).state is TurnState.STREAMING

    failed = store.finish_message(
        started.id,
        [ContentBlock(kind=BlockKind.TEXT, text="partial answer before the error")],
        state=TurnState.FAILED,
        error="provider returned 500",
        input_tokens=12,
        output_tokens=3,
    )

    assert failed.state is TurnState.FAILED
    assert failed.error == "provider returned 500"
    # What did arrive is kept: a partial answer is evidence, not noise.
    assert failed.text == "partial answer before the error"
    assert failed.input_tokens == 12


def test_text_reads_prose_and_nothing_else(store: Store, thread):
    """`text` is for titles, search and logs - so it must not concatenate a
    tool's arguments or the model's reasoning into what looks like speech."""
    message = store.append_message(
        thread.id,
        MessageRole.ASSISTANT,
        [
            ContentBlock(kind=BlockKind.THINKING, text="the user probably means X"),
            ContentBlock(kind=BlockKind.TEXT, text="Here is the answer."),
            ContentBlock(kind=BlockKind.TOOL_USE, tool_name="read_file", tool_input={"path": "a"}),
        ],
    )

    assert message.text == "Here is the answer."
    assert len(message.blocks(BlockKind.THINKING)) == 1


def test_thinking_is_declared_model_bound(store: Store):
    """The set a serializer consults before replaying to a different model.

    Stated as data rather than as an `if` inside one provider adapter, because
    every adapter has to make the same decision and a second copy of this rule
    would be the one that goes stale.
    """
    assert BlockKind.THINKING in MODEL_BOUND_BLOCKS
    assert BlockKind.TEXT not in MODEL_BOUND_BLOCKS
    assert BlockKind.TOOL_USE not in MODEL_BOUND_BLOCKS


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------


def test_usage_sums_the_whole_conversation(store: Store, thread, model):
    for _ in range(3):
        m = store.append_message(thread.id, MessageRole.ASSISTANT, model_key=model.key)
        store.finish_message(
            m.id,
            [ContentBlock(kind=BlockKind.TEXT, text="x")],
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=80,
            cost=model.cost_for(100, 50),
        )

    usage = store.thread_usage(thread.id)
    assert usage["turns"] == 3
    assert usage["input_tokens"] == 300
    assert usage["output_tokens"] == 150
    assert usage["cache_read_tokens"] == 240
    assert usage["cost"] == pytest.approx(3 * model.cost_for(100, 50))


def test_a_model_with_no_prices_costs_zero_rather_than_guessing(store: Store, provider_id):
    """An unpriced model shows no money, not an invented number. A wrong figure
    presented as a cost is worse than an absent one."""
    free = store.upsert_model("local-llama", provider_id, "Local Llama")
    assert free.cost_for(1_000_000, 1_000_000) == 0.0


def test_cost_is_per_million_tokens(store: Store, model):
    assert model.cost_for(1_000_000, 0) == pytest.approx(5.0)
    assert model.cost_for(0, 1_000_000) == pytest.approx(25.0)


# ---------------------------------------------------------------------------
# Model registry
# ---------------------------------------------------------------------------


def test_configuration_beats_detection(store: Store, provider_id):
    """The rule the rest of PEGASUS already follows, applied to models.

    A person who set a price or a context window is not told otherwise by the
    next upgrade's shipped defaults.
    """
    store.upsert_model("m", provider_id, "Shipped default", input_price=5.0)
    store.upsert_model(
        "m", provider_id, "What the operator says", input_price=99.0, source=ModelSource.CONFIGURED
    )

    store.upsert_model("m", provider_id, "Shipped default again", input_price=5.0)

    after = store.model_by_key("m")
    assert after.display_name == "What the operator says"
    assert after.input_price == 99.0
    assert after.source is ModelSource.CONFIGURED


def test_discovery_refreshes_a_builtin(store: Store, provider_id):
    """The other half of the same rule: nothing an operator chose is at stake,
    so a newer description wins."""
    store.upsert_model("m", provider_id, "Old name", context_window=200_000)
    store.upsert_model(
        "m", provider_id, "New name", context_window=1_000_000, source=ModelSource.DISCOVERED
    )

    after = store.model_by_key("m")
    assert after.display_name == "New name"
    assert after.context_window == 1_000_000


def test_disabling_a_model_survives_a_refresh(store: Store, provider_id, model):
    """`enabled` is an operator's choice, not a property of the model.

    Re-running discovery after an upgrade must not silently re-enable something
    somebody turned off - that is the setting quietly undoing itself.
    """
    store.set_model_enabled(model.key, False)
    store.upsert_model(model.key, provider_id, "Claude Opus 5", source=ModelSource.DISCOVERED)

    assert store.model_by_key(model.key).enabled is False
    assert [m.key for m in store.list_models(enabled_only=True)] == []
    assert [m.key for m in store.list_models()] == [model.key]


def test_capabilities_are_data_the_ui_can_read(store: Store, model):
    """The frontend asks the backend what a model can do.

    A hardcoded list in React drifts on every provider release and is the thing
    §8 of the product direction rules out explicitly.
    """
    assert store.model_by_key(model.key).capabilities == {
        "tools": True,
        "vision": True,
        "reasoning": True,
    }


def test_an_unknown_model_is_an_error_not_a_none(store: Store):
    with pytest.raises(NotFound):
        store.model_by_key("no-such-model")
    assert store.find_model("no-such-model") is None


# ---------------------------------------------------------------------------
# Attached context
# ---------------------------------------------------------------------------


def test_attaching_the_same_path_twice_is_one_attachment(store: Store, thread):
    """Same rule as `task_context`: a person adding the same file twice means
    one attachment, not two."""
    store.add_thread_context(thread.id, ContextKind.FILE, "src/app.py", label="first")
    store.add_thread_context(thread.id, ContextKind.FILE, "src/app.py", label="second")

    rows = store.list_thread_context(thread.id)
    assert len(rows) == 1
    assert rows[0].label == "second"


def test_context_detaches(store: Store, thread):
    store.add_thread_context(thread.id, ContextKind.DIRECTORY, "src/")
    assert store.remove_thread_context(thread.id, "src/") is True
    assert store.remove_thread_context(thread.id, "src/") is False
    assert store.list_thread_context(thread.id) == []
