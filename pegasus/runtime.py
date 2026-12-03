"""Long-lived CLI processes behind conversation threads.

A CLI provider used to cost a process per turn: spawn, answer, exit. Measured
on this machine that was ~5s of Claude Code startup and ~12s of `agy` on every
message, however trivial. Both CLIs can instead take one turn per stdin line and
keep their session warm between them, which is what this module manages.

**What is kept where.** The *conversation* is PEGASUS's messages, always. Each
provider's *native session* - Claude Code's session id, agy's conversation id -
is metadata in `thread_provider_session`, one row per (thread, provider), so a
thread can hold both at once. The *process* is this module's, and is the most
disposable of the three: stopping it (idle, evicted, crashed, shut down) loses
nothing, because the next turn restarts the CLI and resumes the native session,
and anything the session has not seen is sent from PEGASUS's history.

**Who owns what.** `RuntimeManager` owns every process lifetime - start, turn,
interrupt, restart, stop, idle reaping, crash detection, shutdown. A provider
supplies only what is vendor-specific (argv, input encoding, its stream parser,
how to interrupt) and never starts or stops a long-lived process itself.

**What this does not change.** The write boundary. The process is started with
exactly the flags a one-shot turn would get - Claude Code's PreToolUse hook and
`bypassPermissions` included - built by the same provider code, and the hook
reads grants from the database on every call, so a grant revoked mid-process
still takes effect on the next tool call. Gemini CLI stays advisory, with the
current grants restated on every turn as before.

Stop semantics differ by provider: Claude Code can interrupt a turn and keep its
process; agy cannot, so its process is stopped and the next turn resumes.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config, obslog, proc
from .enums import LIVE_RUNTIME_STATES, RuntimeState
from .providers.base import ChunkKind, CliModelClient, StreamChunk, TurnRequest

log = obslog.get_logger("runtime")

#: Environment overrides, so product policy is not buried in code.
ENV_IDLE_SECONDS = "PEGASUS_RUNTIME_IDLE_SECONDS"
ENV_MAX_WARM = "PEGASUS_RUNTIME_MAX_WARM"

#: Kept by name so a person sees "Claude Code", not a registry key.
DISPLAY_NAMES: dict[str, str] = {"claude_code": "Claude Code", "gemini_cli": "Gemini CLI"}

#: Stream lines can carry a whole file a tool read; asyncio's 64 KiB default
#: would end a long-lived session on the first large one.
LINE_LIMIT = 16 * 1024 * 1024

STDERR_TAIL = 4000

Listener = Callable[[StreamChunk], Awaitable[None]]


def thread_key(thread_id: int, tier: str = "personal") -> int | str:
    """The key a thread's processes, lock and listeners are filed under.

    Thread ids are per database, and Work is a database of its own, so Personal
    thread 5 and Work thread 5 would otherwise share one CLI process - a Work
    prompt sent into a Personal session. Personal keeps the bare id, so nothing
    that existed before tiers changes; Work is `"work:<id>"`."""
    return thread_id if tier == "personal" else f"{tier}:{thread_id}"


def _in_tier(key: int | str, tier: str) -> bool:
    if tier == "personal":
        return not isinstance(key, str)
    return isinstance(key, str) and key.startswith(f"{tier}:")


def runtime_key(options: dict) -> int | str:
    """`thread_key` as the engine passed it, falling back to the bare id."""
    key = options.get("runtime_key")
    return key if key is not None else int(options["thread_id"])


@dataclass(frozen=True)
class RuntimeSettings:
    #: A warm process with no turn for this long is stopped. Its native session
    #: survives; the next turn resumes it.
    idle_seconds: float = 900.0
    #: Live processes allowed at once; the least recently used idle one is
    #: stopped to make room.
    max_warm: int = 4
    reap_interval: float = 30.0
    #: A turn whose CLI says nothing for this long is not coming.
    first_line_timeout: float = 120.0
    #: How long an interrupted turn may take to report its end before the
    #: process is stopped instead.
    interrupt_grace: float = 10.0

    @classmethod
    def from_env(cls) -> RuntimeSettings:
        base = cls()
        return cls(
            idle_seconds=_env_float(ENV_IDLE_SECONDS, base.idle_seconds),
            max_warm=max(1, int(_env_float(ENV_MAX_WARM, base.max_warm))),
        )


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning("RUNTIME_SETTING_INVALID", f"{name}={raw!r} is not a number", setting=name)
        return default


def status(label: str, state: RuntimeState, provider: str) -> StreamChunk:
    """A lifecycle status on the existing STATUS contract: the label is what a
    person reads; `runtime_state` is for anything that wants the machine name."""
    return StreamChunk(
        kind=ChunkKind.STATUS,
        message=label,
        meta={"runtime_state": state.value, "provider": provider},
    )


# ---------------------------------------------------------------------------
# One process
# ---------------------------------------------------------------------------


class ManagedAgentSession:
    """One (thread, provider) and the process currently serving it, if any."""

    def __init__(
        self,
        manager: RuntimeManager,
        client: CliModelClient,
        thread_id: int,
    ) -> None:
        self.manager = manager
        self.client = client
        self.provider = client.name
        self.thread_id = thread_id
        self.state = RuntimeState.CREATED
        self.process: asyncio.subprocess.Process | None = None
        #: What the process was started with; a turn asking for anything else
        #: restarts it (resuming the same native session).
        self.key: tuple[Any, ...] | None = None
        self.provider_session_id: str | None = None
        #: The account whose login `provider_session_id` lives in.
        self.account_key: str | None = None
        self.model: str | None = None
        self.effort: str | None = None
        #: How far into the transcript the native session had been brought when
        #: this process last took a turn. Informational; the durable value is
        #: the store's.
        self.last_seen_message_seq: int | None = None
        self.started_at: float | None = None
        self.last_activity_at = time.monotonic()
        self.turns = 0
        #: One turn at a time on one process.
        self.lock = asyncio.Lock()
        #: Set while a cancelled turn's leftovers are drained; the lock is then
        #: held by that drain, not by the turn that was cancelled.
        self.settling = False
        self._totals: dict[str, float] = {}
        self._stderr = ""
        self._stderr_task: asyncio.Task | None = None
        self._exit_task: asyncio.Task | None = None
        self._turn_active = False
        self._interrupted = False

    @property
    def name(self) -> str:
        return DISPLAY_NAMES.get(self.provider, self.client.executable or self.provider)

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None

    @property
    def alive(self) -> bool:
        return (
            self.process is not None
            and self.process.returncode is None
            and self.state in LIVE_RUNTIME_STATES
        )

    # ---- lifecycle -----------------------------------------------------------

    def adopt_account(self, account_key: str | None) -> None:
        """Forget the native session id held in memory when the account changes.

        A Claude session id exists only in the login folder that made it; the
        next process for another account must start (or resume) that account's
        own session, which the engine passes as `session_id`."""
        if account_key != self.account_key:
            self.provider_session_id = None
            self.account_key = account_key

    async def start(self, request: TurnRequest, resume_id: str | None) -> None:
        options = request.options or {}
        cwd = options.get("cwd")
        argv = self.client.session_argv(request, resume_id)
        self.state = RuntimeState.STARTING
        try:
            process = await proc.popen_async(
                argv,
                cwd=str(cwd) if cwd else None,
                # Our own pipe, never the server's stdin: the turns come from here.
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=options.get("env"),
                limit=LINE_LIMIT,
            )
        except OSError:
            self.state = RuntimeState.CRASHED
            raise
        self.process = process
        self.key = self.client.session_key(request)
        self.model = request.model.key
        self.effort = request.effort
        self.provider_session_id = resume_id or self.provider_session_id
        self.started_at = time.monotonic()
        self.last_activity_at = self.started_at
        self.turns = 0
        # Cumulative counters restart with the process.
        self._totals = {}
        self._stderr = ""
        self._stderr_task = asyncio.create_task(self._drain_stderr(process))
        self._exit_task = asyncio.create_task(self._watch_exit(process))
        self.manager.registry.add(process.pid)
        self.state = RuntimeState.READY
        log.info(
            "RUNTIME_STARTED",
            f"{self.name} process started for thread {self.thread_id}",
            provider=self.provider,
            thread_id=self.thread_id,
            pid=process.pid,
            resumed=bool(resume_id),
            argv_shape=[a if a.startswith("-") else "…" for a in argv],
        )

    async def stop(self, reason: str = "") -> None:
        """Stop the process. The native session id is kept for the next turn."""
        process = self.process
        if process is None or process.returncode is not None:
            if self.state is not RuntimeState.CRASHED:
                self.state = RuntimeState.STOPPED
            return
        self.state = RuntimeState.STOPPING
        # EOF on stdin is the CLI's own "no more turns"; the tree kill after it
        # is what guarantees nothing it started outlives it.
        try:
            if process.stdin is not None:
                process.stdin.close()
        except (OSError, RuntimeError):
            pass
        await proc.terminate_tree_async(process, grace=proc.TIMEOUT_GRACE)
        self.state = RuntimeState.STOPPED
        self.manager.registry.remove(process.pid)
        log.info(
            "RUNTIME_STOPPED",
            f"{self.name} process stopped ({reason or 'requested'})",
            provider=self.provider,
            thread_id=self.thread_id,
            pid=process.pid,
            reason=reason,
        )

    async def interrupt(self) -> None:
        """Stop the running turn. Called through `CancelToken.cancel()`.

        Where the CLI has a turn-level interrupt (Claude Code) the process keeps
        running and the turn reports its own end. Where it has none (agy), the
        process is stopped, and the next turn resumes the native session.
        """
        if not self._turn_active:
            return
        self._interrupted = True
        message = self.client.interrupt_message()
        process = self.process
        if message is not None and process is not None and process.returncode is None:
            try:
                assert process.stdin is not None
                process.stdin.write(message)
                await process.stdin.drain()
                return
            except (OSError, RuntimeError, AssertionError):
                pass
        await self.stop(reason="turn stopped")

    async def _drain_stderr(self, process: asyncio.subprocess.Process) -> None:
        # Drained continuously: a CLI that fills an unread stderr pipe blocks.
        if process.stderr is None:
            return
        try:
            while chunk := await process.stderr.read(4096):
                self._stderr = (self._stderr + chunk.decode("utf-8", "replace"))[-STDERR_TAIL:]
        except (OSError, ValueError):
            pass

    async def _watch_exit(self, process: asyncio.subprocess.Process) -> None:
        returncode = await process.wait()
        self.manager.registry.remove(process.pid)
        if process is not self.process:
            return
        if self.state in (RuntimeState.STOPPING, RuntimeState.STOPPED):
            return
        self.state = RuntimeState.CRASHED
        log.warning(
            "RUNTIME_CRASHED",
            f"{self.name} exited unexpectedly with {returncode}",
            provider=self.provider,
            thread_id=self.thread_id,
            pid=process.pid,
            returncode=returncode,
            stderr_tail=self._stderr[-500:],
        )
        await self.manager.notify(
            self.thread_id,
            status(
                f"{self.name} stopped unexpectedly - it will resume on your next message",
                RuntimeState.CRASHED,
                self.provider,
            ),
        )

    # ---- one turn ------------------------------------------------------------

    async def run_turn(self, request: TurnRequest, warm: bool) -> AsyncIterator[StreamChunk]:
        """Send one turn and stream it to its result. The caller holds `lock`."""
        process = self.process
        assert process is not None and process.stdin is not None and process.stdout is not None
        options = request.options or {}
        cancel = options.get("cancel_token")
        parser = self.client.new_parser()
        if hasattr(parser, "account_key"):
            parser.account_key = options.get("account_key")
        self.last_seen_message_seq = options.get("since_seq")
        self._interrupted = False
        self._turn_active = True
        self.state = RuntimeState.RUNNING
        self.last_activity_at = time.monotonic()
        if cancel is not None:
            cancel.attach(self)
        yield status("Working", RuntimeState.RUNNING, self.provider)

        try:
            try:
                process.stdin.write(self.client.encode_turn(self.client.turn_text(request)))
                await process.stdin.drain()
            except (OSError, RuntimeError):
                self.state = RuntimeState.CRASHED
                yield StreamChunk(
                    kind=ChunkKind.ERROR,
                    message=f"{self.name} was not accepting input; it will restart on your next message",
                )
                return

            first = True
            while True:
                if first:
                    raw = await asyncio.wait_for(
                        process.stdout.readline(), self.manager.settings.first_line_timeout
                    )
                    first = False
                else:
                    raw = await process.stdout.readline()
                if not raw:
                    break
                for chunk in parser.feed(raw.decode("utf-8", "replace")):
                    # Claude Code announces "Starting" on every turn; on a warm
                    # process that is not true, and the session id it carries
                    # also arrives on USAGE.
                    if warm and chunk.kind is ChunkKind.STATUS and chunk.message == "Starting":
                        continue
                    yield chunk
                if parser.saw_result:
                    break
        except asyncio.TimeoutError:
            yield StreamChunk(
                kind=ChunkKind.ERROR,
                message=(
                    f"{self.name} produced no output within "
                    f"{self.manager.settings.first_line_timeout:.0f}s"
                ),
            )
            await self.stop(reason="no output")
            return
        except (asyncio.CancelledError, GeneratorExit):
            # The reader went away mid-turn (Stop, a closed tab). The turn must
            # still end inside the CLI, or its leftover output would be read as
            # the *next* turn's answer. The drain holds the lock until it has.
            self.settling = True
            self.manager.settle(self, parser)
            raise
        finally:
            self._turn_active = False
            if cancel is not None:
                cancel.detach()

        session = getattr(parser, "native_session_id", None)
        if session:
            self.provider_session_id = session

        if not parser.saw_result:
            # EOF: the process ended mid-turn.
            try:
                await asyncio.wait_for(process.wait(), proc.REAP_TIMEOUT)
            except asyncio.TimeoutError:
                pass
            if self._interrupted:
                if self.state is not RuntimeState.STOPPED:
                    self.state = RuntimeState.STOPPED
                yield StreamChunk(kind=ChunkKind.ERROR, message="Stopped at your request.")
            else:
                self.state = RuntimeState.CRASHED
                yield StreamChunk(
                    kind=ChunkKind.ERROR,
                    message=self.client.classify_failure(
                        process.returncode if process.returncode is not None else -1,
                        self._stderr,
                        getattr(parser, "tail", ""),
                    ),
                )
            # What did arrive is still the turn's record. Usage without a result
            # is not a running total, so it is passed through undiffed.
            for chunk in parser.finish():
                if chunk.kind is ChunkKind.ERROR:
                    continue
                if chunk.kind is ChunkKind.USAGE:
                    chunk = self._stamp(chunk)
                yield chunk
            return

        for chunk in parser.finish():
            if chunk.kind is ChunkKind.ERROR and self._interrupted:
                chunk = StreamChunk(kind=ChunkKind.ERROR, message="Stopped at your request.")
            elif chunk.kind is ChunkKind.USAGE:
                # `delivered`: the CLI reached its result line, so its native
                # session holds this turn even if the turn failed or was stopped.
                chunk = self._stamp(self._per_turn(chunk), delivered=True)
            yield chunk

        self.turns += 1
        self.last_activity_at = time.monotonic()
        self.state = RuntimeState.IDLE
        yield status("Ready", RuntimeState.IDLE, self.provider)

    def _per_turn(self, chunk: StreamChunk) -> StreamChunk:
        """A running total becomes this turn's share of it.

        Which fields are running totals is the provider's statement, because it
        differs: Claude Code's cost is cumulative and its tokens are not; agy's
        tokens are cumulative and it reports no cost. A counter that went *down*
        was reset inside the CLI, so its value is this turn's alone.
        """
        values: dict[str, float | None] = {
            "input": chunk.input_tokens,
            "output": chunk.output_tokens,
            "cache_read": chunk.cache_read_tokens,
            "cost": chunk.cost,
        }
        for name in self.client.cumulative_usage:
            value = values.get(name)
            if value is None:
                continue
            previous = self._totals.get(name, 0)
            values[name] = value - previous if value >= previous else value
            self._totals[name] = value
        return dataclasses.replace(
            chunk,
            input_tokens=int(values["input"] or 0),
            output_tokens=int(values["output"] or 0),
            cache_read_tokens=int(values["cache_read"] or 0),
            cost=values["cost"],
        )

    def _stamp(self, chunk: StreamChunk, delivered: bool = False) -> StreamChunk:
        """Every USAGE names the native session, even on a warm turn whose
        stream never repeated it."""
        meta = dict(chunk.meta)
        if self.provider_session_id:
            meta["session_id"] = self.provider_session_id
        if delivered:
            meta["delivered"] = True
        return dataclasses.replace(chunk, meta=meta)


# ---------------------------------------------------------------------------
# Every process
# ---------------------------------------------------------------------------


class RuntimeManager:
    """Owns every long-lived CLI process this server starts. One per app."""

    def __init__(
        self, settings: RuntimeSettings | None = None, registry_path: Path | None = None
    ) -> None:
        self.settings = settings or RuntimeSettings()
        self.registry = PidRegistry(registry_path or config.home() / "runtime-pids.json")
        self._sessions: dict[tuple[int, str], ManagedAgentSession] = {}
        self._thread_locks: dict[int, asyncio.Lock] = {}
        self._listeners: dict[int, set[Listener]] = {}
        self._background: set[asyncio.Task] = set()
        self._reaper: asyncio.Task | None = None
        self._closed = False

    # ---- lookups ---------------------------------------------------------------

    def session(self, thread_id: int, provider: str) -> ManagedAgentSession | None:
        return self._sessions.get((thread_id, provider))

    def sessions(self) -> list[ManagedAgentSession]:
        return list(self._sessions.values())

    def live(self) -> list[ManagedAgentSession]:
        return [s for s in self._sessions.values() if s.alive]

    def thread_lock(self, thread_id: int) -> asyncio.Lock:
        """One turn per thread, across providers and across tabs. A thread's
        turns are a sequence; two in flight would interleave its transcript."""
        return self._thread_locks.setdefault(thread_id, asyncio.Lock())

    def thread_busy(self, thread_id: int) -> bool:
        lock = self._thread_locks.get(thread_id)
        return lock is not None and lock.locked()

    def _session_for(self, client: CliModelClient, thread_id: int) -> ManagedAgentSession:
        key = (thread_id, client.name)
        session = self._sessions.get(key)
        if session is None:
            session = ManagedAgentSession(self, client, thread_id)
            self._sessions[key] = session
        else:
            # The registry may hand out a fresh client instance per turn; the
            # newest one is what builds this turn's argv.
            session.client = client
        return session

    # ---- turns -------------------------------------------------------------------

    async def turn(self, client: CliModelClient, request: TurnRequest) -> AsyncIterator[StreamChunk]:
        """Run one turn on this thread's process for `client`, starting or
        restarting it first if needed. Yields the turn's chunks, lifecycle
        statuses included."""
        if self._closed:
            yield StreamChunk(kind=ChunkKind.ERROR, message="PEGASUS is shutting down.")
            return
        options = request.options or {}
        thread_id = runtime_key(options)
        session = self._session_for(client, thread_id)
        stored_resume = options.get("session_id") if options.get("same_runtime") else None

        await session.lock.acquire()
        try:
            wanted = client.session_key(request)
            warm = session.alive and session.key == wanted
            if not warm:
                if session.alive:
                    yield status(
                        f"Restarting {session.name} with the new model settings",
                        RuntimeState.STOPPING,
                        client.name,
                    )
                    await session.stop(reason="settings changed")
                session.adopt_account(options.get("account_key"))
                resume_id = session.provider_session_id or stored_resume
                await self._make_room(exclude=session)
                yield status(
                    f"Resuming {session.name} session" if resume_id else f"Starting {session.name}",
                    RuntimeState.STARTING,
                    client.name,
                )
                try:
                    await session.start(request, resume_id)
                except OSError as exc:
                    yield StreamChunk(
                        kind=ChunkKind.ERROR,
                        message=f"could not start {client.executable}: {exc}",
                    )
                    return
                yield status(f"{session.name} ready", RuntimeState.READY, client.name)
            async for chunk in session.run_turn(request, warm=warm):
                yield chunk
        finally:
            if not session.settling:
                session.lock.release()

    async def prewarm(self, client: CliModelClient, request: TurnRequest) -> bool:
        """Start a thread's process before its first message, where that CLI's
        startup is paid at spawn. Never waits behind a running turn."""
        if not (client.persistent and client.prewarm) or self._closed:
            return False
        thread_id = runtime_key(request.options or {})
        session = self._session_for(client, thread_id)
        if session.lock.locked() or session.alive:
            return False
        options = request.options or {}
        session.adopt_account(options.get("account_key"))
        resume_id = session.provider_session_id or (
            options.get("session_id") if options.get("same_runtime") else None
        )
        async with session.lock:
            if session.alive:
                return False
            await self._make_room(exclude=session)
            try:
                await session.start(request, resume_id)
            except OSError as exc:
                log.warning(
                    "RUNTIME_PREWARM_FAILED",
                    f"could not prewarm {session.name}: {exc}",
                    provider=client.name,
                    thread_id=thread_id,
                )
                return False
        await self.notify(
            thread_id, status(f"{session.name} ready", RuntimeState.READY, client.name)
        )
        return True

    def settle(self, session: ManagedAgentSession, parser: Any) -> None:
        """Finish a turn whose reader went away, in the background.

        Interrupt it (if not already), read its output to the end so none of it
        is mistaken for the next turn's, and release the session's lock. A CLI
        that does not end the turn within the grace period is stopped instead.
        """

        async def drain() -> None:
            try:
                process = session.process
                message = session.client.interrupt_message()
                if process is not None and process.returncode is None and message is not None:
                    if not session._interrupted:
                        session._interrupted = True
                        try:
                            assert process.stdin is not None
                            process.stdin.write(message)
                            await process.stdin.drain()
                        except (OSError, RuntimeError, AssertionError):
                            pass
                    try:
                        await asyncio.wait_for(
                            _read_to_result(process, parser), self.settings.interrupt_grace
                        )
                        if process.returncode is None and parser.saw_result:
                            session.state = RuntimeState.IDLE
                            session.last_activity_at = time.monotonic()
                            return
                    except (asyncio.TimeoutError, OSError, ValueError):
                        pass
                await session.stop(reason="turn abandoned")
            finally:
                session.settling = False
                if session.lock.locked():
                    session.lock.release()

        self._spawn(drain())

    # ---- capacity, idleness, shutdown -----------------------------------------

    async def _make_room(self, exclude: ManagedAgentSession) -> None:
        """Keep live processes within `max_warm` by stopping the least recently
        used idle one. A process mid-turn is never evicted; if every one is
        busy the cap is exceeded briefly rather than refusing a turn."""
        live = [s for s in self.live() if s is not exclude]
        while len(live) >= self.settings.max_warm:
            idle = [s for s in live if not s.lock.locked()]
            if not idle:
                log.warning(
                    "RUNTIME_CAP_EXCEEDED",
                    f"{len(live) + 1} live runtimes, cap {self.settings.max_warm}: all busy",
                )
                return
            victim = min(idle, key=lambda s: s.last_activity_at)
            async with victim.lock:
                await victim.stop(reason="evicted (least recently used)")
            live.remove(victim)

    async def reap_idle(self, now: float | None = None) -> int:
        """Stop every warm process idle longer than `idle_seconds`."""
        now = time.monotonic() if now is None else now
        stopped = 0
        for session in self.live():
            if session.lock.locked():
                continue
            if now - session.last_activity_at < self.settings.idle_seconds:
                continue
            async with session.lock:
                if session.alive:
                    await session.stop(reason="idle")
                    stopped += 1
        return stopped

    def start(self) -> None:
        """Begin idle reaping. Called once the event loop is running."""
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap_loop())

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.reap_interval)
            try:
                await self.reap_idle()
            except Exception as exc:  # noqa: BLE001 - the reaper must keep running
                log.error("RUNTIME_REAP_FAILED", str(exc), error_type=type(exc).__name__)

    def tier_busy(self, tier: str) -> bool:
        """Whether any chat of `tier` has a turn running right now."""
        return any(
            lock.locked() for key, lock in self._thread_locks.items() if _in_tier(key, tier)
        )

    async def stop_tier(self, tier: str) -> int:
        """Stop and forget every process of `tier`'s chats - before that tier's
        data is deleted, so no CLI keeps its login folder open or writes into a
        folder that is about to vanish. Personal keys are bare ids, so this is
        only ever asked of Work."""
        doomed = [(k, s) for k, s in self._sessions.items() if _in_tier(k[0], tier)]
        await asyncio.gather(*(s.stop(reason="tier wiped") for _, s in doomed), return_exceptions=True)
        for key, _ in doomed:
            self._sessions.pop(key, None)
        for key in [k for k in self._thread_locks if _in_tier(k, tier)]:
            self._thread_locks.pop(key, None)
        return len(doomed)

    async def stop_threads(self, keys: list[int | str]) -> int:
        """Stop and forget the processes of these chats (by `thread_key`), whose
        project was just removed: an idle CLI must not outlive its records."""
        wanted = set(keys)
        doomed = [(k, s) for k, s in self._sessions.items() if k[0] in wanted]
        await asyncio.gather(*(s.stop(reason="project removed") for _, s in doomed), return_exceptions=True)
        for key, _ in doomed:
            self._sessions.pop(key, None)
        for key in wanted:
            self._thread_locks.pop(key, None)
        return len(doomed)

    async def shutdown(self) -> None:
        """Stop every process this manager started. Nothing is waited on."""
        self._closed = True
        if self._reaper is not None:
            self._reaper.cancel()
        for task in list(self._background):
            task.cancel()
        await asyncio.gather(
            *(s.stop(reason="shutdown") for s in self._sessions.values()),
            return_exceptions=True,
        )

    # ---- status outside a turn --------------------------------------------------

    def subscribe(self, thread_id: int, listener: Listener) -> Callable[[], None]:
        """Hear lifecycle changes that happen between turns (a crash, a prewarm)."""
        self._listeners.setdefault(thread_id, set()).add(listener)

        def unsubscribe() -> None:
            self._listeners.get(thread_id, set()).discard(listener)

        return unsubscribe

    async def notify(self, thread_id: int, chunk: StreamChunk) -> None:
        for listener in list(self._listeners.get(thread_id, ())):
            try:
                await listener(chunk)
            except Exception:  # noqa: BLE001 - a closed socket must not break the runtime
                pass

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.create_task(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)


async def _read_to_result(process: asyncio.subprocess.Process, parser: Any) -> None:
    assert process.stdout is not None
    while not parser.saw_result:
        raw = await process.stdout.readline()
        if not raw:
            return
        parser.feed(raw.decode("utf-8", "replace"))


# ---------------------------------------------------------------------------
# Orphans
# ---------------------------------------------------------------------------


class PidRegistry:
    """The pids of live runtimes, on disk, so a server that died uncleanly can
    have its CLIs stopped by the next one.

    Rarely needed: a CLI whose stdin pipe closes exits on its own once its
    current turn ends. The case this covers is the turn in flight when the
    server died - an agent still editing the repository with nobody reading.

    Best effort by design. Each entry records the process image and the owning
    server's pid and image, and cleanup refuses anything whose image no longer
    matches (the pid was reused) or whose owner is still running (another
    dashboard's runtime).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._owner: tuple[int, str | None] | None = None

    def _read(self) -> list[dict[str, Any]]:
        try:
            blob = json.loads(self.path.read_text(encoding="utf-8"))
            return [e for e in blob.get("entries", []) if isinstance(e, dict)]
        except (OSError, ValueError, AttributeError):
            return []

    def _write(self, entries: list[dict[str, Any]]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"entries": entries}), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    def add(self, pid: int) -> None:
        # The image lookup is a subprocess; never on the turn's path.
        def record() -> None:
            if self._owner is None:
                self._owner = (os.getpid(), proc.pid_image(os.getpid()))
            image = proc.pid_image(pid)
            if image is None:
                return
            entries = [e for e in self._read() if e.get("pid") != pid]
            entries.append(
                {"pid": pid, "image": image, "owner": self._owner[0], "owner_image": self._owner[1]}
            )
            self._write(entries)

        try:
            asyncio.get_running_loop().run_in_executor(None, record)
        except RuntimeError:
            record()

    def remove(self, pid: int) -> None:
        entries = self._read()
        kept = [e for e in entries if e.get("pid") != pid]
        if len(kept) != len(entries):
            self._write(kept)

    def reap_orphans(self) -> list[int]:
        """Stop runtimes a dead server left behind. Returns the pids stopped."""
        stopped: list[int] = []
        kept: list[dict[str, Any]] = []
        for entry in self._read():
            pid, owner = int(entry.get("pid") or 0), int(entry.get("owner") or 0)
            if owner and owner != os.getpid() and entry.get("owner_image"):
                if proc.pid_image(owner) == entry.get("owner_image"):
                    kept.append(entry)
                    continue
            if pid and proc.pid_image(pid) == entry.get("image"):
                if proc.terminate_pid_tree(pid):
                    stopped.append(pid)
        self._write(kept)
        if stopped:
            log.info(
                "RUNTIME_ORPHANS_STOPPED",
                f"stopped {len(stopped)} CLI runtime(s) left by a previous server",
                pids=stopped,
            )
        return stopped
