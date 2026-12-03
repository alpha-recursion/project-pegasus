import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link, Navigate, useNavigate, useOutletContext, useParams } from "react-router-dom";
import { MessagesSquare, MessageSquarePlus, PanelLeft, CircleAlert, X, Sparkles, ArrowDown, FileDiff, FolderTree, SquareTerminal, AppWindow } from "lucide-react";
import { Button, IconButton } from "../../components/ui/Button";
import { StateBadge } from "../../components/ui/Badge";
import { EmptyState, ErrorState, Skeleton, Spinner } from "../../components/ui/Feedback";
import { PathPicker } from "../../components/domain/PathPicker";
import { taskHref } from "../../components/domain/TaskBits";
import { useToast } from "../../components/ui/Toast";
import { useProject } from "../../shell/ProjectContext";
import { usePersistentState, type SidebarMode } from "../../shell/layout";
import { api, ApiError } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import { LIVE } from "../../lib/states";
import type { ErrorInfo, Message, ModelInfo, ThreadDetail } from "../../api/types";
import { ErrorCard } from "../../components/domain/ErrorCard";
import { PROVIDER_LABEL } from "../../shell/Fixes";

/** Providers whose account can be signed in from the app (pegasus/accounts.py). */
const SIGN_IN_PROVIDERS = new Set(["claude_code", "gemini_cli"]);
import { AdoptDrawer } from "./AdoptDrawer";
import { Transcript, type TranscriptViewMode } from "./Transcript";
import { Composer } from "./Composer";
import { ModelPicker } from "./ModelPicker";
import {
  ChecksDialog, ContextChips, EffortChip, ModeChip, ModelFacts, PlusMenu, ProjectLabel, TranscriptViewChip, UsageIndicator,
} from "./ComposerControls";
import { ChatPane, diffKey, filesKey, type PaneKind } from "./ChatPane";
import { FallbackDialog } from "./Fallback";
import { useTurn } from "./useTurn";
import { AccountPicker } from "./AccountPicker";
import { IMAGE_LIMITS, useImageDraft } from "./images";
import { takeQueuedImages, takeQueuedSend } from "./firstMessage";
import { CoachCard, ImproveButton, useCoach, type CoachLink } from "./Coach";
import { rememberPrompt, usePromptHistory } from "./promptHistory";
import { download, expandCommand, transcriptMarkdown, useSlash, type SlashCommand } from "./Slash";
import { shortModelName } from "./ModelPicker";
import { MicButton } from "./Mic";
import { PermissionCards, PlanApproval } from "./Permissions";
import { MODE_LABEL } from "./ComposerControls";
import type { PermissionMode } from "../../api/types";

/** The mode a chat left for Plan, so approving a plan returns to it. */
function readPrePlan(key: string): PermissionMode {
  try {
    const v = localStorage.getItem(key);
    return v === "auto" ? "auto" : "ask";
  } catch {
    return "ask";
  }
}

function readDraft(key: string): string {
  try {
    return localStorage.getItem(key) ?? "";
  } catch {
    return "";
  }
}
function writeDraft(key: string, v: string) {
  try {
    if (v) localStorage.setItem(key, v);
    else localStorage.removeItem(key);
  } catch {
    /* ignore */
  }
}

export default function ChatScreen() {
  const { thread: ref } = useParams();
  const { project } = useProject();
  const { newChat, toggleSidebar, sidebarMode } = useOutletContext<{
    newChat: () => void;
    toggleSidebar: () => void;
    sidebarMode: SidebarMode;
  }>();
  // The chat list lives in the app sidebar now (docs/PLAN-CHAT-FIRST.md §4). It
  // is visible only when the sidebar is expanded; otherwise the header offers
  // the sidebar toggle in its place.
  const threadsShown = sidebarMode === "expanded";

  const threads = useResource(`p:${project}:threads:false`, () => api.threads(project, false));

  if (!ref && threads.data && threads.data.length > 0) {
    const latest = [...threads.data].sort((a, b) => b.updated_at.localeCompare(a.updated_at))[0];
    return <Navigate to={`/p/${encodeURIComponent(project)}/chat/${encodeURIComponent(latest.ref)}`} replace />;
  }

  return (
    <div className="chat">
      {ref ? (
        <ThreadView
          key={ref}
          project={project}
          threadRef={ref}
          onToggleThreads={toggleSidebar}
          threadsShown={threadsShown}
        />
      ) : (
        <div className="chat-main">
          <div className="chat-header">
            {!threadsShown && <IconButton icon={PanelLeft} label="Show chats" onClick={toggleSidebar} />}
          </div>
          <div className="chat-center">
            {threads.error ? (
              <ErrorState error={threads.error} onRetry={threads.reload} />
            ) : !threads.data ? (
              <Spinner size={20} />
            ) : (
              <EmptyState
                icon={MessagesSquare}
                title="Start a conversation"
                action={
                  <Button variant="primary" icon={MessageSquarePlus} onClick={newChat}>
                    New chat
                  </Button>
                }
              >
                Chat with any available model about this repository. The conversation belongs to Pegasus, so you can switch models mid-thread
                without losing it.
              </EmptyState>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function ThreadView({
  project,
  threadRef,
  onToggleThreads,
  threadsShown,
}: {
  project: string;
  threadRef: string;
  onToggleThreads: () => void;
  threadsShown: boolean;
}) {
  const key = `p:${project}:thread:${threadRef}`;
  // Re-read on a timer only while a task from this chat is live: an adopted
  // task writes no run events, so the project socket has nothing to announce.
  const [pollTasks, setPollTasks] = useState(false);
  const detail = useResource(key, () => api.thread(project, threadRef), { interval: pollTasks ? 5000 : undefined });
  const [adoptOpen, setAdoptOpen] = useState(false);
  const models = useResource("models", api.models, { staleMs: 60000 });
  const accounts = useResource("accounts", () => api.accounts(), { staleMs: 30000 });
  // The count on the Changes button; Home reads the same resource.
  const tree = useResource(`p:${project}:working-tree`, () => api.workingTree(project), { interval: 15000, staleMs: 5000 });
  const [messages, setMessages] = useState<Message[]>([]);
  const [transcriptView, setTranscriptView] = usePersistentState<TranscriptViewMode>("pegasus.chat.transcript-view", "normal");
  // Plain text for the app's own messages ("not connected"); an ErrorInfo when
  // the backend explained the failure, which then carries its fix as a button.
  const [turnError, setTurnError] = useState<string | ErrorInfo | null>(null);
  const draftKey = `pegasus.draft.${project}.${threadRef}`;
  const [draft, setDraftState] = useState(() => readDraft(draftKey));
  const [thinking, setThinking] = usePersistentState<"on" | "off">("pegasus.chat.thinking", "on");
  const [effort, setEffort] = useState<string | null>(null);
  const [attaching, setAttaching] = useState(false);
  const [gone, setGone] = useState(false);
  // Set while a message is sent from outside the composer (retry), so its echo leaves the draft alone.
  const keepDraft = useRef(false);
  // Messages typed while a turn runs, sent one per turn as each ends (oldest first).
  const [queue, setQueue] = useState<{ id: number; text: string }[]>([]);
  const history = usePromptHistory(project);
  useEffect(() => setQueue([]), [threadRef]);
  const [checksOpen, setChecksOpen] = useState(false);
  const [fallbackOpen, setFallbackOpen] = useState(false);
  // One pane open at a time, remembered across chats (docs/PLAN-CHAT-FIRST.md §6).
  const [paneState, setPaneState] = usePersistentState<"none" | PaneKind>("pegasus.chat.pane", "none");
  const pane: PaneKind | null = paneState === "none" ? null : paneState;
  const [diffPath, setDiffPath] = useState<string | null>(null);
  const [filePath, setFilePath] = useState<string | null>(null);
  const togglePane = (p: PaneKind) => setPaneState(pane === p ? "none" : p);
  const openDiff = (path?: string) => {
    if (path) setDiffPath(path);
    invalidate(diffKey(project, threadRef));
    setPaneState("diff");
  };
  const openFile = (path: string) => {
    setFilePath(path);
    setPaneState("files");
  };
  const [atBottom, setAtBottom] = useState(true);
  const scroller = useRef<HTMLDivElement>(null);
  const toast = useToast();
  const navigate = useNavigate();
  const { current: currentProject } = useProject();
  const imageInput = useRef<HTMLInputElement>(null);
  const draftImages = useImageDraft((message) => setTurnError(message));
  // Pictures belong to the message being written, not to whichever chat is open next.
  useEffect(() => draftImages.clear(), [threadRef]); // eslint-disable-line react-hooks/exhaustive-deps

  const setDraft = (v: string) => {
    setDraftState(v);
    writeDraft(draftKey, v);
  };

  const turn = useTurn(project, threadRef, {
    onUserMessage: (m) => {
      setMessages((all) => (all.some((x) => x.id === m.id) ? all : [...all, m]));
      if (keepDraft.current) {
        keepDraft.current = false;
        setTurnError(null);
        return;
      }
      setDraft("");
      draftImages.clear();
      setTurnError(null);
    },
    onTurnEnd: (stored) => {
      setMessages((all) => {
        const ids = new Set(stored.map((m) => m.id));
        return [...all.filter((m) => !ids.has(m.id)), ...stored].sort((a, b) => a.seq - b.seq);
      });
      invalidate(key);
      invalidate(`p:${project}:threads`);
      // A turn may have changed the tree; the panes re-read rather than predict.
      invalidate(diffKey(project, threadRef));
      invalidate(filesKey(project));
      invalidate(`p:${project}:working-tree`);
    },
    onError: (detail, info) => setTurnError(info ?? detail),
    onGone: () => setGone(true),
    // The chat moved to the other vendor mid-turn: the picker re-reads which.
    onFallback: () => {
      setTurnError(null);
      invalidate(key);
    },
    onTitle: () => {
      invalidate(key);
      invalidate(`p:${project}:threads`);
    },
  });
  const notFound = gone || (detail.error instanceof ApiError && detail.error.status === 404);
  useEffect(() => {
    // Whatever the list still shows for a chat that is gone is stale.
    if (notFound) invalidate(`p:${project}:threads`);
  }, [notFound]); // eslint-disable-line react-hooks/exhaustive-deps

  // The stored transcript is the authority; resync whenever it is re-read and nothing is in flight.
  useEffect(() => {
    if (detail.data && !turn.running) setMessages(detail.data.messages);
    setPollTasks((detail.data?.tasks ?? []).some((t) => LIVE.includes(t.state)));
  }, [detail.data]); // eslint-disable-line react-hooks/exhaustive-deps

  const modelMap = useMemo(() => new Map<string, ModelInfo>((models.data ?? []).map((m) => [m.key, m])), [models.data]);
  const thread = detail.data?.thread;
  const model = thread?.model_key ? modelMap.get(thread.model_key) : undefined;
  const efforts = model?.capabilities.effort_levels ?? [];
  const advisory = model?.write_boundary === "advisory";
  const mode: PermissionMode = thread?.permission_mode ?? "auto";
  const prePlanKey = `pegasus.chat.preplan.${project}.${threadRef}`;
  const [approving, setApproving] = useState(false);
  const setMode = async (m: PermissionMode) => {
    try {
      if (m === "plan" && mode !== "plan") {
        try {
          localStorage.setItem(prePlanKey, mode);
        } catch {
          /* approving then returns to Ask */
        }
      }
      await api.setPermissionMode(project, threadRef, m);
      invalidate(key);
      if (turn.running) toast.info(`${MODE_LABEL[m]} from the next message`, "The running turn keeps the mode it started with.");
    } catch (e) {
      toast.error("Couldn't change the mode", e);
      throw e;
    }
  };
  const lastAnswer = [...messages].reverse().find((m) => m.role === "ASSISTANT" || m.role === "USER");
  const planReady =
    mode === "plan" && !advisory && !turn.running && !turn.sending && lastAnswer?.role === "ASSISTANT" && lastAnswer.state === "COMPLETED";
  const approvePlan = async () => {
    setApproving(true);
    try {
      await setMode(readPrePlan(prePlanKey));
      keepDraft.current = true;
      if (!sayNow("The plan is approved. Carry it out now.", null, [])) keepDraft.current = false;
    } catch {
      /* toasted */
    } finally {
      setApproving(false);
    }
  };
  const coach = useCoach({
    project,
    threadRef,
    modelKey: thread?.model_key,
    onSend: (text, link) => sayNow(text, link),
    setDraft,
  });
  // The project's own commands (.claude/commands/*.md), expanded here and sent as a message.
  const projectCommands = useResource(`p:${project}:commands`, () => api.projectCommands(project), { staleMs: 60000 });
  const slashCommands: SlashCommand[] = [
    { name: "clear", description: "Start a new chat", source: "built-in", run: () => navigate(`/p/${encodeURIComponent(project)}/home`) },
    {
      name: "model",
      hint: "<name>",
      description: "Switch this chat's model, e.g. /model haiku",
      source: "built-in",
      run: (args) => {
        const q = args.toLowerCase();
        const usable = (models.data ?? []).filter((m) => m.available);
        const hit =
          usable.find((m) => (shortModelName(m) ?? "").toLowerCase() === q) ??
          usable.find((m) => `${shortModelName(m) ?? ""} ${m.display_name} ${m.key}`.toLowerCase().includes(q));
        if (!q || !hit) {
          toast.info(q ? `No available model matches "${args}"` : "Name a model, e.g. /model sonnet", usable.map((m) => shortModelName(m)).filter(Boolean).join(", "));
          return;
        }
        void switchModel(hit.key);
      },
    },
    {
      name: "rename",
      hint: "<title>",
      description: "Rename this chat",
      source: "built-in",
      run: async (args) => {
        if (!args) return void toast.info("Type a name after /rename");
        try {
          await api.updateThread(project, threadRef, { title: args });
          invalidate(`p:${project}:thread`);
          toast.success("Chat renamed");
        } catch (e) {
          toast.error("Couldn't rename", e);
        }
      },
    },
    {
      name: "plan",
      description: "Turn Plan mode on or off for this chat",
      source: "built-in",
      run: () => void setMode(mode === "plan" ? readPrePlan(prePlanKey) : "plan").catch(() => undefined),
    },
    {
      name: "export",
      description: "Download this chat as Markdown",
      source: "built-in",
      run: () => {
        const title = thread?.title || "chat";
        download(`${title.replace(/[\\/:*?"<>|]+/g, "-").slice(0, 80) || "chat"}.md`, transcriptMarkdown(title, messages));
      },
    },
    {
      name: "retry",
      description: "Send the last message again",
      source: "built-in",
      run: () => {
        const last = [...messages].reverse().find((x) => x.role === "ASSISTANT");
        if (last && !turn.running) retry(last);
      },
    },
    ...(coach.status?.available
      ? [{
          name: "improve",
          hint: "<prompt>",
          description: "Have Gemini review a prompt before it goes to Claude",
          source: "built-in" as const,
          run: (args: string) => {
            if (!args) return void toast.info("Type the prompt after /improve");
            setDraft(args);
            void coach.review(args, "manual");
          },
        }]
      : []),
    ...(projectCommands.data ?? []).map((c) => ({
      name: c.name,
      hint: c.argument_hint || undefined,
      description: c.description || "Project command",
      source: "project" as const,
      run: (args: string) => void sayNow(expandCommand(c.body, args), null, []),
    })),
  ];
  const slash = useSlash(slashCommands, draft, setDraft);
  const coachReviews = useMemo(
    () => new Map((detail.data?.coach_reviews ?? []).filter((r) => r.message_id !== null).map((r) => [r.message_id as number, r])),
    [detail.data?.coach_reviews],
  );
  useEffect(() => {
    if (effort && !efforts.includes(effort)) setEffort(null);
  }, [model?.key]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!turn.running) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (document.querySelector('[role="dialog"], [role="menu"]')) return;
      e.preventDefault();
      turn.stop();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [turn.running, turn.stop]);

  // Ctrl+Shift+G (changes) and Ctrl+Shift+E (files): VS Code's own keys for the same two views.
  // Ctrl+` toggles the terminal, as in VS Code.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key === "`") {
        e.preventDefault();
        togglePane("terminal");
        return;
      }
      if (!(e.ctrlKey || e.metaKey) || !e.shiftKey || e.altKey) return;
      const k = e.key.toLowerCase();
      if (k === "g" || k === "e") {
        e.preventDefault();
        togglePane(k === "g" ? "diff" : "files");
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }); // re-bound each render so it sees the current pane

  // Keep the newest content in view unless the reader has scrolled up.
  useLayoutEffect(() => {
    const el = scroller.current;
    if (el && atBottom) el.scrollTop = el.scrollHeight;
  }, [messages, turn.live, atBottom]);

  // Said before anybody types, not after a failed reply. Both facts come from
  // the backend (`folder_exists`, `signed_in`); the sentences are the UI's.
  const folderMissing = currentProject !== undefined && !currentProject.folder_exists;
  const accountProvider = model && SIGN_IN_PROVIDERS.has(model.provider) ? model.provider : null;
  const blockerInfo: ErrorInfo | null = folderMissing
    ? {
        title: "This project's folder is missing",
        message: `Pegasus can't find ${currentProject?.repo_path}. It may have been moved, renamed or deleted, so chats here can't run until you point Pegasus at its new location.`,
        action: { kind: "locate_folder" },
        technical: "",
      }
    : accountProvider && model?.signed_in === false
      ? {
          title: `Sign in to ${PROVIDER_LABEL[accountProvider]}`,
          message: `${model.display_name} answers through ${PROVIDER_LABEL[accountProvider]}, which isn't signed in on this computer yet.`,
          action: { kind: "sign_in", provider: accountProvider },
          technical: "",
        }
      : null;
  const blocker = blockerInfo ? <ErrorCard info={blockerInfo} /> : null;

  const disabledReason = folderMissing
    ? "This project's folder is missing"
    : !models.data
    ? null
    : !thread?.model_key
      ? "Choose a model to start"
      : !model
        ? "This chat's model is no longer listed. Choose another one."
        : !model.available
          ? `${model.display_name} is unavailable: ${model.reason ?? "no credential"}`
          : null;

  // A message typed on Home is sent here, once, when this chat is ready to take
  // it (firstMessage.ts). Images are handed over in memory and remain in the
  // composer if this chat cannot send yet.
  useEffect(() => {
    if (turn.socket !== "open" || !thread || !models.data || turn.running) return;
    if (!takeQueuedSend(project, threadRef)) return;
    const images = takeQueuedImages(project, threadRef);
    if (images.length > 0) draftImages.replace(images);
    if (!disabledReason && !blockerInfo) {
      if (images.length > 0) sayNow(draft.trim(), null, images.map(({ media_type, data }) => ({ media_type, data })));
      else if (draft.trim()) send();
    }
  }, [turn.socket, thread?.id, models.data]); // eslint-disable-line react-hooks/exhaustive-deps

  const sayNow = (text: string, link: CoachLink | null, images?: { media_type: string; data: string }[]) => {
    setTurnError(null);
    rememberPrompt(project, text);
    history.reset();
    // Kept until the server echoes the message back: a refused image must still be there to remove.
    const ok = turn.say(
      text,
      { thinking: thinking === "on", effort, coach: link },
      images ?? draftImages.images.map(({ media_type, data }) => ({ media_type, data })),
    );
    if (!ok) setTurnError("Not connected to the backend yet. Try again in a moment.");
    return ok;
  };

  /** Retry: the prompt behind this answer, sent again as it was (pictures included). */
  const retry = (answer: Message) => {
    const asked = [...messages]
      .reverse()
      .find((x) => x.role === "USER" && x.seq < answer.seq && x.content.some((b) => b.kind === "TEXT" || b.kind === "IMAGE"));
    if (!asked) return;
    const text = asked.content.filter((b) => b.kind === "TEXT").map((b) => b.text ?? "").join("\n").trim();
    const images = asked.content
      .filter((b) => b.kind === "IMAGE" && b.media_type && b.data)
      .map((b) => ({ media_type: b.media_type as string, data: b.data as string }));
    keepDraft.current = true;
    if (!sayNow(text, null, images)) keepDraft.current = false;
  };

  /** Enter while a turn runs: the draft waits in the queue. Images stay in the composer. */
  const enqueue = () => {
    const text = draft.trim();
    if (!text) return;
    rememberPrompt(project, text);
    history.reset();
    setQueue((q) => [...q, { id: Date.now() + Math.random(), text }]);
    setDraft("");
  };

  // When a turn ends, the oldest queued message goes next. Queued messages skip
  // the prompt coach: a card appearing long after the person typed would be a surprise.
  useEffect(() => {
    if (!queue.length || turn.running || turn.sending || turn.socket !== "open" || coach.open) return;
    const [first, ...rest] = queue;
    keepDraft.current = true;
    if (sayNow(first.text, null, [])) setQueue(rest);
    else keepDraft.current = false;
  }, [queue, turn.running, turn.sending, turn.socket, coach.open]); // eslint-disable-line react-hooks/exhaustive-deps

  /** Edit: a new chat holding everything before this message, with its text in the composer. */
  const editFrom = async (m: Message) => {
    try {
      const fork = await api.forkThread(project, threadRef, m.seq);
      writeDraft(`pegasus.draft.${project}.${fork.ref}`, m.content.filter((b) => b.kind === "TEXT").map((b) => b.text ?? "").join("\n").trim());
      invalidate(`p:${project}:threads`);
      toast.success("Editing in a new chat", "The original chat is unchanged.");
      navigate(`/p/${encodeURIComponent(project)}/chat/${encodeURIComponent(fork.ref)}`);
    } catch (e) {
      toast.error("Couldn't start the edit", e);
    }
  };

  const send = () => {
    const text = draft.trim();
    if (!text && draftImages.images.length === 0) return;
    if (coach.open) return;
    if (text.startsWith("/") && draftImages.images.length === 0 && slash.tryRun(text)) return;
    if (coach.link) {
      // The refined prompt Gemini helped write, possibly edited since.
      const link = coach.link;
      coach.clearLink();
      sayNow(text, link);
      return;
    }
    // Gemini reads text only, so a message carrying pictures goes as written.
    // ...and one that would be refused anyway (a sign-in, a missing folder) is not worth the wait.
    if (text && draftImages.images.length === 0 && coach.status?.auto && !blockerInfo) {
      void coach.review(text, "auto");
      return;
    }
    sayNow(text, null);
  };

  const switchAccount = async (k: string) => {
    try {
      const t = await api.selectAccount(project, threadRef, k);
      invalidate(`p:${project}:thread`);
      const name = accounts.data?.find((a) => a.key === k)?.name ?? k;
      if (t.catch_up) toast.info(`Switched to ${name}`, "Your next message re-sends the conversation so far to start a session on this account.");
      else toast.success(`Switched to ${name}`);
    } catch (e) {
      toast.error("Couldn't switch account", e);
    }
  };

  const switchModel = async (k: string) => {
    try {
      const t = await api.switchModel(project, threadRef, k);
      invalidate(`p:${project}:thread`);
      const next = modelMap.get(k);
      if (t.cold_cache) toast.info(`Switched to ${next?.display_name ?? k}`, "Caches are per model, so the next turn re-reads the whole conversation at full price.");
      else toast.success(`Switched to ${next?.display_name ?? k}`);
    } catch (e) {
      toast.error("Couldn't switch model", e);
    }
  };

  if (notFound) {
    return (
      <div className="chat-main">
        <div className="chat-center">
          <EmptyState icon={MessagesSquare} title="This chat no longer exists">
            It was deleted, possibly from another window.
          </EmptyState>
          <Button variant="primary" icon={MessageSquarePlus} onClick={() => navigate(`/p/${encodeURIComponent(project)}/home`)}>
            Start a new chat
          </Button>
        </div>
      </div>
    );
  }

  if (detail.error && !detail.data) {
    return (
      <div className="chat-main">
        <div className="chat-center">
          <ErrorState error={detail.error} onRetry={detail.reload} />
          <Button onClick={() => navigate(`/p/${encodeURIComponent(project)}/chat`)}>Back to chats</Button>
        </div>
      </div>
    );
  }

  const controls =
    thread && models.data ? (
      <>
        <ProjectLabel name={currentProject?.name ?? project} />
        <span className="spacer" />
        {model?.provider === "claude_code" && accounts.data && (
          <AccountPicker
            accounts={accounts.data}
            value={thread.account_key ?? null}
            hasHistory={messages.length > 0}
            onChange={switchAccount}
          />
        )}
        <ModelPicker models={models.data} value={thread.model_key} onChange={switchModel} footer={<ModelFacts model={model} running={turn.running} />} />
        <EffortChip efforts={efforts} value={effort} onChange={setEffort} />
        <ModeChip
          project={project}
          threadRef={threadRef}
          mode={mode}
          onMode={setMode}
          thinking={thinking === "on"}
          setThinking={(v) => setThinking(v ? "on" : "off")}
          advisory={advisory}
        />
      </>
    ) : (
      <Skeleton w={220} h={24} />
    );

  return (
    <>
      <div className="chat-main">
        <header className="chat-header">
          {!threadsShown && <IconButton icon={PanelLeft} label="Show chats" onClick={onToggleThreads} />}
          <div className="chat-title-wrap">
            {thread ? <h1 className="chat-title truncate">{thread.title || "Untitled chat"}</h1> : <Skeleton w={220} h={20} />}
          </div>
          {!!detail.data?.tasks?.length && <ChatTasks project={project} tasks={detail.data.tasks} />}
          <span className="spacer" />
          <div className="chat-header-tools">
            <TranscriptViewChip mode={transcriptView} onChange={setTranscriptView} />
            <IconButton
              icon={FileDiff}
              label="Changes (Ctrl+Shift+G)"
              active={pane === "diff"}
              aria-pressed={pane === "diff"}
              badge={tree.data?.changed ?? null}
              onClick={() => (pane === "diff" ? setPaneState("none") : openDiff())}
            />
            <IconButton icon={FolderTree} label="Files (Ctrl+Shift+E)" active={pane === "files"} aria-pressed={pane === "files"} onClick={() => togglePane("files")} />
            <IconButton icon={SquareTerminal} label="Terminal (Ctrl+`)" active={pane === "terminal"} aria-pressed={pane === "terminal"} onClick={() => togglePane("terminal")} />
            <IconButton icon={AppWindow} label="Preview" active={pane === "preview"} aria-pressed={pane === "preview"} onClick={() => togglePane("preview")} />
          </div>
        </header>

        <div
          className="chat-scroll"
          ref={scroller}
          onScroll={(e) => {
            const el = e.currentTarget;
            setAtBottom(el.scrollHeight - el.scrollTop - el.clientHeight < 80);
          }}
        >
          <div className="chat-column">
            {!detail.data ? (
              <div className="stack-lg" style={{ paddingTop: 32 }}>
                <Skeleton w="45%" h={40} r={14} className="skel-right" />
                <Skeleton w="80%" h={16} />
                <Skeleton w="70%" h={16} />
                <Skeleton w="60%" h={16} />
              </div>
            ) : messages.length === 0 && !turn.live ? (
              <ChatEmpty />
            ) : (
              <Transcript
                messages={messages}
                mode={transcriptView}
                live={turn.live}
                models={modelMap}
                liveModel={model}
                links={{ root: currentProject?.repo_path, onOpenFile: openFile, onOpenDiff: openDiff }}
                accountNames={new Map((accounts.data ?? []).map((a) => [a.key, a.name]))}
                coachReviews={coachReviews}
                actions={{
                  busy: turn.running || turn.sending || coach.busy,
                  onRetry: retry,
                  onEdit: (m) => void editFrom(m),
                  onSwitchBack: (k) => void switchModel(k),
                  currentModel: thread?.model_key,
                }}
              />
            )}
          </div>
        </div>

        {!atBottom && (
          <button
            type="button"
            className="jump-bottom"
            onClick={() => {
              setAtBottom(true);
              scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: "smooth" });
            }}
          >
            <ArrowDown size={15} /> Latest
          </button>
        )}

        <div className="chat-column chat-foot">
          {turnError && typeof turnError !== "string" && (
            <ErrorCard info={turnError} onRetry={send} onDismiss={() => setTurnError(null)} />
          )}
          {turnError && typeof turnError === "string" && (
            <div className="turn-error" role="alert">
              <CircleAlert size={16} aria-hidden />
              <span className="grow">{turnError}</span>
              <IconButton icon={X} size="sm" label="Dismiss" onClick={() => setTurnError(null)} />
            </div>
          )}
          {!turnError && blocker}
          <Composer
            value={draft}
            onChange={setDraft}
            onSend={send}
            onStop={turn.stop}
            running={turn.running}
            sending={turn.sending}
            locked={coach.busy}
            sendHeld={coach.open}
            onQueue={enqueue}
            onRecall={(dir) => history.recall(dir, draft)}
            onKeyIntercept={slash.handleKey}
            socket={turn.socket}
            disabledReason={disabledReason}
            images={draftImages.images}
            onAddImages={draftImages.add}
            onRemoveImage={draftImages.remove}
            onDropPaths={async (paths) => {
              // The same attach the "@ Context" picker uses; the backend judges
              // each path (inside the repository, a document outside it, or refused).
              let attached = 0;
              for (const p of paths) {
                try {
                  await api.attachThreadContext(project, threadRef, p);
                  attached += 1;
                } catch (e) {
                  toast.error(`Couldn't attach ${p.split(/[\\/]/).pop()}`, e);
                }
              }
              invalidate(key);
              if (attached) toast.success(attached === 1 ? "Attached to this chat" : `${attached} items attached`);
            }}
            above={
              <>
                {slash.menu}
                <PermissionCards project={project} threadRef={threadRef} requests={turn.permissions} onSettled={turn.settle} />
                {planReady && (
                  <PlanApproval
                    busy={approving}
                    onApprove={() => void approvePlan()}
                    onKeepPlanning={() => document.querySelector<HTMLTextAreaElement>(".composer-input")?.focus()}
                  />
                )}
                <CoachCard coach={coach} />
                {queue.length > 0 && (
                  <div className="composer-queue" aria-label="Queued messages">
                    {queue.map((q, i) => (
                      <div key={q.id} className="queue-item">
                        <span className="queue-label">{i === 0 ? "Next" : `Then`}</span>
                        <span className="queue-text" title={q.text}>{q.text}</span>
                        <IconButton icon={X} size="sm" label="Remove from queue" onClick={() => setQueue((all) => all.filter((x) => x.id !== q.id))} />
                      </div>
                    ))}
                  </div>
                )}
                <ContextChips project={project} threadRef={threadRef} context={detail.data?.context ?? []} />
              </>
            }
            beforeSend={
              <>
                <MicButton
                  disabled={!!disabledReason || coach.busy}
                  onText={(text) => setDraft(draft.trim() ? `${draft.replace(/\s+$/, "")} ${text}` : text)}
                />
                <ImproveButton coach={coach} draft={draft} disabled={!!disabledReason || turn.running || turn.sending} />
              </>
            }
            lead={
              <PlusMenu
                onAttach={() => setAttaching(true)}
                onAttachImage={() => imageInput.current?.click()}
                onRunChecks={() => setChecksOpen(true)}
                onReviewChanges={() => openDiff()}
                coachAuto={
                  coach.status?.available && coach.status.mode === "auto"
                    ? { on: coach.status.chat !== "off", set: (on) => void coach.setAuto(on) }
                    : undefined
                }
                onFallback={() => setFallbackOpen(true)}
                fallbackOn={thread?.fallback === "on"}
              />
            }
            controls={controls}
            trailing={<UsageIndicator project={project} provider={model?.provider} threadUsage={thread?.usage} />}
          />
        </div>
      </div>

      <input
        ref={imageInput}
        type="file"
        hidden
        multiple
        accept={IMAGE_LIMITS.types.join(",")}
        aria-label="Add an image"
        onChange={(e) => {
          void draftImages.add(Array.from(e.target.files ?? []));
          e.target.value = "";
        }}
      />
      <ChecksDialog project={project} threadRef={threadRef} open={checksOpen} onClose={() => setChecksOpen(false)} />
      {fallbackOpen && (
        <FallbackDialog
          project={project}
          threadRef={threadRef}
          model={model}
          open
          onClose={() => {
            setFallbackOpen(false);
            invalidate(key);
          }}
        />
      )}
      {pane && (
        <ChatPane
          project={project}
          threadRef={threadRef}
          pane={pane}
          onPane={(p) => setPaneState(p)}
          onClose={() => setPaneState("none")}
          diffPath={diffPath}
          onDiffPath={setDiffPath}
          filePath={filePath}
          onFilePath={setFilePath}
          onTurnIntoTask={() => setAdoptOpen(true)}
        />
      )}
      <AdoptDrawer
        project={project}
        threadRef={threadRef}
        defaultTitle={thread?.title || `Changes from ${threadRef}`}
        open={adoptOpen}
        onClose={() => {
          setAdoptOpen(false);
          invalidate(key);
          // The drawer was reached menu -> dialog -> drawer, and the menu item
          // it would hand focus back to no longer exists. The composer is where
          // a person continues the conversation from.
          window.requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>(".composer-input")?.focus());
        }}
      />

      <PathPicker
        project={project}
        open={attaching}
        onClose={() => setAttaching(false)}
        already={(detail.data?.context ?? []).map((c) => c.path)}
        onPick={async (paths) => {
          try {
            for (const p of paths) await api.attachThreadContext(project, threadRef, p);
            invalidate(key);
            toast.success(paths.length === 1 ? "Attached to this chat" : `${paths.length} items attached`);
          } catch (e) {
            toast.error("Couldn't attach", e);
            throw e;
          }
        }}
      />
    </>
  );
}

/** Where this conversation's work went: every task spawned or adopted from it. */
function ChatTasks({ project, tasks }: { project: string; tasks: NonNullable<ThreadDetail["tasks"]> }) {
  const shown = tasks.slice(-3);
  return (
    <nav className="chat-tasks" aria-label="Tasks from this conversation">
      <span className="chat-tasks-label muted">Tasks from this chat</span>
      {tasks.length > shown.length && <span className="muted chat-tasks-label">+{tasks.length - shown.length}</span>}
      {shown.map((t) => (
        <Link key={t.ref} to={taskHref(project, t.ref)} className="chat-task-link" title={t.title}>
          <span className="cell-ref">{t.ref}</span>
          <StateBadge state={t.state} />
        </Link>
      ))}
    </nav>
  );
}

function ChatEmpty() {
  return (
    <div className="chat-empty">
      <span className="chat-empty-icon">
        <Sparkles size={22} strokeWidth={1.6} aria-hidden />
      </span>
      <h2 className="chat-empty-title">What are we working on?</h2>
    </div>
  );
}
