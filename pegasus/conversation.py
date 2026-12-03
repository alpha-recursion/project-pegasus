"""The conversation engine: the order a turn happens in, and nothing else.

The counterpart to `TaskPipeline`, and it follows the same rule - it owns no
mechanism. Persistence belongs to the store, translation to a provider client,
model choice to the registry, and (from phase 5) tool execution to the gateway.
What lives here is the sequence, because the sequence is what has to be right:

    append the user's turn
    open an assistant turn, durably, *before* anything can fail
    stream
    close that turn with whatever arrived - success or not

The second and fourth steps are the load-bearing ones. A turn that is only
written on success is a turn that vanishes exactly when somebody needs to know
what happened, which is the same reason the run layer captures on every ending
rather than only the good one.
"""

from __future__ import annotations

import hashlib
import os
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from . import attachments, config
from . import prompt as prompt_mod
from .db.store import Store
from .enums import BlockKind, MessageRole, TurnState
from .models import ContentBlock, Message, Model, Project, Thread
from .providers import (
    CancelToken,
    ChunkKind,
    ProviderUnavailable,
    StreamChunk,
    TurnRequest,
    WriteBoundary,
)
from .registry import default_model, resolve
from .runtime import RuntimeManager, thread_key
from .tiers import TierRefused
from .tools import ToolGateway

#: How much of the first user message becomes the thread's title.
TITLE_CHARS = 60

#: Output ceiling for an interactive turn. Streaming, so this can be generous -
#: the HTTP timeout that forces a small value on non-streaming requests does not
#: apply, and a truncated answer costs a whole retry.
MAX_TURN_TOKENS = 64_000

#: How many times a single turn may go round the tool loop.
#:
#: A bound rather than a timeout because the failure this prevents is a model
#: rediscovering the same denial forever, which is fast, cheap per round, and
#: unbounded in total. Reaching it ends the turn with what it has and says so -
#: the person can ask again, which is a decision they should get to make.
MAX_TOOL_ROUNDS = 12


class ConversationError(Exception):
    pass


@dataclass
class _CallResult:
    """What one model call produced, handed back to the loop that drives it."""

    blocks: list[ContentBlock] = field(default_factory=list)
    error: str | None = None
    #: The assistant row this call wrote, so a runtime's native session can be
    #: marked as having seen through it.
    seq: int | None = None
    #: The runtime finished the turn inside its own session (even a failed or
    #: stopped one), so that session has seen it and must not be sent it again.
    delivered: bool = False


@dataclass
class TurnOutcome:
    """What a turn produced, after the fact. Returned alongside the stream so a
    caller that does not care about deltas can still see the result."""

    message: Message | None = None
    blocks: list[ContentBlock] = field(default_factory=list)
    error: str | None = None
    #: How many tool calls the turn made. Zero for a read-only conversation, and
    #: the difference between "it answered" and "it went and looked".
    tool_calls: int = 0

    @property
    def ok(self) -> bool:
        return self.error is None


class ConversationEngine:
    """One project's conversations."""

    def __init__(
        self, store: Store, project: Project, runtimes: RuntimeManager | None = None
    ) -> None:
        self.store = store
        self.project = project
        #: Long-lived CLI processes, when the caller has them (the dashboard).
        #: Without one a CLI turn is a process of its own, as it always was.
        self.runtimes = runtimes

    # ---- threads ----------------------------------------------------------

    def start(self, title: str = "", model_key: str | None = None) -> Thread:
        """Open a conversation.

        A model is chosen now rather than at the first message so the picker has
        something selected on an empty thread - a dropdown reading "none" on a
        fresh conversation is a question the product should have answered.
        """
        if model_key is None:
            chosen = default_model(self.store)
            model_key = chosen.key if chosen else None
        return self.store.create_thread(self.project.id, title=title, model_key=model_key)

    def select_model(self, thread: Thread, model_key: str) -> Thread:
        """Point the thread at a different model. This is the switch.

        Nothing about the conversation changes - that is the entire feature.
        What changes is which client serializes the *existing* history for the
        next turn, and what that client is permitted to replay (see
        `ModelClient.replayable`).

        The model must exist and be enabled; it need not currently be available.
        Selecting a model whose credential is missing is a reasonable thing to do
        just before setting the credential, and refusing it here would make the
        picker lie about what is selectable.
        """
        model = self.store.find_model(model_key)
        if model is None:
            raise ConversationError(f"no model {model_key!r} in the registry")
        if not model.enabled:
            raise ConversationError(f"model {model_key!r} is disabled")
        return self.store.update_thread(thread.id, model_key=model_key)

    def select_account(self, thread: Thread, account_key: str | None) -> Thread:
        """Point the chat at another of its tier's accounts (phase 3.5c), or
        back to the tier's default with None. Manual, and only ever this: there
        is no automatic switching between accounts, on a usage limit or
        otherwise (docs/PLAN-ACCOUNTS-AND-TIERS.md §4.2).

        Refused for an account of another tier - the same seal a turn meets, so
        a chat cannot even be *pointed* across it.
        """
        from . import accounts as accounts_mod

        if account_key is None:
            return self.store.update_thread(thread.id, clear_account=True)
        account = next((a for a in accounts_mod.every_account() if a.key == account_key), None)
        if account is None:
            raise ConversationError(f"no account {account_key!r}")
        if account.provider not in accounts_mod.MULTI_ACCOUNT:
            raise ConversationError(f"{account.name} cannot be chosen per chat")
        if account.tier != self.project.tier:
            raise TierRefused(
                f"{account.name} is a {account.tier} account and this is a {self.project.tier} project."
            )
        return self.store.update_thread(thread.id, account_key=account.key)

    def starts_fresh_on(self, thread: Thread, provider: str, account_key: str) -> bool:
        """Whether the next turn on this account opens a new native session and
        so re-sends the conversation as a catch-up - the cost the UI warns about
        before a switch. False only when that account's login already holds a
        session for this chat."""
        record = self.store.provider_session(thread.id, provider, account_key)
        return not (record and record.provider_session_id)

    def switches_cache(self, thread: Thread, model_key: str) -> bool:
        """Whether selecting this model would cost a cold prompt cache.

        Surfaced rather than buried because the prompt cache is per-model: every
        switch re-reads the whole history at full price. That is a real cost of a
        feature whose whole appeal is that switching feels free, and the UI
        should be able to say so before somebody does it forty times.
        """
        return bool(thread.model_key) and thread.model_key != model_key

    # ---- turns ------------------------------------------------------------

    def say(
        self, thread: Thread, text: str, images: list[ContentBlock] | None = None
    ) -> Message:
        """Record what the person said.

        Separate from `respond` so the user's turn is durable before a provider
        is contacted at all. If the model call fails, what they typed is still
        there and can be retried without retyping.

        `images` are blocks `attachments.validate_images` already accepted; the
        engine trusts none that did not come through it.
        """
        blocks = [ContentBlock(kind=BlockKind.TEXT, text=text)] if text else []
        blocks += images or []
        message = self.store.append_message(thread.id, MessageRole.USER, blocks)
        if not thread.title:
            self.store.update_thread(
                thread.id, title=_title_from(text) if text else "Image", title_source="first"
            )
        return message

    async def respond(
        self,
        thread: Thread,
        system: str | None = None,
        show_thinking: bool = True,
        effort: str | None = None,
        gateway: ToolGateway | None = None,
        cancel: CancelToken | None = None,
        system_for: Callable[[Thread], str | None] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Run an assistant turn, falling back once on a usage limit.

        The turn itself is `_attempt`. When it fails with a usage limit and the
        chat has fallback on (pegasus/fallback.py decides), the chat is switched
        to the other vendor's model through the ordinary `select_model`, a
        SYSTEM note is written, a FALLBACK chunk is yielded, and the turn is
        attempted again - once. The second attempt is never checked, so a
        fallback can never loop. The limit error of the first attempt is held
        back while that is decided: it is stored on its row either way, and is
        only *shown live* when no fallback follows.

        `system_for` rebuilds the context packet for the new model: the packet
        differs by model (runtime, enforced boundary, shell), and the one built
        for the failed model would tell Gemini it is enforced. Without it the
        same `system` is reused.
        """
        from . import fallback as fallback_mod

        thread_id = thread.id
        held: list[StreamChunk] = []
        async for chunk in self._attempt(
            thread, system, show_thinking, effort, gateway, cancel
        ):
            if chunk.kind is ChunkKind.ERROR and fallback_mod.is_usage_limit(
                chunk.message, self._provider_of(thread_id)
            ):
                held.append(chunk)
                continue
            yield chunk
        if not held:
            return

        switch = None
        if not (cancel is not None and cancel.cancelled):
            switch = self._fallback(thread_id, held[-1].message)
        if switch is None:
            for chunk in held:
                yield chunk
            return

        thread = self.store.thread(thread_id)
        yield StreamChunk(kind=ChunkKind.FALLBACK, message=switch.note, meta=switch.as_dict())
        packet = system_for(thread) if system_for is not None else system
        async for chunk in self._attempt(
            thread, packet, show_thinking, effort, gateway, cancel
        ):
            yield chunk

    def _provider_of(self, thread_id: int) -> str | None:
        from . import fallback as fallback_mod

        thread = self.store.thread(thread_id)
        return fallback_mod.provider_of(self.store, self.store.find_model(thread.model_key or ""))

    def _fallback(self, thread_id: int, error: str) -> Any:
        """Make the switch `fallback.plan` asks for, or return None.

        Checked before switching, so a chat is never moved onto a model that
        cannot answer: the target must resolve (installed, enabled), pass the
        tier seal, and not be known to be signed out. A refusal is logged and
        the original failure is shown as it was.
        """
        from . import accounts as accounts_mod
        from . import fallback as fallback_mod
        from .obslog import get_logger

        log = get_logger("fallback")
        thread = self.store.thread(thread_id)
        failed = self.store.find_model(thread.model_key or "")
        switch, why = fallback_mod.plan(self.store, self.project, thread, failed, error)
        if switch is None:
            if thread.fallback == "on":
                log.info("fallback.skipped", why, thread=thread.ref)
            return None
        try:
            _, client = resolve(self.store, switch.to_model.key)
            account = self.account_for(client, thread)
        except (ProviderUnavailable, TierRefused) as exc:
            log.info("fallback.skipped", str(exc)[:200], thread=thread.ref)
            return None
        if account is not None and accounts_mod.peek(account.key) is False:
            log.info("fallback.skipped", f"{switch.to_model.key} is not signed in", thread=thread.ref)
            return None

        self.select_model(thread, switch.to_model.key)
        # The model that hit the limit rides on the note, so the transcript can
        # offer "Switch back" without parsing prose. Written after the failed
        # row, so it reads in order: the limit, the note, the new answer.
        self.store.append_message(
            thread.id,
            MessageRole.SYSTEM,
            [ContentBlock(kind=BlockKind.TEXT, text=switch.note)],
            model_key=switch.from_model.key,
            provider=switch.from_provider,
            stop_reason=fallback_mod.NOTE_REASON,
        )
        log.info(
            "fallback.switched",
            switch.note,
            thread=thread.ref,
            from_model=switch.from_model.key,
            to_model=switch.to_model.key,
        )
        return switch

    async def _attempt(
        self,
        thread: Thread,
        system: str | None = None,
        show_thinking: bool = True,
        effort: str | None = None,
        gateway: ToolGateway | None = None,
        cancel: CancelToken | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Run an assistant turn to completion, yielding chunks as they arrive.

        With a `gateway`, a turn is a *loop*: the model answers, and if it asked
        for tools they are executed and fed back so it can continue. Without one
        it is a single call, which is what a read-only conversation needs.

        The loop is bounded. An agent looping on a failing tool would otherwise
        spend a day's capacity discovering the same thing repeatedly - the same
        reason every run carries a budget (§18.1). Hitting the bound ends the
        turn with what it has and says so, rather than silently stopping.
        """
        thread = self.store.thread(thread.id)
        if not thread.model_key:
            raise ConversationError(f"thread {thread.ref} has no model selected")

        try:
            model, client = resolve(self.store, thread.model_key)
        except ProviderUnavailable as exc:
            # Recorded as a failed turn rather than raised past the caller: the
            # person asked a question and deserves to see the reason in the
            # transcript, where the retry button is.
            placeholder = self.store.append_message(
                thread.id,
                MessageRole.ASSISTANT,
                model_key=thread.model_key,
                state=TurnState.STREAMING,
            )
            self.store.finish_message(
                placeholder.id, [], state=TurnState.FAILED, error=str(exc)
            )
            yield StreamChunk(kind=ChunkKind.ERROR, message=str(exc))
            return

        # The tier seal (docs/PLAN-ACCOUNTS-AND-TIERS.md guardrails 2-4): which
        # account answers is decided by the *project's* tier, and a provider
        # with no account there is refused rather than run on this machine's
        # own login. Here, in the engine, so a stale tab or a direct API call
        # meets the same refusal the socket's preflight gives.
        try:
            account = self.account_for(client, thread)
        except TierRefused as exc:
            placeholder = self.store.append_message(
                thread.id, MessageRole.ASSISTANT, model_key=thread.model_key,
                provider=client.name, state=TurnState.STREAMING,
            )
            self.store.finish_message(placeholder.id, [], state=TurnState.FAILED, error=str(exc))
            yield StreamChunk(kind=ChunkKind.ERROR, message=str(exc))
            return

        # A runtime provider brings its own Read, Edit and Bash, so PEGASUS's
        # equivalents are withheld - offering both describes a second, worse tool
        # set for the same jobs. What it does *not* have an equivalent for is
        # `remember`, `spawn_task` and `task_status`, and withholding those made
        # them unreachable on the only provider that works without an API key:
        # a conversation could run sixteen turns and leave the memory layer
        # empty. `ToolSpec.pegasus_only` is that distinction.
        #
        # Scope holds through the hook on Claude Code, not the gateway. On an
        # advisory runtime (Gemini CLI) nothing holds it, so the current grants are
        # restated as instructions instead. See docs/CLAUDE-CODE-BOUNDARY.md.
        runtime = bool(model.capabilities.get("runtime"))
        specs = (
            [spec.as_dict() for spec in gateway.specs(runtime=runtime)] if gateway else []
        )
        options = (
            self._runtime_options(thread, model, cancel, client, system, account=account)
            if runtime
            else {}
        )
        if runtime and client.write_boundary is WriteBoundary.ADVISORY:
            options["write_policy"] = prompt_mod.write_policy(self.store, thread, enforced=False)
            # agy ignores the process cwd: its active workspace is its own scratch
            # folder, so without naming the repository every read of it is
            # soft-denied. Reads are open in PEGASUS unless `strict_reads` closes
            # them, and on this path nothing could re-narrow a whole-repo grant.
            roots = [] if self.store.get_setting("strict_reads", False) else [self.project.repo_path]
            # What the person attached is theirs to show the model, so it stays
            # readable even under `strict_reads`: that setting narrows the
            # repository, not a picture they just handed over.
            if attachments.has_images(self.store.list_messages(thread.id)):
                folder = attachments.thread_dir(thread.id, self.project.tier)
                folder.mkdir(parents=True, exist_ok=True)
                roots.append(str(folder))
            if roots:
                options["read_roots"] = roots
            # The deliberate override of agy's own headless write refusal. Off
            # unless a person turned it on; PEGASUS still bounds nothing here.
            if self.store.get_setting("gemini_cli_skip_permissions", False):
                options["skip_permissions"] = True
        requested_session = options.get("session_id") if options.get("same_runtime") else None
        reported_session: str | None = None

        for _ in range(MAX_TOOL_ROUNDS):
            # Filled by `_one_call` as it goes. A plain holder rather than a
            # return value because an async generator has no second channel, and
            # a sentinel yielded in-band would leave the generator suspended when
            # the caller broke out of it.
            produced = _CallResult()
            async for chunk in self._one_call(
                thread, model, client, specs, system, show_thinking, effort,
                produced, options, account_key=account.key if account else None,
            ):
                # A runtime provider reports the vendor session it used. Kept per
                # provider, so a Claude Code session and a Gemini CLI session live
                # side by side on one thread - metadata, never authority.
                session = chunk.meta.get("session_id") if chunk.meta else None
                if runtime and session and session != reported_session:
                    reported_session = session
                    self.store.record_provider_session(
                        thread.id, client.name, provider_session_id=session,
                        account_key=account.key if account else None,
                    )
                yield chunk

            replaced = bool(
                requested_session and reported_session and reported_session != requested_session
            )
            # A session that answered from a *different* id than the one resumed
            # holds only this turn's catch-up; left marked as having seen nothing,
            # the next turn brings it up to date.
            if (
                runtime
                and produced.seq is not None
                and not replaced
                and (not produced.error or produced.delivered)
            ):
                # This native session has now seen the transcript through the
                # answer it just gave, and the packet it was handed.
                self.store.record_provider_session(
                    thread.id,
                    client.name,
                    last_seen_message_seq=produced.seq,
                    context_digest=_digest(system) if system else None,
                    account_key=account.key if account else None,
                )

            if produced.error:
                return

            # A runtime provider has *already executed* its tools inside its own
            # process; the TOOL_USE blocks it returns are a record of what it
            # did, not a request. Looping on them re-runs every call through the
            # gateway and asks the model again, which is an expensive infinite
            # loop that terminates only on MAX_TOOL_ROUNDS - observed doing
            # exactly that, twelve times, for $0.31 and a duplicated answer.
            if runtime:
                return

            calls = [b for b in produced.blocks if b.kind is BlockKind.TOOL_USE]
            if not calls or gateway is None:
                return

            # Results go back as a USER turn. That is the shape every supported
            # provider expects, and it is what keeps `replayable` able to carry
            # tool traffic across a model switch unchanged.
            results: list[ContentBlock] = []
            for call in calls:
                yield StreamChunk(kind=ChunkKind.TOOL_START, block=call)
                outcome = gateway.execute(call.tool_name or "", call.tool_input or {})
                block = ContentBlock(
                    kind=BlockKind.TOOL_RESULT,
                    tool_id=call.tool_id,
                    # Carried so the UI can say "Read README.md ✓" rather than
                    # showing an anonymous tick. A result whose call scrolled out
                    # of view is unreadable without it.
                    tool_name=call.tool_name,
                    content=outcome.content,
                    is_error=outcome.is_error,
                    denied=outcome.denied,
                )
                results.append(block)
                yield StreamChunk(kind=ChunkKind.TOOL_RESULT, block=block)

            self.store.append_message(thread.id, MessageRole.USER, results)
        else:
            # The bound was reached with the model still asking for tools.
            note = (
                f"Stopped after {MAX_TOOL_ROUNDS} rounds of tool use. "
                "The turn is incomplete - ask again to continue."
            )
            self.store.append_message(
                thread.id,
                MessageRole.SYSTEM,
                [ContentBlock(kind=BlockKind.TEXT, text=note)],
            )
            yield StreamChunk(kind=ChunkKind.ERROR, message=note)

    def account_for(self, client: Any, thread: Thread | None = None) -> Any:
        """The account this project's turns on `client` answer as - the
        thread's choice, else the tier's default - or `TierRefused`. See
        `accounts.account_for_turn`, the one rule."""
        from . import accounts as accounts_mod

        return accounts_mod.account_for_turn(
            getattr(client, "name", None),
            self.project.tier,
            thread.account_key if thread is not None else None,
        )

    def _runtime_options(
        self,
        thread: Thread,
        model: Model,
        cancel: CancelToken | None,
        client: Any = None,
        system: str | None = None,
        account: Any = None,
    ) -> dict[str, Any]:
        """What a runtime provider needs that an API provider does not.

        The important item is `settings`: the `PreToolUse` hook that makes
        Claude Code ask PEGASUS before it edits or runs a shell command. Without
        it the runtime would execute its own tools against no boundary at all -
        which is precisely the hole that was once found open against this binary.
        Only Claude Code reads it; an advisory runtime ignores it (see `respond`).

        The native session is this *provider's* for this thread, whichever of
        its models answered last - both CLIs were verified to resume a session
        under a different model or effort. Switching away and back therefore
        resumes it, and `since_seq` says what it missed: the turns other models
        answered in between exist only in PEGASUS's history, and are sent as a
        catch-up rather than by replaying the whole thread. `context_refresh`
        carries the context packet when it changed since that session saw it.
        """
        from .adapters.claude_code import HOOKED_TOOLS, without_parent_session

        from . import accounts as accounts_mod
        from . import permissions as permissions_mod

        provider = getattr(client, "name", None)
        # Resolved first: the native session to resume is the one *this
        # account's* login holds. Another account's id means nothing here.
        if account is None:
            account = self.account_for(client, thread)
        record = (
            self.store.provider_session(thread.id, provider, account.key if account else None)
            if provider
            else None
        )
        native = record.provider_session_id if record else None
        same_runtime = bool(native)
        refresh = (
            system
            if same_runtime
            and system
            and record is not None
            and _digest(system) != record.context_digest
            else None
        )

        # Every value the hook needs is on its command line, not left to the
        # environment. Claude Code was observed forwarding PEGASUS_PROJECT to a
        # hook subprocess but not PEGASUS_HOME, which sent the hook to the wrong
        # database - it still refused, but for the wrong reason and against the
        # wrong scope, which is indistinguishable from working until it isn't.
        hook = [
            sys.executable, "-m", "pegasus", "scope", "hook",
            "--format", "claude-code",
            "--project", self.project.name,
            "--thread", thread.ref,
            # The project's tier home: Work's grants live in Work's database.
            "--home", str(config.tier_home(self.project.tier)),
        ]
        # *Every* argument is quoted, not only the ones containing spaces.
        #
        # The hook is delivered to Claude Code as a shell string, and on Windows
        # that shell ate the backslashes in an unquoted `--home C:\Users\...`,
        # turning the path into `C:Usersdev...`. The hook then opened the
        # default database, found no such project, and denied - which looked
        # exactly like enforcement working while actually judging nothing. Quoting
        # only what has spaces is the rule that produced that.
        quoted = " ".join(f'"{part}"' for part in hook)

        # Never the enclosing Claude Code session's identity: PEGASUS started from
        # inside one (its terminal, the desktop app) would otherwise hand this
        # CLI that session's socket and host-refreshed login, and every turn
        # failed to authenticate. Tasks always had this rule; chat did not.
        #
        # The CLI runs as one *account* (docs/PLAN-ACCOUNTS-AND-TIERS.md): its
        # own login folder via CLAUDE_CONFIG_DIR, and no environment override
        # that would answer as some other login. `respond` resolved it through
        # the tier seal; a caller that did not is resolved the same way here.
        # Until a thread can choose (phase 3.5c) it is the tier's default.
        if account is not None:
            env, _ = accounts_mod.account_env(account)
        else:
            # Only a provider with no account (never a real CLI, which always
            # has one or is refused) - and only in Personal, where
            # `account_for_turn` allows that.
            env = without_parent_session(os.environ)
        env["PEGASUS_PROJECT"] = self.project.name
        # Tells the hook this call belongs to a conversation, not a task. The two
        # are mutually exclusive; a stale PEGASUS_TASK inherited from an enclosing
        # run would otherwise judge a chat edit against someone else's scope.
        env["PEGASUS_THREAD"] = thread.ref
        env.pop("PEGASUS_TASK", None)
        env.pop("PEGASUS_RUN", None)

        options: dict[str, Any] = {
            "thread_id": thread.id,
            # What this thread's process is filed under: ids are per database.
            "runtime_key": thread_key(thread.id, self.project.tier),
            "cwd": self.project.repo_path,
            "env": env,
            "account_key": account.key if account is not None else None,
            "cancel_token": cancel,
            "session_id": native,
            "same_runtime": same_runtime,
            "since_seq": record.last_seen_message_seq if record else None,
            "context_refresh": refresh,
            "settings": {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "|".join(sorted(HOOKED_TOOLS)),
                            # Longer than a held call waits for the person. At
                            # the CLI's default (60 s) it would kill a hook still
                            # waiting, and a hook that gives no answer is "no
                            # opinion" - under bypassPermissions, an allow.
                            "hooks": [{
                                "type": "command",
                                "command": quoted,
                                "timeout": permissions_mod.HOOK_TIMEOUT_SECONDS,
                            }],
                        }
                    ]
                }
            },
            # Fixed per process: a change of mode restarts the CLI and resumes
            # the same native session, as a model or effort change does.
            "permission_mode": permissions_mod.mode_of(thread),
        }
        if self.runtimes is not None and getattr(client, "persistent", False):
            options["runtime_manager"] = self.runtimes
        return options

    async def prewarm(self, thread: Thread) -> bool:
        """Start the thread's CLI before its first message, where that CLI pays
        its startup at spawn (Claude Code). Started with the composer's defaults
        - no effort override, thinking shown - so the first turn finds it warm;
        a turn that asks for something else restarts it, resuming the session.
        """
        if self.runtimes is None or not thread.model_key:
            return False
        try:
            model, client = resolve(self.store, thread.model_key)
        except ProviderUnavailable:
            return False
        if not (model.capabilities.get("runtime") and getattr(client, "prewarm", False)):
            return False
        try:
            account = self.account_for(client, thread)
        except TierRefused:
            return False  # the turn will be refused, and say why, when it is sent
        request = TurnRequest(
            model=model,
            history=[],
            show_thinking=True,
            options=self._runtime_options(thread, model, None, client, account=account),
        )
        return await self.runtimes.prewarm(client, request)

    async def _one_call(
        self,
        thread: Thread,
        model: Model,
        client: Any,
        tools: list[dict[str, Any]],
        system: str | None,
        show_thinking: bool,
        effort: str | None,
        produced: _CallResult,
        options: dict[str, Any] | None = None,
        account_key: str | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """One model call: open a turn, stream it, close it exactly once.

        Yields chunks and fills `produced` with what the model said, so the
        caller learns the outcome without re-reading the row and without this
        generator having to be abandoned mid-iteration.

        The assistant row is created *before* the provider is contacted, in
        STREAMING state, so an exception anywhere below still leaves a turn that
        says what happened.
        """
        # Read the history *before* opening this turn's row, so the request
        # carries the conversation as it stands rather than the conversation
        # plus an empty placeholder for the answer being asked for.
        # Images get a file a CLI can open; API providers read the block's bytes.
        history = attachments.materialize(
            thread.id, self.store.list_messages(thread.id), self.project.tier
        )
        # Guardrail 5: every answer records the account that gave it.
        turn = self.store.append_message(
            thread.id,
            MessageRole.ASSISTANT,
            model_key=model.key,
            provider=client.name,
            state=TurnState.STREAMING,
            account_key=account_key,
        )
        produced.seq = turn.seq
        request = TurnRequest(
            model=model,
            history=history,
            system=system,
            tools=tools,
            max_tokens=MAX_TURN_TOKENS,
            effort=effort,
            show_thinking=show_thinking,
            options=options or {},
        )

        blocks: list[ContentBlock] = []
        text_delta: list[str] = []
        thinking_delta: list[str] = []
        usage = {"input": 0, "output": 0, "cache_read": 0}
        stop_reason: str | None = None
        error: str | None = None
        reported_cost: float | None = None

        try:
            async for chunk in client.stream(request):
                if chunk.kind is ChunkKind.TEXT_DELTA:
                    text_delta.append(chunk.text)
                elif chunk.kind is ChunkKind.THINKING_DELTA:
                    thinking_delta.append(chunk.text)
                elif chunk.kind is ChunkKind.BLOCK and chunk.block is not None:
                    blocks.append(chunk.block)
                elif chunk.kind is ChunkKind.USAGE:
                    usage = {
                        "input": chunk.input_tokens,
                        "output": chunk.output_tokens,
                        "cache_read": chunk.cache_read_tokens,
                    }
                    stop_reason = chunk.message or None
                    # A runtime that prices its own turn is believed over the
                    # registry: Claude Code's figure includes cache-creation
                    # tokens no per-token rate here can account for, and a
                    # computed price would under-report a turn by most of its
                    # cost.
                    if chunk.cost is not None:
                        reported_cost = chunk.cost
                    if chunk.meta.get("delivered"):
                        produced.delivered = True
                elif chunk.kind is ChunkKind.ERROR:
                    error = chunk.message
                yield chunk
        except Exception as exc:  # noqa: BLE001 - a turn must never take the app down
            error = f"{exc.__class__.__name__}: {exc}"
            yield StreamChunk(kind=ChunkKind.ERROR, message=error)
        finally:
            if not blocks:
                # The provider failed before assembling a message. Keep what
                # streamed: a partial answer is evidence, and showing it beats an
                # empty bubble with an error underneath.
                blocks = _from_deltas(thinking_delta, text_delta)
            self.store.finish_message(
                turn.id,
                blocks,
                state=TurnState.FAILED if error else TurnState.COMPLETED,
                stop_reason=stop_reason,
                error=error,
                input_tokens=usage["input"],
                output_tokens=usage["output"],
                cache_read_tokens=usage["cache_read"],
                cost=(
                    reported_cost
                    if reported_cost is not None
                    else model.cost_for(usage["input"], usage["output"])
                ),
            )
            produced.blocks = blocks
            produced.error = error

    async def exchange(self, thread: Thread, text: str, **kwargs) -> TurnOutcome:
        """Say something and collect the whole reply. The non-streaming path,
        for the CLI and for tests - it drives the same engine, so a bug here is
        a bug there."""
        self.say(thread, text)
        error: str | None = None
        tool_calls = 0
        async for chunk in self.respond(thread, **kwargs):
            if chunk.kind is ChunkKind.ERROR:
                error = chunk.message
            elif chunk.kind is ChunkKind.TOOL_RESULT:
                tool_calls += 1

        # The *assistant's* last word, not the transcript's: after a tool loop
        # the final row is the tool results, which is not what anybody asked for.
        answers = [
            m
            for m in self.store.list_messages(thread.id)
            if m.role is MessageRole.ASSISTANT
        ]
        message = answers[-1] if answers else None
        return TurnOutcome(
            message=message,
            blocks=list(message.content) if message else [],
            error=error,
            tool_calls=tool_calls,
        )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _title_from(text: str) -> str:
    """A thread names itself after what was first asked of it.

    Better than "New conversation" in a sidebar of twenty, and better than
    asking a model to summarize - that would spend a call and add latency to the
    first thing a person ever does with the product.
    """
    flat = " ".join(text.split())
    if len(flat) <= TITLE_CHARS:
        return flat
    return flat[: TITLE_CHARS - 1].rstrip() + "…"


def _from_deltas(thinking: list[str], text: list[str]) -> list[ContentBlock]:
    blocks: list[ContentBlock] = []
    if thinking:
        blocks.append(ContentBlock(kind=BlockKind.THINKING, text="".join(thinking)))
    if text:
        blocks.append(ContentBlock(kind=BlockKind.TEXT, text="".join(text)))
    return blocks
