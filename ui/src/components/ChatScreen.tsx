/**
 * The conversation workspace - the product's front door.
 *
 * Layout: transcript in the middle, composer at the bottom with the model
 * selector beside it, inspector on the right. The thread list used to be a
 * third pane here; it is now the app's side panel, mounted by the shell beside
 * every route, because a conversation list that vanishes when you open Tasks is
 * a list you cannot get back to without navigating first.
 *
 * Two invariants carried over from the rest of this UI:
 *
 * **The frontend never predicts state.** A sent message is not added to the
 * transcript locally - the socket echoes the stored message back and that is
 * what renders. So a refresh, a second tab and a reconnect all agree, and a
 * turn that failed on the server never appears to have succeeded here.
 *
 * **Streaming deltas paint; stored messages are the truth.** The in-flight turn
 * is held in local state only until `turn_end`, at which point it is replaced by
 * what the server persisted.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  api,
  converse,
  type ChatMessage,
  type ModelOption,
  type ThreadDetail,
  type ThreadScope,
  type LiveActivity,
  type LiveTurnUsage,
  type ProjectConfig,
  type ContextItem,
  errorText,
} from "../api";
import { ChatMessageView } from "./ChatMessage";
import { Markdown } from "./Markdown";
import {
  ThoughtProcess,
  appendDelta,
  finishTool,
  splitLive,
  startTool,
  type Step,
} from "./ThoughtProcess";
import { InspectorPanel, type InspectorMode } from "./InspectorPanel";
import { ContextGraph } from "./ContextGraph";
import { Icon } from "./Icon";
import { ContextPicker } from "./ContextPicker";
import { ModelPicker } from "./ModelPicker";
import { ChatWelcome } from "./ChatWelcome";
import { useCurrency } from "../context/CurrencyContext";
import { runtimeSnapshot } from "../runtime";
import { usePanelState } from "../panelstate";
import { useThreads } from "../context/ThreadsContext";


/**
 * How hard the model should think before answering.
 *
 * Separate from the Reasoning switch because they answer different questions:
 * the switch is *whether* to reason, this is *how much*. Collapsing them into
 * one control would mean no way to ask for a cheap reasoned answer.
 *
 * The levels come from the *model*, not from a constant here. They were
 * hardcoded to three, which was right for the Anthropic API and wrong for the
 * Claude Code CLI - it takes five (`low, medium, high, xhigh, max`), and the two
 * it has that the API does not were unreachable from this UI.
 */
const FALLBACK_EFFORTS = ["low", "medium", "high", "xhigh", "max"] as const;
type Effort = string;

/** "xhigh" reads as a machine value; "Extra" reads as a choice. */
const EFFORT_LABEL: Record<string, string> = {
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra",
  max: "Max",
};

/**
 * What each level means, in one phrase.
 *
 * Shown for one level at a time - the one under the pointer, or the one
 * keyboard focus is on - rather than as five captions permanently under the
 * composer. The whole reason the control is five words wide is that it should
 * disappear when nobody is using it.
 *
 * Deliberately vague about speed and cost, because neither is something this
 * UI measures: the provider decides what an effort level buys, and a number
 * here would be a claim nothing in the product could support.
 */
const EFFORT_HINT: Record<string, string> = {
  low: "Faster, lighter reasoning",
  medium: "Balanced",
  high: "Deeper reasoning",
  xhigh: "More compute for complex tasks",
  max: "Maximum available effort",
};


export function ChatScreen({
  project,
  accountName = null,
  developerMode = false,
}: {
  project: string | null;
  /** Passed through to each turn: the switch in the side panel is labelled
   *  "developer view", so it has to change something on the surface it sits
   *  beside. */
  developerMode?: boolean;
  /** Whoever the agent probe says this installation is. Used only to address
   *  the greeting; absent simply drops the address. */
  accountName?: string | null;
}) {
  const navigate = useNavigate();
  // Costs go through the one formatter. The header and the rail used to print
  // raw `$x.xxx` of their own, so switching the display currency changed the
  // inspector and left these two saying dollars.
  const { formatCost } = useCurrency();
  // The list and the selection belong to the shell now: the side panel renders
  // them and this screen renders whichever one is selected. `reload` is still
  // called from here, because the end of a turn is when a thread's title, turn
  // count and cost change and this is the only place that knows a turn ended.
  const { threads, active, startThread, reload: reloadThreads } = useThreads();
  const [models, setModels] = useState<ModelOption[]>([]);
  // A chat edits the working tree, so which branch that tree is on is part of
  // what the person is agreeing to when they grant write access. Read from git
  // through the config endpoint rather than remembered, because they may switch
  // branches in their own terminal while this page is open.
  const [config, setConfig] = useState<ProjectConfig | null>(null);
  // The attached paths, resolved by the server into the same items the task
  // composer's picker uses. Resolving here rather than reshaping the thread's
  // rows in the browser keeps one answer to "is this path valid?" - the
  // server's - which is the rule `ContextPicker` is built on.
  const [contextItems, setContextItems] = useState<ContextItem[]>([]);
  const [detail, setDetail] = useState<ThreadDetail | null>(null);
  const [draft, setDraft] = useState("");
  const [connected, setConnected] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [inspectorMode, setInspectorMode] = useState<InspectorMode>("runtime");

  // The turn currently arriving. Local because it does not exist anywhere else
  // yet; discarded the moment the server says what it stored.
  // The turn in flight as one ordered list - reasoning, tool calls and text in
  // the order they arrived. Two buffers (one for thinking, one for text) lost
  // that order, which is the thing a person watching a turn is reading for.
  const [liveSteps, setLiveSteps] = useState<Step[]>([]);
  const [activity, setActivity] = useState<LiveActivity[]>([]);
  const [status, setStatus] = useState<string>("");
  const [busy, setBusy] = useState(false);
  // What the turn in flight has spent, as the provider last reported it. Null
  // between turns, and null until the first `usage` event of a turn arrives -
  // which is the whole point: a figure with no live source is omitted rather
  // than back-filled from the previous turn's stored totals.
  const [liveUsage, setLiveUsage] = useState<LiveTurnUsage | null>(null);
  // When the turn in flight began, so the runtime panel can say how long it has
  // been going. Taken from `turn_start` rather than from the click, because a
  // send that never reaches the server never starts a turn.
  const [turnStartedAt, setTurnStartedAt] = useState<number | null>(null);
  // Set when the *person* paused a turn, so the composer can offer to continue
  // it. Cleared the moment anything else is sent, because the offer is about
  // the turn that was interrupted and nothing later.
  const [wasPaused, setWasPaused] = useState(false);
  // The message handed to the socket but not yet acknowledged by a `turn_start`.
  // A ref rather than state because nothing renders from it directly - it exists
  // so that an error arriving in that window can tell "the turn never started,
  // give the text back" apart from "the turn started and then failed", where the
  // message is already stored and restoring it would duplicate it.
  const pendingSend = useRef<string | null>(null);
  // Set when a send was given back. Drives the Retry beside the error, and
  // nothing else.
  const [failedSend, setFailedSend] = useState<string | null>(null);
  // Whether the last turn *ended* badly, which is not the same as whether an
  // error banner is on screen: a banner can be dismissed, and the turn still
  // failed. Cleared when the next turn starts.
  const [turnFailed, setTurnFailed] = useState<string | null>(null);
  const [scope, setScope] = useState<ThreadScope | null>(null);
  const [reasoning, setReasoning] = useState(true);
  const [effort, setEffort] = useState<Effort>("medium");
  const [attachOpen, setAttachOpen] = useState(false);
  // The attach panel. The picker itself is the task composer's - browsing the
  // real repository, with validity answered by the server - shown here in a
  // popover so the composer row stays one line.
  const [contextOpen, setContextOpen] = useState(false);
  const [expandedComposer, setExpandedComposer] = useState(false);

  const socket = useRef<ReturnType<typeof converse> | null>(null);
  const bottom = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const attachRef = useRef<HTMLDivElement>(null);
  const scopeGrant = useRef<HTMLDivElement>(null);
  const contextPop = useRef<HTMLDivElement>(null);

  /** Press the real control rather than duplicating what it does. */
  const press = (host: HTMLElement | null, selector: string) => {
    host?.querySelector<HTMLButtonElement>(selector)?.click();
  };

  // Same dismissal contract as the model picker: click away or press Escape.
  useEffect(() => {
    if (!attachOpen) return;
    const away = (event: MouseEvent) => {
      if (attachRef.current && !attachRef.current.contains(event.target as Node)) {
        setAttachOpen(false);
      }
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setAttachOpen(false);
    };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", escape);
    };
  }, [attachOpen]);

  // Same dismissal contract as the attach menu and the model picker.
  useEffect(() => {
    if (!contextOpen) return;
    const away = (event: MouseEvent) => {
      if (contextPop.current && !contextPop.current.contains(event.target as Node)) {
        setContextOpen(false);
      }
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setContextOpen(false);
    };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", escape);
    };
  }, [contextOpen]);

  // A turn starting pulls the panel back to the run. It does *not* push it
  // away again when the turn ends: what happened is worth reading after it
  // stops, and the panel used to vanish at exactly that moment.
  useEffect(() => {
    if (busy) setInspectorMode("runtime");
  }, [busy]);

  useEffect(() => {
    api.models().then(setModels).catch((exc) => setError(errorText(exc)));
  }, []);

  useEffect(() => {
    const paths = (detail?.context ?? []).map((row) => row.path);
    if (!project || paths.length === 0) {
      setContextItems([]);
      return;
    }
    api.resolveContext(project, paths)
      .then((view) => setContextItems(view.items))
      .catch(() => setContextItems([]));
  }, [project, detail?.context]);

  useEffect(() => {
    if (!project) return;
    // A failure here is survivable: the composer loses one chip, not the
    // conversation. Same reason the context packet tolerates an unreadable
    // repository rather than refusing to build.
    api.projectConfig(project).then(setConfig).catch(() => setConfig(null));
  }, [project]);

  const loadDetail = useCallback(async (name: string, ref: string) => {
    try {
      const [body, grants] = await Promise.all([
        api.thread(name, ref),
        api.threadScope(name, ref),
      ]);
      setDetail(body);
      setScope(grants);
    } catch (exc) {
      setError(errorText(exc));
    }
  }, []);

  useEffect(() => {
    if (!project || !active) return;
    // Cleared before the read, not after it. The transcript, the attachments
    // and the write scope all belong to the conversation that was open, so
    // leaving them up meant the new conversation's title sat above the old
    // one's messages and the old one's grants for as long as the fetch took -
    // a screen that was wrong rather than merely incomplete. The shell makes
    // the same move when the project changes, for the same reason.
    setDetail(null);
    setScope(null);
    void loadDetail(project, active);
  }, [project, active, loadDetail]);

  // One socket per open conversation.
  useEffect(() => {
    if (!project || !active) return;
    setLiveSteps([]);
    setActivity([]);
    setStatus("");
    setBusy(false);
    setTurnStartedAt(null);
    setLiveUsage(null);
    pendingSend.current = null;
    setFailedSend(null);
    setTurnFailed(null);

    const connection = converse(
      project,
      active,
      (event) => {
        if (event.type === "message") {
          setDetail((d) => (d ? { ...d, messages: [...d.messages, event.message] } : d));
        } else if (event.type === "turn_start") {
          // The server has the message. Until this arrives the send is still in
          // flight and `pendingSend` holds the text.
          pendingSend.current = null;
          setFailedSend(null);
          setTurnFailed(null);
          setBusy(true);
          setTurnStartedAt(Date.now());
          setWasPaused(false);
          setLiveSteps([]);
          setActivity([]);
          setStatus("");
          setLiveUsage(null);
        } else if (event.type === "text") {
          setLiveSteps((steps) => appendDelta(steps, "text", event.text));
        } else if (event.type === "thinking") {
          setLiveSteps((steps) => appendDelta(steps, "thinking", event.text));
        } else if (event.type === "status") {
          setStatus(event.label);
        } else if (event.type === "tool_start") {
          // Painted as it happens so a turn that reads six files reads as work
          // rather than as a long silence. Cleared by turn_end like the deltas.
          setLiveSteps((steps) => startTool(steps, event.id, event.tool, event.subject));
          setActivity((rows) => [
            ...rows,
            { id: event.id, tool: event.tool, subject: event.subject, state: "running" },
          ]);
        } else if (event.type === "tool_result") {
          setLiveSteps((steps) =>
            finishTool(steps, event.id, event.denied ? "denied" : event.failed ? "failed" : "done"),
          );
          setActivity((rows) =>
            rows.map((row) =>
              row.id === event.id
                ? {
                    ...row,
                    // A refusal is not a failure. Drawing both with the same
                    // cross told the person a tool broke when the boundary
                    // had simply held.
                    state: event.denied ? "denied" : event.failed ? "failed" : "done",
                  }
                : row,
            ),
          );
        } else if (event.type === "stopped") {
          // Not an error: the person asked. A pause keeps the partial answer
          // and offers to continue; a cancel just stops.
          setNotice(
            event.paused
              ? "Paused. The partial answer is kept - send Continue to pick it up."
              : "Stopped.",
          );
          setWasPaused(event.paused);
        } else if (event.type === "usage") {
          // Each provider round reports its own; the last one wins. A turn that
          // used tools therefore climbs as it works, which is what somebody
          // watching it is actually asking about.
          setLiveUsage({
            input_tokens: event.input_tokens,
            output_tokens: event.output_tokens,
            cache_read_tokens: event.cache_read_tokens,
            cost: event.cost,
          });
        } else if (event.type === "error") {
          const orphaned = pendingSend.current;
          pendingSend.current = null;
          if (orphaned) {
            // The turn never started, so nothing was stored and the text exists
            // nowhere else. Put it back where it was typed rather than leaving
            // the person to retype it - the composer was cleared on the line
            // after the send for a long time, and a failed turn took the
            // message with it.
            setDraft((current) => (current.trim() ? current : orphaned));
            setFailedSend(orphaned);
            setError(
              `${event.detail} Your message was not sent; it is back in the composer.`,
            );
          } else {
            setError(event.detail);
            setTurnFailed(event.detail);
          }
        } else if (event.type === "turn_end") {
          // The stored rows replace everything painted above them. Every row the
          // turn produced arrives here, not just the last: a turn that used
          // tools wrote the request, the results and the answer.
          setLiveSteps([]);
          setActivity([]);
          setStatus("");
          setBusy(false);
          setTurnStartedAt(null);
          setLiveUsage(null);
          setDetail((d) =>
            d
              ? {
                  ...d,
                  thread: { ...d.thread, usage: event.usage },
                  messages: [...d.messages, ...event.messages],
                }
              : d,
          );
          void reloadThreads();
        }
      },
      setConnected,
    );
    socket.current = connection;
    return () => {
      connection.close();
      socket.current = null;
    };
  }, [project, active, reloadThreads]);

  useEffect(() => {
    bottom.current?.scrollIntoView({ behavior: "smooth" });
  }, [detail?.messages.length, liveSteps]);
  const liveTurn = splitLive(liveSteps);

  // The newest reply, and the question it answered - what "Ask again" resends.
  const lastReply = useMemo(
    () => [...(detail?.messages ?? [])].reverse().find((m) => m.role === "ASSISTANT"),
    [detail?.messages],
  );
  const lastAsk = useMemo(() => {
    const messages = detail?.messages ?? [];
    const user = [...messages].reverse().find((m) => m.role === "USER");
    return user?.content.find((b) => b.kind === "TEXT")?.text?.trim() || null;
  }, [detail?.messages]);

  useEffect(() => {
    const field = composer.current;
    if (!field) return;
    if (expandedComposer) {
      field.style.height = "180px";
      return;
    }
    field.style.height = "auto";
    field.style.height = `${Math.min(field.scrollHeight, 220)}px`;
  }, [draft, expandedComposer]);

  /**
   * Whether the two reasoning controls mean anything for the selected model.
   *
   * `reasoning_style` is what the registry records and what the Anthropic
   * client branches on: "adaptive" models take an effort, "budget" models take
   * a token budget and no effort, "none" reasons not at all. Showing an effort
   * picker against a model that ignores it is the same lie as a switch wired to
   * nothing - so the controls disappear where they do not apply.
   */
  const reasoningStyle = useMemo(() => {
    const model = models.find((m) => m.key === detail?.thread.model_key);
    const style = model?.capabilities?.reasoning_style;
    return typeof style === "string" ? style : null;
  }, [models, detail?.thread.model_key]);

  const canThink = reasoningStyle !== "none";

  /**
   * The effort levels this model takes, as the registry records them.
   *
   * Gated on its own capability rather than on `reasoning_style === "adaptive"`,
   * because those are two different questions and Claude Code is the case that
   * separates them: it accepts an effort and decides for itself whether to
   * reason. Tying the picker to the thinking switch meant the one provider that
   * works without an API key could never be asked for a cheap answer or a
   * careful one - the control simply was not drawn.
   */
  const effortLevels = useMemo(() => {
    const model = models.find((m) => m.key === detail?.thread.model_key);
    const declared = model?.capabilities?.effort_levels;
    if (Array.isArray(declared) && declared.length > 0) {
      return declared.map((level) => String(level));
    }
    return reasoningStyle !== "none" ? [...FALLBACK_EFFORTS] : [];
  }, [models, detail?.thread.model_key, reasoningStyle]);

  const canSetEffort = effortLevels.length > 0;

  const folderLabel = useMemo(() => {
    if (!project) return "AT";
    if (project.toLowerCase().includes("agent test")) return "AT";
    const parts = project.trim().split(/[\/\\]/);
    const base = parts[parts.length - 1];
    return base || project;
  }, [project]);

  const branchName = config?.repo.current_branch || "main";

  /**
   * Sending the current draft or retrying the last turn.
   *
   * Extracted to one callback rather than handled in the form submit, because
   * "Ask again" on the newest reply is the same operation with a different
   * payload and must go through the same connection-state checks.
   *
   * We do NOT clear the composer optimistically. The previous version did:
   *
   *   1. clear composer
   *   2. fire socket.send(...)
   *   3. find out the socket was dead
   *   4. try to put the text back
   *
   * If step 4 failed - e.g. a rerender wiped the state before the catch block
   * landed - the user's prompt was gone.
   *
   * So nothing is cleared until the transport says it took the text, and
   * nothing is considered acknowledged until `turn_start` says the server did.
   *
   * `retry` is the message that failed, not whatever is in the composer now.
   * Those differ the moment somebody starts typing the next thing while the
   * last one is still in flight, and a Retry that sends the wrong message is a
   * worse failure than the one it was added to fix.
   */
  const send = useCallback((retry?: string) => {
    const text = (retry ?? draft).trim();
    if (!text || busy) return;
    if (!socket.current) {
      setError("This conversation is not open yet. Nothing was sent.");
      return;
    }
    // The two composer controls travel with the turn. They were drawn and wired
    // to nothing for a while, which made them the clearest example in this UI
    // of a control that teaches somebody not to trust the others.
    const delivered = socket.current.send(text, {
      thinking: reasoning,
      // Sent whenever the model takes one. It used to be gated on the Thinking
      // switch, so a provider that reasons on its own could never be given a
      // level even when the picker was on screen.
      effort: canSetEffort ? effort : null,
    });
    if (!delivered) {
      setFailedSend(text);
      setError(
        retry
          ? "Still not connected - the message was not sent."
          : "Not connected - your message was not sent. It is still in the composer; " +
            "the connection retries every few seconds.",
      );
      return;
    }
    pendingSend.current = text;
    setFailedSend(null);
    setError(null);
    // Only the composer's own text is cleared - except where a retry is sending
    // exactly what the composer is showing, which is the case after a failed
    // turn put the message back. Leaving it there would look like the retry
    // had not happened.
    if (!retry) setDraft("");
    else setDraft((current) => (current.trim() === text ? "" : current));
  }, [draft, busy, reasoning, effort, canSetEffort]);

  const chooseModel = useCallback(
    async (key: string) => {
      if (!project || !active) return;
      try {
        const updated = await api.selectModel(project, active, key);
        setDetail((d) => (d ? { ...d, thread: updated } : d));
        setNotice("Switching models drops the cache. The next turn will read the whole history.");
      } catch (exc) {
        setError(errorText(exc));
      }
    },
    [project, active]
  );

  // Switching to a model with a shorter scale must not leave "max" selected on
  // a provider that would reject it - the socket refuses the turn, which reads
  // as the send being broken rather than as the level being unavailable.
  useEffect(() => {
    if (effortLevels.length > 0 && !effortLevels.includes(effort)) {
      setEffort(effortLevels.includes("medium") ? "medium" : effortLevels[0]);
    }
  }, [effortLevels, effort]);

  /**
   * Arrow keys across the effort segments.
   *
   * The radio pattern: Left/Up and Right/Down step, Home and End jump to the
   * ends, and the selection follows focus - which is correct for a group this
   * small, where every option is one press away and nothing is destroyed by
   * landing on it. Wrapping at the ends because five is few enough that running
   * off one edge is a mistake rather than a boundary worth feeling.
   */
  const moveEffort = useCallback(
    (event: React.KeyboardEvent<HTMLButtonElement>, index: number) => {
      const step =
        event.key === "ArrowLeft" || event.key === "ArrowUp"
          ? -1
          : event.key === "ArrowRight" || event.key === "ArrowDown"
            ? 1
            : 0;
      let next = index;
      if (step !== 0) {
        next = (index + step + effortLevels.length) % effortLevels.length;
      } else if (event.key === "Home") {
        next = 0;
      } else if (event.key === "End") {
        next = effortLevels.length - 1;
      } else {
        return;
      }
      event.preventDefault();
      setEffort(effortLevels[next]);
      // Focus has to travel with the selection or the next arrow press starts
      // from wherever it was left, which is how a roving tabindex gets stuck.
      const track = event.currentTarget.parentElement;
      (track?.children[next] as HTMLButtonElement | undefined)?.focus();
    },
    [effortLevels],
  );

  const modelLabel = useMemo(() => {
    const key = detail?.thread.model_key;
    return models.find((m) => m.key === key)?.display_name ?? key ?? "Assistant";
  }, [models, detail?.thread.model_key]);

  /**
   * The six states, derived rather than tracked.
   *
   * Nothing here is a new flag: `busy` is the socket's, `wasPaused` is the
   * stop acknowledgement's, `turnFailed` is the error event's, and the denials
   * are read out of the stored transcript. A seventh piece of state that could
   * disagree with those four is exactly what this replaces.
   */
  const runtime = useMemo(
    () =>
      runtimeSnapshot({
        busy,
        wasPaused,
        failed: turnFailed != null,
        messages: detail?.messages,
        liveActivity: activity,
      }),
    [busy, wasPaused, turnFailed, detail?.messages, activity],
  );

  const [isInspectorCollapsed, setIsInspectorCollapsed] = usePanelState("pegasus.chat.inspectorCollapsed");

  if (!project) return <div className="chat-empty">Register a project to start.</div>;

  return (
    <div className="chat">
      <section className="chat-main">
        {active && (
          <header className="chat-header-bar">
            <h1 className="chat-header-title">
              {detail?.thread?.title || "New conversation"}
            </h1>
            <span className="chat-header-ref">{active}</span>
            <span className="spacer" />
            <span className="chat-header-stats">
              <span>{detail?.thread?.usage?.turns ?? 0} turns</span>
              <span className="chat-header-dot" aria-hidden="true" />
              <span>{formatCost(detail?.thread?.usage?.cost ?? 0)}</span>
            </span>
            {/* A dropped socket was reported only in the side panel, which is
                on another surface and can be collapsed. It is a fact about
                this conversation - it is why Send is disabled - so it is said
                where the conversation is. */}
            {!connected && (
              <span className="chat-header-offline" role="status">
                <span className="chat-header-offline-dot" aria-hidden="true" />
                Reconnecting…
              </span>
            )}
            {runtime.state !== "idle" && (
            <button
              type="button"
              className={`chat-header-toggle ${isInspectorCollapsed ? "" : "is-on"}`}
              aria-pressed={!isInspectorCollapsed}
              aria-label={isInspectorCollapsed ? "Show details panel" : "Hide details panel"}
              title={isInspectorCollapsed ? "Show details" : "Hide details"}
              onClick={() => setIsInspectorCollapsed(!isInspectorCollapsed)}
            >
              <Icon name="panel-right" size="md" />
            </button>
            )}
          </header>
        )}
        {/* A dismiss-only <div> with a click handler was neither announced nor
            reachable from the keyboard, and dismissing was the only thing it
            offered - so the one error worth acting on, a message that did not
            send, had no way to act on it. Same shape as the shell's banner,
            because it is the same kind of message. */}
        {error && (
          <div className="banner" role="alert">
            <span className="banner-text">{error}</span>
            <span className="banner-actions">
              {failedSend && (
                <button
                  type="button"
                  className="banner-action"
                  onClick={() => send(failedSend)}
                >
                  Retry
                </button>
              )}
              <button
                type="button"
                className="banner-action"
                onClick={() => {
                  setError(null);
                  setFailedSend(null);
                }}
              >
                Dismiss
              </button>
            </span>
          </div>
        )}
        {notice && (
          <div className="chat-notice" role="status">
            <span className="banner-text">{notice}</span>
            <button
              type="button"
              className="banner-action"
              onClick={() => setNotice(null)}
            >
              Dismiss
            </button>
          </div>
        )}

        <div className="chat-transcript">
          {/* No thread selected - a fresh project, or one whose last thread
              was deleted. The screen shows what this project has actually done
              rather than a blank column, and offers to start one. */}
          {!active && (
            <ChatWelcome
              threads={threads}
              models={models}
              name={accountName}
              onStart={startThread}
            />
          )}

          {/* Only ever reachable with a thread open. These two were independent
              conditions - `!active` and `messages.length === 0` - and a project
              switch satisfied both at once, stacking the welcome screen on top
              of the opening prompt. */}
          {active && detail?.messages.length === 0 && !busy && (
            <div className="chat-opening">
              <h2>What are we working on?</h2>
              {/* The copy names the controls that are actually there. It used to
                  point at "@ Context", which stopped being how anything was
                  attached two revisions ago. */}
              <p className="muted">
                Ask about {project ?? "the repository"}, or describe a change.
                Attach files with Context, and grant write access before asking
                for an edit.
              </p>
            </div>
          )}

          {detail?.messages.map((message: ChatMessage) => (
            <ChatMessageView
              key={message.id}
              message={message}
              modelLabel={
                models.find((m) => m.key === message.model_key)?.display_name ??
                message.model_key ??
                modelLabel
              }
              onReview={() => setInspectorMode("review")}
              isLatest={message.id === lastReply?.id}
              onRetry={
                message.id === lastReply?.id && lastAsk && !busy && connected
                  ? () => send(lastAsk)
                  : undefined
              }
              developerMode={developerMode}
            />
          ))}

          {/* Drawn the moment the turn starts, not at its first event: a
              runtime can take many seconds to say anything, and an empty
              screen after pressing Send reads as the send having failed. */}
          {busy && (
            <article className="msg is-assistant is-live" aria-busy="true">
              {/* Shown until the answer starts, and kept once there was any
                  process to show: a turn that only wrote text has nothing
                  here worth a panel. */}
              {(liveTurn.process.length > 0 || !liveTurn.answer) && (
                <ThoughtProcess steps={liveTurn.process} live status={status} />
              )}
              {liveTurn.answer && (
                <div className="msg-body">
                  <Markdown text={liveTurn.answer} />
                </div>
              )}
            </article>
          )}
          <div ref={bottom} />
        </div>

        <ContextGraph
          context={detail?.context ?? []}
          onDetach={async (path) => {
            if (!project || !active) return;
            await api.detachThreadContext(project, active, path);
            void loadDetail(project, active);
          }}
        />

        <div ref={scopeGrant} className="layout-passthrough">
        <WriteScopeStrip
          scope={scope}
          onGrant={async (glob) => {
            if (!project || !active) return;
            try {
              await api.grantThreadScope(project, active, glob);
              void loadDetail(project, active);
            } catch (exc) {
              setError(errorText(exc));
            }
          }}
          onRevoke={async (glob) => {
            if (!project || !active) return;
            await api.revokeThreadScope(project, active, glob);
            void loadDetail(project, active);
          }}
        />
        </div>

        <div className={`chat-composer-premium ${expandedComposer ? "is-expanded" : ""}`}>
          <div className="chat-composer-top">
            <textarea
              ref={composer}
              placeholder="Ask anything..."
              aria-label="Message"
              value={draft}
              rows={expandedComposer ? 8 : 1}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  send();
                }
              }}
            />
            <button
              type="button"
              className={`composer-expand-btn ${expandedComposer ? "is-expanded" : ""}`}
              aria-label={expandedComposer ? "Collapse composer" : "Expand composer"}
              title={expandedComposer ? "Collapse composer" : "Expand composer"}
              onClick={() => setExpandedComposer((v) => !v)}
            >
              <Icon name="expand" size="sm" />
            </button>
          </div>

          <div className="chat-composer-footer">
            <div className="composer-controls-left">
              <div className="composer-attach" ref={attachRef}>
                <button
                  type="button"
                  className={`composer-icon-btn ${attachOpen ? "is-open" : ""}`}
                  aria-haspopup="menu"
                  aria-expanded={attachOpen}
                  aria-label="Insert a reference"
                  title="Insert a reference"
                  onClick={() => setAttachOpen((v) => !v)}
                >
                  <Icon name="plus" size="md" />
                </button>
                {attachOpen && (
                  <div className="composer-menu" role="menu">
                    <button
                      type="button"
                      role="menuitem"
                      className="composer-menu-item"
                      disabled={!active}
                      onClick={() => {
                        setAttachOpen(false);
                        setContextOpen(true);
                      }}
                    >
                      <Icon name="paperclip" size="sm" />
                      <span className="composer-menu-label">Attach files or folders</span>
                      <span className="composer-menu-key">read</span>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="composer-menu-item"
                      disabled={!active || !scope}
                      onClick={() => {
                        setAttachOpen(false);
                        press(scopeGrant.current, ".chat-scope-grant, .chat-scope-add");
                      }}
                    >
                      <Icon name="shield" size="sm" />
                      <span className="composer-menu-label">Grant write access</span>
                      <span className="composer-menu-key">write</span>
                    </button>
                    <div className="composer-menu-sep" />
                    <button
                      type="button"
                      role="menuitem"
                      className="composer-menu-item"
                      onClick={() => {
                        setAttachOpen(false);
                        navigate("/tasks/new");
                      }}
                    >
                      <Icon name="layers" size="sm" />
                      <span className="composer-menu-label">Delegate to a task</span>
                      <span className="composer-menu-key">run</span>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      className="composer-menu-item"
                      onClick={() => {
                        setAttachOpen(false);
                        navigate("/agents");
                      }}
                    >
                      <Icon name="plug" size="sm" />
                      <span className="composer-menu-label">Agents &amp; providers</span>
                    </button>
                  </div>
                )}
              </div>

              {wasPaused && !busy && (
                <button
                  type="button"
                  className="composer-continue"
                  onClick={() => {
                    setDraft((current) =>
                      current.trim() ? current : "Continue from where you stopped.",
                    );
                    composer.current?.focus();
                    setWasPaused(false);
                  }}
                  title="Writes a continuation into the composer - edit it before sending"
                >
                  <Icon name="corner-down-left" size="sm" />
                  Continue
                </button>
              )}

              {active && (
                <ModelPicker
                  models={models}
                  selected={detail?.thread.model_key ?? null}
                  onSelect={chooseModel}
                  disabled={busy}
                />
              )}

              {canThink && (
                <button
                  type="button"
                  className={`composer-toggle ${reasoning ? "is-on" : ""}`}
                  aria-pressed={reasoning}
                  onClick={() => setReasoning((on) => !on)}
                  title={
                    canSetEffort
                      ? "Show the model's reasoning. This model always reasons; the switch controls whether you see it."
                      : "Let the model reason before answering, and show it."
                  }
                >
                  <Icon name="lightbulb" size="sm" />
                  Think
                </button>
              )}

              {canSetEffort && (
                <>
                  <div className="composer-bar-sep" aria-hidden="true" />
                  <div className="effort" role="radiogroup" aria-label="Reasoning effort">
                    <span className="effort-label" aria-hidden="true">Effort</span>
                    <div className="effort-track">
                      {effortLevels.map((level, index) => {
                        const on = effort === level;
                        const label = EFFORT_LABEL[level] ?? level;
                        return (
                          <button
                            key={level}
                            type="button"
                            role="radio"
                            aria-checked={on}
                            aria-label={label}
                            aria-describedby={`effort-hint-${level}`}
                            tabIndex={on ? 0 : -1}
                            className={`effort-step ${on ? "is-on" : ""}`}
                            disabled={busy}
                            onClick={() => setEffort(level)}
                            onKeyDown={(event) => moveEffort(event, index)}
                          >
                            {label}
                            <span className="effort-tip" id={`effort-hint-${level}`}>
                              {EFFORT_HINT[level] ?? label}
                            </span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                </>
              )}
            </div>

            <div className="composer-controls-right">
              {busy ? (
                <div className="chat-action-group">
                  <button
                    type="button"
                    className="composer-pause"
                    onClick={() => socket.current?.pause()}
                    title="Stop and keep the partial answer, so you can continue it"
                  >
                    Pause
                  </button>
                  <button
                    type="button"
                    className="composer-send is-stop"
                    onClick={() => socket.current?.stop()}
                    aria-label="Stop"
                    title="Stop"
                  >
                    <Icon name="square" size="sm" />
                  </button>
                </div>
              ) : (
                <button
                  type="button"
                  className="composer-send"
                  onClick={() => send()}
                  disabled={!draft.trim() || !connected}
                  aria-label="Send"
                  title={connected ? "Send (Enter)" : "Reconnecting — not connected"}
                >
                  <Icon name="arrow-up" size="md" />
                </button>
              )}
            </div>
          </div>
        </div>

        <div className="composer-meta-strip">
          <span className="meta-strip-item" title="Tools run on this machine, in this repository's working tree">
            <Icon name="monitor" size="sm" />
            <span>Local</span>
          </span>
          <span className="meta-strip-sep">|</span>
          <span
            className="meta-strip-item"
            title={config?.repo.path ?? project ?? ""}
          >
            <Icon name="folder" size="sm" />
            <span>{folderLabel}</span>
          </span>
          {branchName && (
            <>
              <span className="meta-strip-sep">|</span>
              <span
                className="meta-strip-item"
                title="The branch the working tree is on right now"
              >
                <Icon name="git-branch" size="sm" />
                <span>{branchName}</span>
              </span>
            </>
          )}
          {active && project && (
            <>
              <span className="meta-strip-sep">|</span>
              <div className="composer-context-picker" ref={contextPop}>
                <button
                  type="button"
                  className="meta-strip-button"
                  aria-expanded={contextOpen}
                  aria-haspopup="dialog"
                  onClick={() => setContextOpen((value) => !value)}
                  title="Files and folders this conversation may read"
                >
                  <Icon name="paperclip" size="sm" />
                  <span>Context</span>
                  {contextItems.length > 0 && (
                    <span className="composer-chip-count">{contextItems.length}</span>
                  )}
                </button>
                {contextOpen && (
                  <div className="composer-context-pop" role="dialog" aria-label="Attach context">
                    <ContextPicker
                      project={project}
                      selected={contextItems}
                      onAdd={async (paths) => {
                        for (const path of paths) {
                          await api.attachThreadContext(project, active, path);
                        }
                        void loadDetail(project, active);
                      }}
                      onRemove={async (path) => {
                        await api.detachThreadContext(project, active, path);
                        void loadDetail(project, active);
                      }}
                    />
                  </div>
                )}
              </div>
            </>
          )}
        </div>

      </section>

      {/* ── Right panel: what the turn is doing ───────────────────────────
          Only while a turn runs. Its chat-mode contents - the model and plan
          consumption - now live in the composer and the side panel, so there
          is nothing for it to show between turns. */}
      {active && !isInspectorCollapsed && (
        <InspectorPanel
          mode={inspectorMode}
          runtime={runtime}
          errorText={turnFailed}
          onContinue={() => {
            setDraft((current) =>
              current.trim() ? current : "Continue from where you stopped.",
            );
            setWasPaused(false);
            composer.current?.focus();
          }}
          onRetry={failedSend ? () => send(failedSend) : undefined}
          onSelectMode={setInspectorMode}
          detail={detail}
          activity={activity}
          status={status}
          project={project}
          threadRef={active}
          model={models.find((m) => m.key === detail?.thread.model_key) ?? null}
          turnStartedAt={turnStartedAt}
          liveUsage={liveUsage}
        />
      )}
    </div>
  );
}

/**
 * What the model may change, and how to widen it.
 *
 * Shown whether or not anything is granted, because "this conversation cannot
 * write" is exactly as important to know as what it can. A boundary nobody can
 * see is one nobody can check - and a person who does not know a grant exists
 * will read a refusal as the product being broken.
 */
function WriteScopeStrip({
  scope,
  onGrant,
  onRevoke,
}: {
  scope: ThreadScope | null;
  onGrant: (glob: string) => void;
  onRevoke: (glob: string) => void;
}) {
  const [adding, setAdding] = useState(false);
  const [draft, setDraft] = useState("");
  if (!scope) return null;

  return (
    <div className="chat-scope">
      <div className="chat-scope-left">
        <span className="chat-scope-icon">
          <Icon name="shield" size="sm" />
        </span>
        <span className="chat-scope-label">Can edit</span>
        {scope.write.length === 0 && (
          <span className="chat-scope-none">
            nothing yet — this conversation can read the repository but not change it
          </span>
        )}
        {scope.write.map((row) => (
          <span className="chat-scope-chip" key={row.path_glob}>
            {row.path_glob}
            <button
              type="button"
              className="chat-scope-revoke"
              onClick={() => onRevoke(row.path_glob)}
              aria-label={`Revoke write access to ${row.path_glob}`}
              title="Revoke"
            >
              <Icon name="close" size="xs" />
            </button>
          </span>
        ))}
      </div>
      {adding ? (
        <form
          className="chat-scope-add"
          onSubmit={(event) => {
            event.preventDefault();
            const glob = draft.trim();
            if (glob) onGrant(glob);
            setDraft("");
            setAdding(false);
          }}
        >
          <input
            autoFocus
            value={draft}
            placeholder="src/**"
            onChange={(event) => setDraft(event.target.value)}
            onBlur={() => setAdding(false)}
          />
        </form>
      ) : (
        <button type="button" className="chat-scope-grant" onClick={() => setAdding(true)}>
          + grant
        </button>
      )}
    </div>
  );
}




