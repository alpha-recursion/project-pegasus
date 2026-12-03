"""Long-lived CLI runtimes behind one PEGASUS conversation.

Driven through the real `ConversationEngine` and the real Claude Code and Gemini
CLI providers - their argv builders, encoders, parsers and usage rules - with only
the binary swapped for `fake_cli_runtime.py`, which keeps a process alive across
turns and speaks each vendor's dialect as captured from the real CLIs.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from pegasus.api import _wire_chunk
from pegasus.conversation import ConversationEngine
from pegasus.enums import MessageRole, RuntimeState
from pegasus.providers import CancelToken, ChunkKind
from pegasus.providers.claude_code import ClaudeCodeProvider
from pegasus.providers.gemini_cli import GeminiCliProvider
from pegasus.runtime import PidRegistry, RuntimeManager, RuntimeSettings

FAKE = Path(__file__).with_name("fake_cli_runtime.py")

CLAUDE = "claude-code/haiku"
SONNET = "claude-code/sonnet"
GEMINI = "gemini-cli/gemini-3.8-flash"

# The default Personal account each provider's turns run under (accounts.DEFAULTS);
# a native session is recorded per (thread, provider, account).
CLAUDE_ACCOUNT = "claude-default"
GEMINI_ACCOUNT = "gemini-default"


class FakeClaude(ClaudeCodeProvider):
    @classmethod
    def sdk_installed(cls) -> bool:
        return True

    def session_argv(self, request, resume_id):
        real = super().session_argv(request, resume_id)
        return [sys.executable, str(FAKE), "--dialect", "claude", *real[1:]]


class FakeGemini(GeminiCliProvider):
    @classmethod
    def sdk_installed(cls) -> bool:
        return True

    def session_argv(self, request, resume_id):
        real = super().session_argv(request, resume_id)
        return [sys.executable, str(FAKE), "--dialect", "agy", *real[1:]]


@pytest.fixture
def cli_log(tmp_path, monkeypatch) -> Path:
    log = tmp_path / "runtime.jsonl"
    monkeypatch.setenv("FAKE_RUNTIME_LOG", str(log))
    monkeypatch.setenv("FAKE_RUNTIME_SESSIONS", str(tmp_path / "sessions"))
    monkeypatch.delenv("FAKE_RUNTIME_CRASH_ON", raising=False)
    return log


def events(log: Path, kind: str | None = None) -> list[dict]:
    if not log.exists():
        return []
    rows = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
    return [r for r in rows if kind is None or r["event"] == kind]


@pytest.fixture
async def runtimes(tmp_path):
    manager = RuntimeManager(
        RuntimeSettings(idle_seconds=3600, max_warm=4, reap_interval=3600,
                        first_line_timeout=30, interrupt_grace=5),
        registry_path=tmp_path / "pids.json",
    )
    yield manager
    await manager.shutdown()


@pytest.fixture
def engine(store, project, runtimes, cli_log, monkeypatch):
    claude_p = store.upsert_provider("claude_code")
    gemini_p = store.upsert_provider("gemini_cli")
    cc = {"runtime": "claude_code", "effort_levels": ["low", "medium", "high"]}
    store.upsert_model(CLAUDE, claude_p.id, "Haiku", capabilities={**cc, "alias": "haiku"})
    store.upsert_model(SONNET, claude_p.id, "Sonnet", capabilities={**cc, "alias": "sonnet"})
    store.upsert_model(
        GEMINI, gemini_p.id, "Flash",
        capabilities={"runtime": "gemini_cli", "alias": "gemini-3.8-flash",
                      "effort_levels": ["low", "high"]},
    )
    clients = {"claude-code": FakeClaude(), "gemini-cli": FakeGemini()}

    import pegasus.conversation as conversation

    def fake_resolve(s, key):
        return s.model_by_key(key), clients[key.split("/")[0]]

    monkeypatch.setattr(conversation, "resolve", fake_resolve)
    return ConversationEngine(store, project, runtimes=runtimes)


async def ask(engine, thread, text, model=None, **kwargs):
    if model:
        engine.select_model(thread, model)
    return await engine.exchange(thread, text, **kwargs)


def answers(store, thread):
    return [m for m in store.list_messages(thread.id) if m.role is MessageRole.ASSISTANT]


# ---------------------------------------------------------------------------
# One process, many turns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", [CLAUDE, GEMINI])
async def test_one_process_answers_every_turn(engine, store, cli_log, model):
    thread = engine.start(model_key=model)
    for text in ("one", "two", "three"):
        outcome = await ask(engine, thread, text)
        assert outcome.ok, outcome.error

    assert len(events(cli_log, "start")) == 1
    assert len({e["pid"] for e in events(cli_log, "turn")}) == 1
    # The native session kept its own context: the third turn is its third.
    assert "#3]" in answers(store, thread)[-1].text


async def test_the_native_session_id_is_persisted_per_provider(engine, store, cli_log):
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "hello")

    session = events(cli_log, "start")[0]["session"]
    record = store.provider_session(thread.id, "claude_code", CLAUDE_ACCOUNT)
    assert record.provider_session_id == session
    assert record.last_seen_message_seq == answers(store, thread)[-1].seq


# ---------------------------------------------------------------------------
# Two providers, one conversation
# ---------------------------------------------------------------------------


async def test_claude_and_gemini_sessions_coexist_and_are_never_overwritten(
    engine, store, runtimes, cli_log
):
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "Analyze the architecture")
    claude_id = store.provider_session(thread.id, "claude_code", CLAUDE_ACCOUNT).provider_session_id

    await ask(engine, thread, "Challenge this", model=GEMINI)
    gemini_id = store.provider_session(thread.id, "gemini_cli", GEMINI_ACCOUNT).provider_session_id

    assert gemini_id and gemini_id != claude_id
    assert store.provider_session(thread.id, "claude_code", CLAUDE_ACCOUNT).provider_session_id == claude_id
    assert {s.provider for s in runtimes.live()} == {"claude_code", "gemini_cli"}


async def test_switching_back_resumes_and_sends_only_what_was_missed(engine, store, cli_log):
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "Analyze the architecture")
    await ask(engine, thread, "Challenge this", model=GEMINI)
    gemini_said = answers(store, thread)[-1].text
    await ask(engine, thread, "Refine it", model=CLAUDE)

    claude_turns = [e for e in events(cli_log, "turn") if e["model"] == "haiku"]
    assert len(claude_turns) == 2
    # Same process, same native session - it still counts its own turns.
    assert claude_turns[0]["pid"] == claude_turns[1]["pid"]
    assert claude_turns[0]["session"] == claude_turns[1]["session"]
    assert "#2]" in answers(store, thread)[-1].text

    catch_up = claude_turns[1]["input"]
    assert "Challenge this" in catch_up
    assert gemini_said in catch_up
    assert catch_up.rstrip().endswith("Refine it")
    # Not the whole transcript again: Claude already has its own first turn.
    assert "Analyze the architecture" not in catch_up


async def test_last_seen_advances_for_each_provider_separately(engine, store):
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "a")
    first = answers(store, thread)[-1].seq
    await ask(engine, thread, "b", model=GEMINI)
    second = answers(store, thread)[-1].seq

    assert store.provider_session(thread.id, "claude_code", CLAUDE_ACCOUNT).last_seen_message_seq == first
    assert store.provider_session(thread.id, "gemini_cli", GEMINI_ACCOUNT).last_seen_message_seq == second

    await ask(engine, thread, "c", model=CLAUDE)
    assert store.provider_session(thread.id, "claude_code", CLAUDE_ACCOUNT).last_seen_message_seq == (
        answers(store, thread)[-1].seq
    )
    assert store.provider_session(thread.id, "gemini_cli", GEMINI_ACCOUNT).last_seen_message_seq == second


async def test_a_resumed_turn_carries_the_context_packet_only_when_it_changed(
    engine, store, cli_log
):
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "first", system="PACKET v1")
    await ask(engine, thread, "second", system="PACKET v1")
    await ask(engine, thread, "third", system="PACKET v2 - git moved on")

    first, second, third = (e["input"] for e in events(cli_log, "turn"))
    assert "PACKET v1" in first
    assert second == "second"
    assert "[context update" in third and "PACKET v2" in third


# ---------------------------------------------------------------------------
# Restart and resume
# ---------------------------------------------------------------------------


async def test_a_model_change_restarts_the_process_and_resumes_the_same_session(
    engine, store, cli_log
):
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "one")
    await ask(engine, thread, "two", model=SONNET)

    first, second = events(cli_log, "start")
    assert second["resumed"] == first["session"]
    assert second["model"] == "sonnet"
    assert second["pid"] != first["pid"]
    assert store.provider_session(thread.id, "claude_code", CLAUDE_ACCOUNT).provider_session_id == first["session"]
    assert "#2]" in answers(store, thread)[-1].text


async def test_an_effort_change_restarts_with_resume_and_the_same_effort_does_not(
    engine, store, cli_log
):
    thread = engine.start(model_key=GEMINI)
    await ask(engine, thread, "one", effort="low")
    await ask(engine, thread, "two", effort="low")
    await ask(engine, thread, "three", effort="high")

    starts = events(cli_log, "start")
    assert len(starts) == 2
    assert starts[1]["resumed"] == starts[0]["session"]
    assert starts[1]["model"] == "gemini-3.8-flash-high"


async def test_an_idle_process_is_reaped_and_the_next_turn_resumes_it(
    engine, store, runtimes, cli_log
):
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "one")
    session = runtimes.session(thread.id, "claude_code")
    process = session.process

    assert await runtimes.reap_idle(now=session.last_activity_at + 10_000) == 1
    assert process.returncode is not None
    assert session.state is RuntimeState.STOPPED

    await ask(engine, thread, "two")
    first, second = events(cli_log, "start")
    assert second["resumed"] == first["session"]
    assert "#2]" in answers(store, thread)[-1].text


async def test_the_least_recently_used_process_is_evicted_at_the_cap(
    engine, store, runtimes, tmp_path
):
    runtimes.settings = RuntimeSettings(max_warm=2, reap_interval=3600, first_line_timeout=30)
    threads = [engine.start(model_key=CLAUDE) for _ in range(3)]
    for thread in threads:
        await ask(engine, thread, "hi")

    alive = {s.thread_id for s in runtimes.live()}
    assert alive == {threads[1].id, threads[2].id}
    oldest = runtimes.session(threads[0].id, "claude_code")
    assert oldest.state is RuntimeState.STOPPED
    # Evicted, not forgotten: the next turn resumes its native session.
    await ask(engine, threads[0], "back")
    assert "#2]" in answers(store, threads[0])[-1].text


async def test_a_crash_is_detected_and_the_next_turn_recovers_the_session(
    engine, store, runtimes, cli_log, monkeypatch
):
    monkeypatch.setenv("FAKE_RUNTIME_CRASH_ON", "2")
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "one")
    crashed = await ask(engine, thread, "two")

    assert not crashed.ok
    session = runtimes.session(thread.id, "claude_code")
    assert session.state is RuntimeState.CRASHED
    assert store.provider_session(thread.id, "claude_code", CLAUDE_ACCOUNT).provider_session_id

    recovered = await ask(engine, thread, "three")
    assert recovered.ok, recovered.error
    first, second = events(cli_log, "start")
    assert second["resumed"] == first["session"]
    # The failed turn never advanced what the session has seen, so the
    # recovered turn catches it up on the message it lost.
    assert "two" in events(cli_log, "turn")[-1]["input"]


async def test_shutdown_stops_every_process(engine, runtimes):
    for model in (CLAUDE, GEMINI):
        await ask(engine, engine.start(model_key=model), "hi")
    processes = [s.process for s in runtimes.live()]
    assert len(processes) == 2

    await runtimes.shutdown()

    assert all(p.returncode is not None for p in processes)
    assert runtimes.live() == []


# ---------------------------------------------------------------------------
# Concurrency and stopping
# ---------------------------------------------------------------------------


async def test_turns_on_one_thread_are_serialized(engine, store, runtimes, cli_log):
    thread = engine.start(model_key=CLAUDE)

    async def locked(text):
        async with runtimes.thread_lock(thread.id):
            assert runtimes.thread_busy(thread.id)
            return await ask(engine, thread, text)

    results = await asyncio.gather(locked("a"), locked("b"))
    assert all(r.ok for r in results)
    turns = events(cli_log, "turn")
    assert [t["turn"] for t in turns] == [1, 2]
    assert len({t["pid"] for t in turns}) == 1
    assert not runtimes.thread_busy(thread.id)


async def test_stopping_a_claude_turn_interrupts_it_and_keeps_the_process(
    engine, store, runtimes, cli_log
):
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "warm up")
    cancel = CancelToken()
    running = asyncio.create_task(ask(engine, thread, "please HANG", cancel=cancel))
    await _until(lambda: runtimes.session(thread.id, "claude_code").state is RuntimeState.RUNNING)
    await asyncio.sleep(0.3)

    await cancel.cancel()
    outcome = await asyncio.wait_for(running, 15)

    assert outcome.error == "Stopped at your request."
    session = runtimes.session(thread.id, "claude_code")
    assert session.alive
    after = await ask(engine, thread, "next")
    assert after.ok and "heard: next" in answers(store, thread)[-1].text
    assert len({e["pid"] for e in events(cli_log, "turn")}) == 1
    # The interrupted turn reached its result inside Claude's own session, so it
    # is not re-sent as something the session missed.
    assert events(cli_log, "turn")[-1]["input"] == "next"


async def test_stopping_a_gemini_turn_stops_the_process_and_the_next_turn_resumes(
    engine, store, runtimes, cli_log
):
    thread = engine.start(model_key=GEMINI)
    await ask(engine, thread, "warm up")
    cancel = CancelToken()
    running = asyncio.create_task(ask(engine, thread, "please HANG", cancel=cancel))
    await _until(lambda: runtimes.session(thread.id, "gemini_cli").state is RuntimeState.RUNNING)
    await asyncio.sleep(0.3)
    process = runtimes.session(thread.id, "gemini_cli").process

    await cancel.cancel()
    outcome = await asyncio.wait_for(running, 15)

    assert outcome.error == "Stopped at your request."
    assert process.returncode is not None
    await ask(engine, thread, "next")
    first, second = events(cli_log, "start")
    assert second["resumed"] == first["session"]


async def test_a_closed_socket_mid_turn_leaves_no_orphan_and_no_leftover_output(
    engine, store, runtimes, cli_log
):
    """The socket's teardown: cancel the token, then cancel the task. The turn
    must end inside the CLI, or its result would be read as the next answer."""
    thread = engine.start(model_key=CLAUDE)
    await ask(engine, thread, "warm up")
    cancel = CancelToken()
    running = asyncio.create_task(ask(engine, thread, "please HANG", cancel=cancel))
    await _until(lambda: runtimes.session(thread.id, "claude_code").state is RuntimeState.RUNNING)
    await asyncio.sleep(0.3)

    await cancel.cancel()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running

    after = await ask(engine, thread, "next question")
    assert after.ok
    # The answer is this turn's own - the third the session heard - and not the
    # stopped turn's leftover result read out of the pipe.
    reply = answers(store, thread)[-1].text
    assert reply.startswith(f"[{events(cli_log, 'start')[0]['session'][:8]}#3]")
    assert events(cli_log, "turn")[-1]["input"].rstrip().endswith("next question")
    assert runtimes.session(thread.id, "claude_code").alive
    assert len(events(cli_log, "start")) == 1


# ---------------------------------------------------------------------------
# Status and usage
# ---------------------------------------------------------------------------


async def test_lifecycle_statuses_reach_the_existing_status_contract(engine, store):
    thread = engine.start(model_key=CLAUDE)

    async def states(text):
        engine.say(store.thread(thread.id), text)
        seen = []
        async for chunk in engine.respond(store.thread(thread.id)):
            if chunk.kind is ChunkKind.STATUS and chunk.meta.get("runtime_state"):
                seen.append(chunk.meta["runtime_state"])
                wire = _wire_chunk(chunk)
                assert wire["type"] == "status" and wire["label"] and wire["state"]
        return seen

    assert await states("one") == ["STARTING", "READY", "RUNNING", "IDLE"]
    assert await states("two") == ["RUNNING", "IDLE"]


async def test_prewarm_starts_claude_before_the_first_message_and_the_turn_uses_it(
    engine, store, runtimes, cli_log
):
    thread = engine.start(model_key=CLAUDE)
    assert await engine.prewarm(thread)
    assert runtimes.session(thread.id, "claude_code").alive

    await ask(engine, thread, "hi")
    assert len(events(cli_log, "start")) == 1
    assert events(cli_log, "turn")[0]["pid"] == events(cli_log, "start")[0]["pid"]


async def test_gemini_is_never_prewarmed(engine, runtimes):
    thread = engine.start(model_key=GEMINI)
    assert not await engine.prewarm(thread)
    assert runtimes.live() == []


@pytest.mark.parametrize("model", [CLAUDE, GEMINI])
async def test_cumulative_usage_is_charged_per_turn_not_per_process(engine, store, model):
    """Claude Code's cost and agy's tokens are running totals for the process.
    Counted as reported, turn 3 would be billed for turns 1 and 2 again."""
    thread = engine.start(model_key=model)
    for text in ("one", "two", "three"):
        await ask(engine, thread, text)

    turns = answers(store, thread)
    if model == CLAUDE:
        assert [round(t.cost, 6) for t in turns] == [0.01, 0.01, 0.01]
        assert [t.input_tokens for t in turns] == [10, 10, 10]
    else:
        assert [t.input_tokens for t in turns] == [100, 100, 100]
        assert [t.output_tokens for t in turns] == [5, 5, 5]


async def test_usage_counters_restart_with_a_new_process(engine, store, runtimes):
    thread = engine.start(model_key=GEMINI)
    await ask(engine, thread, "one")
    session = runtimes.session(thread.id, "gemini_cli")
    await runtimes.reap_idle(now=session.last_activity_at + 10_000)
    await ask(engine, thread, "two")

    assert [t.input_tokens for t in answers(store, thread)] == [100, 100]


# ---------------------------------------------------------------------------
# Orphans
# ---------------------------------------------------------------------------


def test_an_orphan_left_by_a_dead_server_is_stopped(tmp_path):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        registry = PidRegistry(tmp_path / "pids.json")
        registry.add(sleeper.pid)
        entries = json.loads((tmp_path / "pids.json").read_text())["entries"]
        # Pretend its owner is long gone.
        entries[0]["owner"] = 999_999_999
        (tmp_path / "pids.json").write_text(json.dumps({"entries": entries}))

        assert registry.reap_orphans() == [sleeper.pid]
        sleeper.wait(timeout=10)
        assert json.loads((tmp_path / "pids.json").read_text())["entries"] == []
    finally:
        if sleeper.poll() is None:
            sleeper.kill()


def test_a_reused_pid_is_never_killed(tmp_path):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        path = tmp_path / "pids.json"
        path.write_text(json.dumps({"entries": [
            {"pid": sleeper.pid, "image": "claude.exe", "owner": 999_999_999, "owner_image": "python.exe"}
        ]}))
        assert PidRegistry(path).reap_orphans() == []
        assert sleeper.poll() is None
    finally:
        sleeper.kill()


def test_a_live_owners_runtime_is_left_alone(tmp_path):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        from pegasus import proc

        path = tmp_path / "pids.json"
        path.write_text(json.dumps({"entries": [
            {"pid": sleeper.pid, "image": proc.pid_image(sleeper.pid),
             "owner": owner.pid, "owner_image": proc.pid_image(owner.pid)}
        ]}))
        assert PidRegistry(path).reap_orphans() == []
        assert sleeper.poll() is None
        assert len(json.loads(path.read_text())["entries"]) == 1
    finally:
        sleeper.kill()
        owner.kill()


async def _until(predicate, timeout: float = 15.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.05)
