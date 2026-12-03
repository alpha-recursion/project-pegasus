"""The contract every model provider implements.

The conversation engine holds a `ModelClient` and knows nothing else about the
vendor behind it. That is the whole point: a thread's continuity lives in
PEGASUS's own `message` rows, so changing which client answers the next turn
changes nothing about the conversation.

What a subclass provides is deliberately small - four things:

    catalog()     which models it serves, as shipped defaults
    available()   whether it could actually answer right now
    to_wire()     normalized history  ->  this vendor's request shape
    stream()      run one turn, yielding chunks as they arrive

Everything that must *not* vary between providers lives here as concrete code,
for the same reason `AgentRunner` owns capture and scope rather than each
adapter: a rule implemented twice is a rule that will be implemented differently.
The rule that matters most is `replayable()`.
"""

from __future__ import annotations

import os
import shutil
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar

from ..enums import MODEL_BOUND_BLOCKS, BlockKind, MessageRole
from ..models import ContentBlock, Message, Model


class ProviderError(Exception):
    """A provider could not answer. Carries what a person can act on."""


class ProviderUnavailable(ProviderError):
    """The provider cannot be used at all: SDK missing, or no credential.

    Separate from `ProviderError` because the two lead to different places. An
    unavailable provider is a setup problem a person fixes once; a failed turn is
    something they retry. Collapsing them would put "install the SDK" in a
    transcript next to "the model was overloaded".
    """


class AuthKind(StrEnum):
    """Where a provider's authority to answer comes from.

    The distinction is structural, not cosmetic. An API provider is authorized
    by an exported credential this process can read; a CLI provider is
    authorized by a session held *inside a binary we only invoke*, which no
    environment variable describes. Collapsing them is what produced a picker
    telling somebody to `set ANTHROPIC_API_KEY` for a CLI that had been signed
    in for weeks and needed no key at all.
    """

    API_KEY = "API_KEY"
    CLI_SESSION = "CLI_SESSION"


class WriteBoundary(StrEnum):
    """What holds a conversation's file writes to its grants."""

    #: PEGASUS executes every tool call itself, through `ToolGateway`.
    GATEWAY = "gateway"
    #: The runtime runs its own tools but asks PEGASUS before each write.
    HOOK = "hook"
    #: Nothing blocks a write: the grants reach the model only as instructions.
    ADVISORY = "advisory"


class ChunkKind(StrEnum):
    """What a streamed chunk carries.

    Deltas and completed blocks are different members on purpose. A delta is for
    painting the screen and is never stored; a completed block is what gets
    persisted. A UI that stored deltas would have to reassemble them, and would
    get it subtly wrong for anything that is not plain text.
    """

    TEXT_DELTA = "TEXT_DELTA"
    #: Only ever emitted when the runtime reports *actual* model reasoning. A
    #: provider must not map progress messages, spinners or status lines onto
    #: this: labelling runtime noise as the model's thinking fabricates
    #: reasoning, and a reader cannot tell the difference afterwards. Neutral
    #: progress belongs in STATUS.
    THINKING_DELTA = "THINKING_DELTA"
    BLOCK = "BLOCK"
    USAGE = "USAGE"
    ERROR = "ERROR"
    #: A tool call has *started*. Emitted by a provider whose runtime executes
    #: its own tools (Claude Code), so the UI can show work in progress rather
    #: than a silence. Carries the tool's name and a one-line subject.
    TOOL_START = "TOOL_START"
    #: A tool call has finished, with whatever it returned. Emitted by the
    #: *engine* when PEGASUS's own gateway ran the tool, and by a provider whose
    #: runtime ran it instead - the UI cannot and should not tell which.
    TOOL_RESULT = "TOOL_RESULT"
    #: Neutral runtime progress: "requesting", "compacting", a rate-limit note.
    #: Deliberately not THINKING_DELTA - see above.
    STATUS = "STATUS"
    #: Emitted by the *engine*, never a provider: the turn hit a usage limit and
    #: is being sent again on another vendor's model (pegasus/fallback.py).
    #: `message` is the transcript note; `meta` is `Switch.as_dict()`. What
    #: streamed before it belongs to the failed attempt.
    FALLBACK = "FALLBACK"


@dataclass(frozen=True)
class StreamChunk:
    kind: ChunkKind
    #: Set for the two delta kinds. The increment only, never the accumulation.
    text: str = ""
    #: Set for BLOCK, TOOL_START and TOOL_RESULT: one finished, normalized block.
    block: ContentBlock | None = None
    #: Set for USAGE.
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    #: Set for ERROR and STATUS.
    message: str = ""
    #: Set for USAGE by a runtime that prices a turn itself, rather than leaving
    #: PEGASUS to multiply tokens by a registry rate. Claude Code reports what it
    #: actually spent, including cache-creation tokens the registry has no price
    #: for, so its own figure is the true one and overrides the computed rate.
    cost: float | None = None
    #: Opaque provider state worth remembering between turns - a vendor session
    #: id, say. Never interpreted here, and never the source of truth for the
    #: conversation, which is always PEGASUS's stored messages.
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModelSpec:
    """A shipped default for the registry.

    Prices are USD per million tokens, matching how every provider publishes
    them; `Model.cost_for` divides. Storing them per-token would make every row
    a float with six leading zeros and every comparison against a published
    price a conversion done by hand.
    """

    key: str
    display_name: str
    context_window: int | None = None
    max_output: int | None = None
    input_price: float | None = None
    output_price: float | None = None
    capabilities: dict[str, Any] = field(default_factory=dict)
    sort_order: int = 0


@dataclass
class TurnRequest:
    """One turn's worth of input, in PEGASUS's terms.

    `history` is the *normalized* transcript. Translation happens inside the
    client, which is the only thing that knows the target's wire format - and
    the only thing positioned to decide what a given target cannot accept.
    """

    model: Model
    history: list[Message]
    system: str | None = None
    tools: list[dict[str, Any]] = field(default_factory=list)
    max_tokens: int = 16_000
    #: Depth/spend control where the provider has one. Ignored where it does not,
    #: rather than emulated - a knob that silently does nothing on one provider
    #: is worse than a knob that is absent there.
    effort: str | None = None
    #: Whether to ask for reasoning to be shown. Off by default because most
    #: providers bill for it whether or not it is displayed, and showing it is a
    #: product choice rather than a default.
    show_thinking: bool = False
    #: Provider-specific inputs the engine supplies but does not interpret: a
    #: working directory, a vendor session id to resume, a cancel token, hook
    #: settings. A dict rather than fields on this dataclass because what a
    #: *runtime* provider needs (a cwd, a subprocess) has nothing in common with
    #: what an *API* provider needs, and forcing both into one shape would put
    #: fields here that are meaningless to half the implementations.
    options: dict[str, Any] = field(default_factory=dict)


class CancelToken:
    """A handle on whatever is currently running a turn, so it can be stopped.

    Held by the engine and handed to a provider through `TurnRequest.options`.
    An API provider ignores it; a provider that spawns a process attaches the
    process so that cancelling reaches the *tree* rather than only the handle we
    happen to hold.

    Deliberately not a `threading.Event`: the thing a caller needs is not "was
    cancel requested" - it is "stop the work", and only whoever started the work
    knows how.
    """

    def __init__(self) -> None:
        self._process: Any | None = None
        self.cancelled = False

    def attach(self, process: Any) -> None:
        """Attach whatever runs the turn: a process (stopped by killing its
        tree) or a managed session exposing `interrupt()` (which stops the
        *turn* and may keep the process)."""
        self._process = process

    def detach(self) -> None:
        self._process = None

    async def cancel(self) -> None:
        """Stop the running turn. Safe to call when nothing is running.

        Uses the short grace, not the agent grace. The long one exists so a
        supervised run can flush the events a *checkpoint* needs; a chat turn
        has no checkpoint - its text was already streamed to the browser and is
        persisted from what arrived. Waiting ten seconds after someone presses
        Stop buys nothing and reads as the button not working.
        """
        self.cancelled = True
        target = self._process
        if target is None:
            return
        interrupt = getattr(target, "interrupt", None)
        if interrupt is not None:
            await interrupt()
            return
        from .. import proc

        await proc.terminate_tree_async(target, grace=proc.TIMEOUT_GRACE)


@dataclass
class TurnResult:
    """What a completed turn produced. Assembled by the engine from the stream,
    not returned separately by the client - a turn that errors halfway still has
    one of these, holding what did arrive."""

    blocks: list[ContentBlock] = field(default_factory=list)
    stop_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    error: str | None = None


class ModelClient(ABC):
    """One vendor's API, behind PEGASUS's vocabulary."""

    #: Matches `provider.name` in the database and `message.provider` in a
    #: transcript. Changing it orphans stored history, so it is not a display
    #: string and should never be edited to read better.
    name: str = ""

    #: How this provider is authorized. The default is API_KEY because that is
    #: what `credential_env` below describes; `CliModelClient` overrides it.
    auth_kind: ClassVar[AuthKind] = AuthKind.API_KEY

    #: A property of this code, not of a registry row an operator can edit.
    write_boundary: ClassVar[WriteBoundary] = WriteBoundary.GATEWAY

    #: Whether the model can run a shell (and so list and search the repository
    #: itself). False means the context packet must hand it the file paths.
    shell_available: ClassVar[bool] = True

    #: Environment variables that authenticate this provider. Read to decide
    #: `available()`; never logged, never copied into a worktree.
    #:
    #: Empty is meaningful only for a CLI provider, which authenticates
    #: elsewhere. An API provider that leaves this empty is a bug, and
    #: `unavailable_reason` says so rather than emitting a sentence with
    #: nothing after "set".
    credential_env: tuple[str, ...] = ()

    # ---- what a subclass must provide -------------------------------------

    @abstractmethod
    def catalog(self) -> list[ModelSpec]:
        """The models this provider serves, as shipped defaults.

        Seeds the registry as BUILTIN rows, so they lose to anything an operator
        configured. A provider that can enumerate models over its API should
        still ship a catalog: the registry has to be populated before anybody
        has entered a credential.
        """

    @abstractmethod
    def to_wire(self, request: TurnRequest) -> dict[str, Any]:
        """Normalized request -> this vendor's request body.

        Must call `replayable()` rather than reading `request.history` directly.
        """

    @abstractmethod
    def stream(self, request: TurnRequest) -> AsyncIterator[StreamChunk]:
        """Run one turn, yielding chunks as they arrive.

        Implemented as an async generator. Must yield exactly one USAGE chunk if
        the provider reports usage, and must not raise for an ordinary provider
        failure - yield ERROR instead, so the engine can persist a FAILED turn
        holding whatever text did arrive.
        """

    # ---- what must not vary -----------------------------------------------

    @classmethod
    def sdk_installed(cls) -> bool:
        """Whether the vendor SDK can be imported. Overridden per provider."""
        return True

    @classmethod
    def credential_present(cls) -> bool:
        return any(os.environ.get(name) for name in cls.credential_env)

    @classmethod
    def available(cls) -> bool:
        return cls.sdk_installed() and cls.credential_present()

    @classmethod
    def unavailable_reason(cls) -> str | None:
        """Why this provider cannot answer, phrased for a person to act on.

        `None` when it can. Returned rather than raised because the model picker
        shows every provider and says which are ready - a dropdown that only
        listed working providers would leave somebody wondering where Gemini
        went.
        """
        if not cls.sdk_installed():
            return f"{cls.name} SDK is not installed (uv sync --extra chat)"
        if not cls.credential_present():
            if not cls.credential_env:
                # Nothing to name. Reached only by an API provider that declared
                # no credential source, which is a programming error - and the
                # sentence it used to produce ("no credential: set ") told a
                # person to set nothing in particular.
                return (
                    f"{cls.name} declares no way to authenticate: it names no "
                    "credential and is not a CLI provider"
                )
            names = " or ".join(cls.credential_env)
            return f"no credential: set {names}"
        return None

    @staticmethod
    def replayable(history: list[Message], target_model_key: str) -> list[Message]:
        """The history as this target may legally receive it.

        This is the rule the whole pivot rests on, which is why it is concrete,
        lives in the base class, and is tested against every provider:

        - **Blocks bound to the model that produced them are dropped when the
          target differs.** Thinking blocks carry provider-side signatures valid
          only for their own model; replaying them cross-model is ignored at
          best and a 400 at worst.
        - **Dropping happens here, not at storage time.** The transcript keeps
          everything, because switching *back* must restore what the original
          model wrote. A store that dropped on write would make the switch
          lossy in one direction and silently so.
        - **A message left with no content is omitted entirely.** An assistant
          turn that was only reasoning becomes an empty turn once its thinking is
          dropped, and an empty assistant message is a 400 on every provider
          PEGASUS supports.

        Returns new `Message` objects; the stored rows are never mutated.
        """
        out: list[Message] = []
        for message in history:
            same_model = message.model_key == target_model_key
            kept = [
                block
                for block in message.content
                if same_model or block.kind not in MODEL_BOUND_BLOCKS
            ]
            if not kept and message.role is not MessageRole.USER:
                # An assistant turn that was only reasoning has nothing left to
                # say to a different model. A user turn is kept regardless -
                # dropping what a person typed would be a different bug.
                continue
            out.append(message.model_copy(update={"content": kept}))
        return out

    @staticmethod
    def has_tool_traffic(history: list[Message]) -> bool:
        """Whether any turn used tools. Providers need this to decide whether a
        tool schema must be sent even when the caller passed none: a transcript
        containing a tool_use with no matching tool definition is rejected."""
        return any(
            block.kind in (BlockKind.TOOL_USE, BlockKind.TOOL_RESULT)
            for message in history
            for block in message.content
        )


class CliModelClient(ModelClient):
    """A provider whose authority lives in an installed CLI, not in this process.

    Claude Code proved the pattern and then had to re-implement it by hand:
    `credential_env = ()`, plus overrides of `sdk_installed`,
    `credential_present` and `unavailable_reason` to stop the API-shaped base
    class asking for a key the CLI does not use. That worked, but it was a
    convention a second CLI provider had to remember in full - and forgetting
    any one of the three produced a provider that reported itself unavailable
    for a reason that was not true.

    So the category is a type now. A subclass declares its binary and gets the
    whole availability story from here.

    **Authentication is not part of "available", and that is deliberate.**
    Running a turn to populate a dropdown would cost money and seconds on every
    page load, so "available" means *the binary is here*. Sign-in is a separate
    answer, from the CLI's own free status command (`accounts.py`), cached and
    reported next to it as `signed_in` - so the picker can say "sign in first"
    without this class guessing about a session it cannot see. An expired login
    the cache has not noticed yet still surfaces as a failed turn, classified
    from that turn's own output.
    """

    auth_kind: ClassVar[AuthKind] = AuthKind.CLI_SESSION

    #: A CLI runs its own tools, so it is advisory unless a subclass installs a hook.
    write_boundary: ClassVar[WriteBoundary] = WriteBoundary.ADVISORY

    #: The CLI holds its own credential; nothing is read from the environment.
    credential_env: ClassVar[tuple[str, ...]] = ()

    #: The executable to look for on PATH.
    executable: ClassVar[str] = ""

    #: What to tell somebody who does not have it. A bare "not found" leaves
    #: them to guess which product this was.
    install_hint: ClassVar[str] = ""

    @classmethod
    def executable_path(cls) -> str | None:
        """Where the CLI is, or None. Resolved fresh every time: a CLI
        installed while the dashboard is running should become available
        without a restart."""
        return shutil.which(cls.executable) if cls.executable else None

    @classmethod
    def sdk_installed(cls) -> bool:
        """For a CLI provider the 'SDK' is the binary. Overriding this rather
        than `available()` keeps the base class's single definition of what
        available means."""
        return cls.executable_path() is not None

    @classmethod
    def credential_present(cls) -> bool:
        # The CLI holds it. See the class docstring: validity is discovered by
        # running a turn, never guessed at here.
        return True

    @classmethod
    def unavailable_reason(cls) -> str | None:
        # Asks `sdk_installed` rather than re-checking PATH itself, so there is
        # one overridable answer to "is the binary here". Two independent checks
        # can disagree, and then `available()` and the reason shown next to it
        # describe different worlds.
        if not cls.sdk_installed():
            hint = f" ({cls.install_hint})" if cls.install_hint else ""
            return f"the `{cls.executable}` CLI is not on PATH{hint}"
        return None

    # ---- long-lived sessions -----------------------------------------------
    #
    # A CLI that can take one turn per stdin line keeps a process across turns,
    # owned by `runtime.RuntimeManager`, never by the provider. The provider
    # supplies only what is vendor-specific: argv, input encoding, the parser,
    # and how to interrupt.

    #: Serves many turns from one process (`--input-format stream-json`).
    persistent: ClassVar[bool] = False
    #: Worth starting when a thread opens: this CLI's startup is paid at spawn.
    prewarm: ClassVar[bool] = False
    #: Usage fields a long-lived process reports as running totals rather than
    #: per turn. Diffed by the runtime so a turn is charged only for itself.
    #: Names: "input", "output", "cache_read", "cost".
    cumulative_usage: ClassVar[frozenset[str]] = frozenset()

    def session_argv(self, request: TurnRequest, resume_id: str | None) -> list[str]:
        """The argv for a long-lived process: every flag a turn would get, no prompt."""
        raise NotImplementedError(f"{self.name} has no persistent mode")

    def session_key(self, request: TurnRequest) -> tuple[Any, ...]:
        """What fixes a process at spawn. A turn with a different key needs a
        restart (resuming the same native session), never a new session."""
        options = request.options or {}
        cwd = options.get("cwd")
        # The account is fixed at spawn too (its login folder is in the
        # environment), so a chat moving to another account restarts the
        # process rather than sending the turn to the old login.
        return (*self.session_argv(request, None), str(cwd or ""), str(options.get("account_key") or ""))

    def encode_turn(self, text: str) -> bytes:
        """One user turn as this CLI's stdin line."""
        raise NotImplementedError(f"{self.name} has no persistent mode")

    def interrupt_message(self) -> bytes | None:
        """A stdin line that stops the running turn but keeps the process, or
        None when the CLI has none and stopping a turn means stopping it."""
        return None

    def new_parser(self) -> Any:
        """A fresh stream parser for one turn."""
        raise NotImplementedError(f"{self.name} has no persistent mode")

    def classify_failure(self, returncode: int, stderr: str, tail: str) -> str:
        return f"{self.executable} exited {returncode}"

    def turn_text(self, request: TurnRequest) -> str:
        """What this turn writes to the process: the same prompt the one-shot
        path would pass on its command line."""
        return str(self.to_wire(request)["prompt"])

    @staticmethod
    def newest_user_text(history: list[Message]) -> str:
        newest = next(
            (m for m in reversed(history) if m.role is MessageRole.USER and prompt_text(m)),
            None,
        )
        return prompt_text(newest) if newest else ""

    @staticmethod
    def render_prompt(
        history: list[Message],
        resume: bool,
        system: str | None,
        since_seq: int | None = None,
        refresh: str | None = None,
    ) -> str:
        """The whole thread as one prompt string, which is all a CLI accepts.

        When resuming, the CLI still holds its own session, so re-sending it
        would duplicate the conversation inside the model's context. What it
        has *not* seen is sent instead:

        - `since_seq` is how far this native session has been brought. Turns
          after it - other models' answers, and what the person said to them -
          are sent as a labelled catch-up, so a Claude -> Gemini -> Claude switch
          stays one conversation without replaying the whole thread.
        - `refresh` is the context packet, sent when it changed since this
          session last saw it, so a long-lived process is not left reasoning
          about a repository and memory that have moved on.

        With neither, only the newest user turn is sent.

        Otherwise the whole thread is rendered, because PEGASUS's stored messages
        are the source of truth and a fresh session knows nothing.

        Shared by every CLI provider because it is the same rule for all of
        them - each one takes a single string and owns a session PEGASUS cannot
        see into.
        """
        newest_text = CliModelClient.newest_user_text(history)
        if resume:
            newest = next(
                (m for m in reversed(history) if m.role is MessageRole.USER and prompt_text(m)),
                None,
            )
            missed = [
                m
                for m in history
                if since_seq is not None
                and m.seq > since_seq
                and m is not newest
                and prompt_text(m)
            ]
            if not missed and not refresh:
                return newest_text
            parts = []
            if refresh:
                parts.append(
                    "[context update - replaces any project context given earlier]\n"
                    + refresh
                )
            if missed:
                parts.append(
                    "[conversation since your last reply - turns this session has "
                    "not seen, from the same PEGASUS conversation]"
                )
                parts.extend(_labelled(m) for m in missed)
            parts.append(f"[user]\n{newest_text}")
            return "\n\n".join(parts)

        parts: list[str] = []
        if system:
            parts.append(system)
        for message in history:
            if prompt_text(message):
                parts.append(_labelled(message, with_model=False))
        return "\n\n".join(parts)


def prompt_text(message: Message) -> str:
    """What a CLI is told a message said: its text, plus one line per image.

    A CLI takes a single string, and `agy` refuses inline image content, so a
    picture reaches it as a path it opens with its own viewer. `path` is set by
    `attachments.materialize`; an image with none was never made available, and
    the model is told that rather than left to wonder why nothing was shown.
    """
    lines = [message.text] if message.text else []
    for block in message.content:
        if block.kind is not BlockKind.IMAGE:
            continue
        if block.path:
            lines.append(
                f"[attached image: {Path(block.path).as_posix()} - open it with your "
                f"file viewing tool to see it]"
            )
        else:
            lines.append("[an image was attached but is not available to you]")
    return "\n".join(lines)


def _labelled(message: Message, with_model: bool = True) -> str:
    text = prompt_text(message)
    if message.role is MessageRole.USER:
        return f"[user]\n{text}"
    if message.role is MessageRole.ASSISTANT:
        who = f" · {message.model_key}" if with_model and message.model_key else ""
        return f"[assistant{who}]\n{text}"
    return f"[operator]\n{text}"
