"""The conversation engine: the order a turn happens in.

The rules here are about what survives failure and what survives a model
change. Both are invisible when everything works, which is exactly why they are
tested rather than observed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pegasus.conversation import ConversationEngine, ConversationError
from pegasus.db.store import Store
from pegasus.enums import BlockKind, MessageRole, ModelSource, TurnState
from pegasus.models import ContentBlock
from pegasus.providers import ProviderUnavailable

from fake_provider import ExplodingClient, ScriptedClient


@pytest.fixture
def engine(store: Store, project, monkeypatch):
    """An engine whose provider is scripted.

    `resolve` is patched rather than the registry seeded with a real provider:
    what is under test is the engine's sequence, and pointing it at a fake client
    is the smallest way to hold everything else still.
    """
    provider = store.upsert_provider("scripted")
    store.upsert_model(
        "scripted-1",
        provider.id,
        "Scripted One",
        input_price=1.0,
        output_price=2.0,
        max_output=4096,
        source=ModelSource.BUILTIN,
    )
    store.upsert_model(
        "scripted-2",
        provider.id,
        "Scripted Two",
        input_price=10.0,
        output_price=20.0,
        max_output=4096,
        source=ModelSource.BUILTIN,
    )

    client = ScriptedClient()
    import pegasus.conversation as conversation

    def fake_resolve(s, key):
        return s.model_by_key(key), client

    monkeypatch.setattr(conversation, "resolve", fake_resolve)
    eng = ConversationEngine(store, project)
    eng.test_client = client  # type: ignore[attr-defined]
    return eng


# ---------------------------------------------------------------------------
# A turn's durability
# ---------------------------------------------------------------------------


async def test_a_completed_turn_stores_what_was_said(engine, store):
    engine.test_client.script = ["Here is the answer."]
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "what is 2+2?")

    assert outcome.ok
    messages = store.list_messages(thread.id)
    assert [m.role for m in messages] == [MessageRole.USER, MessageRole.ASSISTANT]
    assert messages[0].text == "what is 2+2?"
    assert messages[1].text == "Here is the answer."
    assert messages[1].state is TurnState.COMPLETED


async def test_what_the_person_typed_survives_a_provider_failure(engine, store):
    """The user's turn is recorded before a provider is contacted, so a failed
    call never costs somebody their question."""
    engine.test_client.fail_with = "provider returned 503"
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "an expensive question to retype")

    messages = store.list_messages(thread.id)
    assert messages[0].role is MessageRole.USER
    assert messages[0].text == "an expensive question to retype"


async def test_a_failed_turn_is_recorded_rather_than_missing(engine, store):
    """A transcript with a gap where an answer should be is how a user stops
    trusting the product. The failure is a turn, with the reason on it."""
    engine.test_client.fail_with = "provider returned 503"
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "q")

    assert outcome.ok is False
    assistant = store.list_messages(thread.id)[-1]
    assert assistant.state is TurnState.FAILED
    assert "503" in assistant.error


async def test_partial_output_is_kept_when_a_turn_fails(engine, store):
    """What did arrive is evidence. Showing it beats an empty bubble with an
    error underneath, and it is what makes a truncation diagnosable."""
    engine.test_client.fail_with = "connection reset"
    engine.test_client.partial_before_failing = "I was halfway through explaining"
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "q")

    assistant = store.list_messages(thread.id)[-1]
    assert assistant.state is TurnState.FAILED
    assert assistant.text == "I was halfway through explaining"


async def test_an_sdk_that_raises_does_not_take_the_turn_with_it(engine, store, monkeypatch):
    """A provider SDK throwing something unforeseen is a different failure from
    one reporting an API error, and the engine has to survive both."""
    import pegasus.conversation as conversation

    client = ExplodingClient(partial_before_failing="partial text")
    monkeypatch.setattr(
        conversation, "resolve", lambda s, key: (s.model_by_key(key), client)
    )
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "q")

    assert outcome.ok is False
    assistant = store.list_messages(thread.id)[-1]
    assert assistant.state is TurnState.FAILED
    assert "RuntimeError" in assistant.error
    assert assistant.text == "partial text"


async def test_an_unavailable_provider_becomes_a_failed_turn(store, project, monkeypatch):
    """The person asked a question and deserves the reason in the transcript,
    where the retry is - not as an exception three frames up."""
    import pegasus.conversation as conversation

    provider = store.upsert_provider("scripted")
    store.upsert_model("scripted-1", provider.id, "Scripted One")

    def unavailable(s, key):
        raise ProviderUnavailable("no credential: set SCRIPTED_KEY")

    monkeypatch.setattr(conversation, "resolve", unavailable)
    engine = ConversationEngine(store, project)
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "q")

    assert outcome.ok is False
    assistant = store.list_messages(thread.id)[-1]
    assert assistant.state is TurnState.FAILED
    assert "SCRIPTED_KEY" in assistant.error


async def test_a_thread_with_no_model_refuses_rather_than_guessing(store, project):
    """Answering as a model nobody selected would make the transcript say
    something untrue about who spoke."""
    engine = ConversationEngine(store, project)
    thread = store.create_thread(project.id)  # no model

    with pytest.raises(ConversationError):
        async for _ in engine.respond(thread):
            pass


# ---------------------------------------------------------------------------
# Model switching - the feature
# ---------------------------------------------------------------------------


async def test_switching_model_keeps_the_conversation(engine, store):
    """The whole point. Same thread, same history, different model answering."""
    engine.test_client.script = ["first answer", "second answer"]
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "first question")
    engine.select_model(thread, "scripted-2")
    await engine.exchange(store.thread(thread.id), "second question")

    messages = store.list_messages(thread.id)
    assert [m.text for m in messages] == [
        "first question",
        "first answer",
        "second question",
        "second answer",
    ]
    # Each turn records who actually answered it.
    assert messages[1].model_key == "scripted-1"
    assert messages[3].model_key == "scripted-2"


async def test_the_second_model_receives_the_earlier_turns(engine, store):
    """Context preservation, asserted on what the client was actually handed
    rather than on what the transcript says afterwards."""
    engine.test_client.script = ["a1", "a2"]
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "remember: the answer is 42")
    engine.select_model(thread, "scripted-2")
    await engine.exchange(store.thread(thread.id), "what was the answer?")

    handed_over = engine.test_client.requests[-1]
    assert handed_over.model.key == "scripted-2"
    texts = [m.text for m in handed_over.history if m.text]
    assert "remember: the answer is 42" in texts
    assert "a1" in texts


async def test_switching_drops_the_first_models_thinking(engine, store):
    """Thinking is bound to the model that produced it. The transcript keeps it;
    the *other* model never sees it."""
    engine.test_client.thinking = "internal reasoning"
    engine.test_client.script = ["a1", "a2"]
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "q1")
    stored = store.list_messages(thread.id)[-1]
    assert stored.blocks(BlockKind.THINKING), "the fake should have produced thinking"

    engine.select_model(thread, "scripted-2")
    await engine.exchange(store.thread(thread.id), "q2")

    # Asserted on the serialized body, which is what the model would have seen.
    # Asserting on the request alone would pass for a client that never filtered.
    sent = engine.test_client.bodies[-1]
    replayed = [kind for m in sent["messages"] for kind in m["content"]]
    # The stored transcript still has it...
    assert store.list_messages(thread.id)[1].blocks(BlockKind.THINKING)
    # ...and the second model was not shown it.
    assert BlockKind.THINKING.value not in replayed


async def test_switching_back_restores_the_original_reasoning(engine, store):
    """Dropping happens at serialization, so the return trip is lossless. A
    store that dropped on write would make this silently impossible."""
    engine.test_client.thinking = "internal reasoning"
    engine.test_client.script = ["a1", "a2", "a3"]
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "q1")
    engine.select_model(thread, "scripted-2")
    await engine.exchange(store.thread(thread.id), "q2")
    engine.select_model(thread, "scripted-1")
    await engine.exchange(store.thread(thread.id), "q3")

    sent = engine.test_client.bodies[-1]
    assert sent["model"] == "scripted-1"
    # The first answer goes back out with its reasoning intact.
    assert [BlockKind.THINKING.value, BlockKind.TEXT.value] in [
        m["content"] for m in sent["messages"]
    ]


def test_selecting_an_unknown_model_is_refused(engine):
    thread = engine.start(model_key="scripted-1")
    with pytest.raises(ConversationError):
        engine.select_model(thread, "no-such-model")


def test_a_disabled_model_cannot_be_selected(engine, store):
    store.set_model_enabled("scripted-2", False)
    thread = engine.start(model_key="scripted-1")

    with pytest.raises(ConversationError):
        engine.select_model(thread, "scripted-2")


def test_an_unavailable_model_can_still_be_selected(engine, store):
    """Selecting a model just before setting its credential is reasonable.
    Refusing here would make the picker lie about what is selectable."""
    thread = engine.start(model_key="scripted-1")
    after = engine.select_model(thread, "scripted-2")
    assert after.model_key == "scripted-2"


def test_a_switch_is_reported_as_a_cold_cache(engine):
    """The prompt cache is per-model, so every switch re-reads the history at
    full price. That is a real cost of a feature that feels free, and the UI
    should be able to say so."""
    thread = engine.start(model_key="scripted-1")

    assert engine.switches_cache(thread, "scripted-2") is True
    assert engine.switches_cache(thread, "scripted-1") is False


# ---------------------------------------------------------------------------
# Bookkeeping
# ---------------------------------------------------------------------------


async def test_cost_is_priced_from_the_model_that_answered(engine, store):
    """Not from the thread's currently selected model - those differ the moment
    somebody switches, and billing a past turn at a new model's rate would make
    the total wrong retroactively."""
    engine.test_client.usage = (1_000_000, 1_000_000, 0)
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "q")
    engine.select_model(thread, "scripted-2")

    first = store.list_messages(thread.id)[1]
    assert first.cost == pytest.approx(1.0 + 2.0)  # scripted-1's prices


async def test_usage_accumulates_across_a_switch(engine, store):
    engine.test_client.script = ["a1", "a2"]
    engine.test_client.usage = (100, 50, 10)
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "q1")
    engine.select_model(thread, "scripted-2")
    await engine.exchange(store.thread(thread.id), "q2")

    usage = store.thread_usage(thread.id)
    assert usage["input_tokens"] == 200
    assert usage["output_tokens"] == 100
    assert usage["cache_read_tokens"] == 20


def test_a_thread_names_itself_after_the_first_question(engine, store):
    """Better than "New conversation" in a sidebar of twenty, and it costs no
    model call - which would add latency to the first thing anybody ever does."""
    thread = engine.start()
    engine.say(thread, "Why does the auth middleware drop the session cookie?")

    assert store.thread(thread.id).title.startswith("Why does the auth middleware")


def test_a_long_first_question_is_truncated_visibly(engine, store):
    thread = engine.start()
    engine.say(thread, "word " * 100)

    title = store.thread(thread.id).title
    assert len(title) <= 60
    assert title.endswith("…")


def test_an_explicit_title_is_not_overwritten(engine, store):
    thread = engine.start(title="Auth investigation")
    engine.say(thread, "some question")

    assert store.thread(thread.id).title == "Auth investigation"


# ---------------------------------------------------------------------------
# The tool loop
# ---------------------------------------------------------------------------


@pytest.fixture
def gateway(store, project, pegasus_home):
    """A gateway factory bound to whichever thread a test is using."""
    from pegasus.tools import ToolGateway

    def build(thread):
        return ToolGateway.for_thread(store, project, store.thread(thread.id))

    return build


async def test_without_a_gateway_a_turn_is_a_single_call(engine, store):
    """A read-only conversation must not pay for a tool loop it cannot use."""
    engine.test_client.tool_rounds = [[("read_file", {"path": "README.md"})]]
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "q")

    assert outcome.tool_calls == 0
    # The model asked for a tool and nothing executed it, so the turn simply
    # ends - it does not hang, and it does not silently invent a result.
    assert len(engine.test_client.requests) == 1


async def test_a_tool_call_is_executed_and_fed_back(engine, store, project, gateway):
    """The loop: the model asks, the gateway runs it, the model sees the result
    and answers."""
    (Path(project.repo_path) / "README.md").write_text("the answer is 42", encoding="utf-8")
    engine.test_client.tool_rounds = [[("read_file", {"path": "README.md"})]]
    engine.test_client.script = ["It says 42."]
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "what does the readme say?", gateway=gateway(thread))

    assert outcome.tool_calls == 1
    assert outcome.message.text == "It says 42."
    # Two model calls: one that asked for the tool, one that answered with it.
    assert len(engine.test_client.requests) == 2
    # The second call carried the tool result.
    second = engine.test_client.requests[1]
    assert any(
        b.kind is BlockKind.TOOL_RESULT and "42" in (b.content or "")
        for m in second.history
        for b in m.content
    )


async def test_the_transcript_records_the_tool_traffic(engine, store, project, gateway):
    (Path(project.repo_path) / "README.md").write_text("x", encoding="utf-8")
    engine.test_client.tool_rounds = [[("read_file", {"path": "README.md"})]]
    engine.test_client.script = ["done"]
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "q", gateway=gateway(thread))

    kinds = [[b.kind for b in m.content] for m in store.list_messages(thread.id)]
    assert [BlockKind.TOOL_USE] in kinds
    assert [BlockKind.TOOL_RESULT] in kinds


async def test_a_denied_tool_reaches_the_model_as_a_result(engine, store, project, gateway):
    """A denial is an answer, not an exception. The model has to be able to read
    it and say what it needs, rather than the turn dying."""
    engine.test_client.tool_rounds = [
        [("write_file", {"path": "forbidden.py", "content": "x"})]
    ]
    engine.test_client.script = ["I need write access to do that."]
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "edit it", gateway=gateway(thread))

    assert outcome.ok
    assert outcome.message.text == "I need write access to do that."
    result = next(
        b
        for m in store.list_messages(thread.id)
        for b in m.content
        if b.kind is BlockKind.TOOL_RESULT
    )
    assert result.is_error
    assert "grant" in (result.content or "").lower()


async def test_several_rounds_run_in_order(engine, store, project, gateway):
    (Path(project.repo_path) / "a.txt").write_text("one", encoding="utf-8")
    (Path(project.repo_path) / "b.txt").write_text("two", encoding="utf-8")
    engine.test_client.tool_rounds = [
        [("read_file", {"path": "a.txt"})],
        [("read_file", {"path": "b.txt"})],
    ]
    engine.test_client.script = ["Both read."]
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "read both", gateway=gateway(thread))

    assert outcome.tool_calls == 2
    assert len(engine.test_client.requests) == 3


async def test_parallel_calls_in_one_round_all_run(engine, store, project, gateway):
    """One assistant message may ask for several tools. All of their results go
    back together, which is what every provider expects."""
    (Path(project.repo_path) / "a.txt").write_text("one", encoding="utf-8")
    (Path(project.repo_path) / "b.txt").write_text("two", encoding="utf-8")
    engine.test_client.tool_rounds = [
        [("read_file", {"path": "a.txt"}), ("read_file", {"path": "b.txt"})]
    ]
    engine.test_client.script = ["Read both."]
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "q", gateway=gateway(thread))

    assert outcome.tool_calls == 2
    results = [
        m for m in store.list_messages(thread.id)
        if m.content and m.content[0].kind is BlockKind.TOOL_RESULT
    ]
    assert len(results) == 1, "both results belong in one message"
    assert len(results[0].content) == 2


async def test_the_loop_is_bounded(engine, store, project, gateway):
    """A model rediscovering the same denial forever is fast, cheap per round,
    and unbounded in total - which is exactly the shape a budget exists to
    stop."""
    from pegasus.conversation import MAX_TOOL_ROUNDS

    engine.test_client.tool_rounds = [
        [("read_file", {"path": "nope.txt"})] for _ in range(MAX_TOOL_ROUNDS + 5)
    ]
    thread = engine.start(model_key="scripted-1")

    outcome = await engine.exchange(thread, "loop forever", gateway=gateway(thread))

    assert len(engine.test_client.requests) == MAX_TOOL_ROUNDS
    assert outcome.error is not None
    assert "rounds" in outcome.error


async def test_hitting_the_bound_says_so_in_the_transcript(engine, store, project, gateway):
    """Stopping silently would look like the model losing interest."""
    from pegasus.conversation import MAX_TOOL_ROUNDS

    engine.test_client.tool_rounds = [
        [("read_file", {"path": "nope.txt"})] for _ in range(MAX_TOOL_ROUNDS + 2)
    ]
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "q", gateway=gateway(thread))

    last = store.list_messages(thread.id)[-1]
    assert last.role is MessageRole.SYSTEM
    assert "incomplete" in last.text


async def test_a_runtime_provider_is_never_looped_on(engine, store, project, gateway):
    """A runtime provider has *already executed* its tools.

    The TOOL_USE blocks Claude Code returns are a record of what it did, not a
    request. Looping on them re-runs every call through PEGASUS's gateway and
    asks the model again - an expensive loop that ends only at MAX_TOOL_ROUNDS.
    Observed doing exactly that against the real binary: twelve rounds, $0.31,
    and an answer repeated twelve times.
    """
    store.upsert_model(
        "runtime-1",
        store.upsert_provider("scripted").id,
        "Runtime One",
        capabilities={"runtime": "claude_code", "alias": "opus"},
    )
    engine.test_client.tool_rounds = [[("Read", {"file_path": "a.txt"})]]
    thread = engine.start(model_key="runtime-1")

    outcome = await engine.exchange(thread, "q", gateway=gateway(thread))

    # Exactly one call to the runtime, and no gateway execution at all.
    assert len(engine.test_client.requests) == 1
    assert outcome.tool_calls == 0


async def test_a_runtime_provider_is_offered_only_what_it_lacks(engine, store, project, gateway):
    """It brings its own Read, Edit and Bash, so PEGASUS's are withheld -
    offering both describes a second, worse tool set for the same jobs.

    But it is offered the ones nothing else has. Withholding *those* is what made
    `remember` and `spawn_task` unreachable on the only provider that works
    without an API key, and a sixteen-turn conversation left the memory layer
    empty as a result.
    """
    store.upsert_model(
        "runtime-1",
        store.upsert_provider("scripted").id,
        "Runtime One",
        capabilities={"runtime": "claude_code"},
    )
    thread = engine.start(model_key="runtime-1")

    await engine.exchange(thread, "q", gateway=gateway(thread))

    offered = {tool["name"] for tool in engine.test_client.requests[0].tools}
    assert {"remember", "spawn_task", "task_status"} <= offered
    assert {"read_file", "edit_file", "terminal"} & offered == set()


async def test_a_runtime_session_is_remembered_for_the_next_turn(engine, store):
    """Vendor session ids are implementation metadata: they let the next turn on
    the same runtime continue instead of re-sending the conversation. They are
    never the source of truth, which is why the messages are stored regardless.

    Kept per provider (`thread_provider_session`), not on the thread, so another
    provider's session can never overwrite it.
    """
    from pegasus.providers import ChunkKind as CK
    from pegasus.providers.base import StreamChunk as SC

    store.upsert_model(
        "runtime-1",
        store.upsert_provider("scripted").id,
        "Runtime One",
        capabilities={"runtime": "claude_code"},
    )
    thread = engine.start(model_key="runtime-1")

    original = engine.test_client.stream

    async def with_session(request):
        async for chunk in original(request):
            if chunk.kind is CK.USAGE:
                yield SC(kind=CK.USAGE, meta={"session_id": "sess-abc"})
            else:
                yield chunk

    engine.test_client.stream = with_session
    await engine.exchange(thread, "q")

    record = store.provider_session(thread.id, "scripted")
    assert record is not None and record.provider_session_id == "sess-abc"
    answer = [m for m in store.list_messages(thread.id) if m.role.value == "ASSISTANT"][-1]
    assert record.last_seen_message_seq == answer.seq


async def test_an_advisory_runtime_is_handed_the_grants_as_they_stand_now(engine, store):
    """Nothing enforces an advisory runtime's writes, so the instruction is all
    there is - and it must describe this turn's grants, not the session's first.
    A revocation that never reached the model would leave it believing it may
    still edit."""
    from pegasus.enums import ScopeMode
    from pegasus.providers import WriteBoundary

    store.upsert_model(
        "runtime-1",
        store.upsert_provider("scripted").id,
        "Runtime One",
        capabilities={"runtime": "gemini_cli"},
    )
    engine.test_client.write_boundary = WriteBoundary.ADVISORY
    thread = engine.start(model_key="runtime-1")

    store.grant_thread_scope(thread.id, "notes/**", ScopeMode.WRITE)
    await engine.exchange(thread, "first")
    store.revoke_thread_scope(thread.id, "notes/**", ScopeMode.WRITE)
    await engine.exchange(thread, "second")

    first, second = (r.options["write_policy"] for r in engine.test_client.requests)
    assert "notes/**" in first
    assert "notes/**" not in second
    assert "do not create, edit, move or delete any file" in second


async def test_an_advisory_runtime_may_read_the_repository_unless_reads_are_strict(
    engine, store, project
):
    """agy's active workspace is its own scratch folder, not the cwd, so the
    repository has to be named or every read of it is refused. Reads are open in
    PEGASUS by default; `strict_reads` closes them, and a whole-repository grant
    on a path that cannot re-narrow it would quietly reopen them."""
    from pegasus.providers import WriteBoundary

    store.upsert_model(
        "runtime-1",
        store.upsert_provider("scripted").id,
        "Runtime One",
        capabilities={"runtime": "gemini_cli"},
    )
    engine.test_client.write_boundary = WriteBoundary.ADVISORY
    thread = engine.start(model_key="runtime-1")

    await engine.exchange(thread, "open")
    store.set_setting("strict_reads", True)
    await engine.exchange(thread, "strict")

    opened, strict = (r.options for r in engine.test_client.requests)
    assert opened["read_roots"] == [project.repo_path]
    assert "read_roots" not in strict


async def test_a_hooked_runtime_is_held_by_its_hook_not_handed_a_policy(engine, store):
    from pegasus.providers import WriteBoundary

    store.upsert_model(
        "runtime-1",
        store.upsert_provider("scripted").id,
        "Runtime One",
        capabilities={"runtime": "claude_code"},
    )
    engine.test_client.write_boundary = WriteBoundary.HOOK
    thread = engine.start(model_key="runtime-1")

    await engine.exchange(thread, "q")

    options = engine.test_client.requests[0].options
    assert "write_policy" not in options
    assert "read_roots" not in options
    assert options["settings"]["hooks"]["PreToolUse"]


async def test_a_runtime_never_inherits_an_enclosing_claude_session(engine, store, monkeypatch):
    """Started from inside Claude Code (its terminal, the desktop app), PEGASUS
    inherits that session's socket and host-refreshed login. Handed on, they made
    every chat turn fail with "OAuth session expired". A credential the person
    set themselves still passes."""
    from pegasus.providers import WriteBoundary

    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent-session")
    monkeypatch.setenv("CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH", "1")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the-person's-own")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    store.upsert_model(
        "runtime-1",
        store.upsert_provider("scripted").id,
        "Runtime One",
        capabilities={"runtime": "claude_code"},
    )
    engine.test_client.write_boundary = WriteBoundary.HOOK
    thread = engine.start(model_key="runtime-1")

    await engine.exchange(thread, "q")

    env = engine.test_client.requests[0].options["env"]
    assert "CLAUDECODE" not in env
    assert "CLAUDE_CODE_SESSION_ID" not in env
    assert "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "the-person's-own"
    assert env["ANTHROPIC_API_KEY"] == "sk-test"
    assert env["PEGASUS_THREAD"] == thread.ref
    assert "PATH" in env or "Path" in env


async def test_tool_traffic_survives_a_model_switch(engine, store, project, gateway):
    """Tool blocks are not model-bound, so a conversation where one model looked
    something up and another explains it is the ordinary case."""
    (Path(project.repo_path) / "a.txt").write_text("content", encoding="utf-8")
    engine.test_client.tool_rounds = [[("read_file", {"path": "a.txt"})]]
    engine.test_client.script = ["first answer", "second answer"]
    thread = engine.start(model_key="scripted-1")

    await engine.exchange(thread, "q1", gateway=gateway(thread))
    engine.select_model(thread, "scripted-2")
    await engine.exchange(store.thread(thread.id), "q2", gateway=gateway(thread))

    sent = engine.test_client.bodies[-1]
    replayed = [kind for m in sent["messages"] for kind in m["content"]]
    assert BlockKind.TOOL_USE.value in replayed
    assert BlockKind.TOOL_RESULT.value in replayed
