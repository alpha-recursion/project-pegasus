import { useEffect, useState, type ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import {
  Brain, ChevronDown, ChevronRight, FileText, FilePen, Terminal, Search, Globe, Wrench, ShieldX, CircleAlert,
  CheckCircle2, Square, Info, ListPlus, BookmarkPlus, FlaskConical, FolderSearch, Activity, FileDiff, Layers,
} from "lucide-react";
import type { CoachReview, ContentBlock, Message, ModelInfo } from "../../api/types";
import { RefinedMarker } from "./Coach";
import { MessageActions, type TranscriptActions } from "./MessageActions";
import { Markdown } from "../../components/ui/Markdown";
import { CodeBlock } from "../../components/ui/CodeBlock";
import { Spinner } from "../../components/ui/Feedback";
import { ProviderMark } from "../../components/domain/ProviderMark";
import { absoluteTime, clockTime, compact, money } from "../../lib/format";
import type { LiveTurn, LiveTool } from "./useTurn";
import { ErrorCard } from "../../components/domain/ErrorCard";
import {
  editStats, insideProject, relativePath, toolLabel, toolPath, toolVerb, turnFooters, type FileChange,
} from "./toolSummary";

/** What the transcript can open beside itself (the chat's right-hand pane). */
export interface TranscriptLinks {
  /** The project's folder, to show tool paths relative to it. */
  root?: string;
  onOpenFile?: (path: string) => void;
  onOpenDiff?: (path?: string) => void;
}

/** A run of this many tool calls or more is folded into one line. */
const GROUP_AT = 3;
const MAX_TOOL_INPUT_CHARS = 16000;

export type TranscriptViewMode = "normal" | "thinking" | "verbose";

/** True when a failed reply's only text is the error itself, repeated by the CLI. */
function echoesError(m: Message): boolean {
  const text = m.content.map((b) => b.text ?? "").join(" ").trim();
  return !!text && !!m.error && m.error.includes(text);
}

const TOOL_ICON: [RegExp, LucideIcon][] = [
  [/^(read|read_file|view|view_file|cat)$/i, FileText],
  [/(write|edit|multiedit|notebookedit|edit_file|write_file|replace)/i, FilePen],
  [/(bash|terminal|shell|command)/i, Terminal],
  [/(grep|search|glob|find|list_files|list_dir|ls)/i, FolderSearch],
  [/(web|fetch|url)/i, Globe],
  [/remember/i, BookmarkPlus],
  [/spawn_task/i, ListPlus],
  [/task_status/i, Activity],
  [/run_checks/i, FlaskConical],
  [/search/i, Search],
];

function toolIcon(name: string | null | undefined): LucideIcon {
  for (const [re, icon] of TOOL_ICON) if (name && re.test(name)) return icon;
  return Wrench;
}

function toolSubject(b: ContentBlock): string {
  const input = b.tool_input ?? {};
  for (const k of ["file_path", "notebook_path", "path", "TargetFile", "AbsolutePath", "command", "CommandLine", "pattern", "query", "Query", "url", "Url", "title"]) {
    const v = (input as Record<string, unknown>)[k];
    if (typeof v === "string" && v) return v;
  }
  return "";
}

/** Tool results live in USER-role messages; index them so each call shows its outcome. */
export function indexResults(messages: Message[]): Map<string, ContentBlock> {
  const out = new Map<string, ContentBlock>();
  for (const m of messages) for (const b of m.content) if (b.kind === "TOOL_RESULT" && b.tool_id) out.set(b.tool_id, b);
  return out;
}

function isOnlyToolResults(m: Message) {
  return m.content.length > 0 && m.content.every((b) => b.kind === "TOOL_RESULT");
}

function Reasoning({ text, live, mode }: { text: string; live?: boolean; mode: TranscriptViewMode }) {
  const [open, setOpen] = useState(mode !== "normal");
  useEffect(() => setOpen(mode !== "normal"), [mode]);
  return (
    <div className="reasoning">
      <button type="button" className="reasoning-head" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <Brain size={15} strokeWidth={1.7} aria-hidden />
        <span>{live ? "Reasoning…" : "Reasoning"}</span>
        {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
      </button>
      {open && <div className="reasoning-body">{text}</div>}
    </div>
  );
}

function Stat({ add, del }: { add: number; del: number }) {
  return (
    <span className="diff-stat tabular">
      <span className="diff-plus">+{add}</span>
      <span className="diff-minus">−{del}</span>
    </span>
  );
}

function ToolRow({
  name,
  subject,
  input,
  state,
  result,
  links,
}: {
  name: string;
  subject: string;
  input?: Record<string, unknown>;
  state: LiveTool["state"];
  result?: ContentBlock;
  links?: TranscriptLinks;
}) {
  const [open, setOpen] = useState(false);
  const Icon = toolIcon(name);
  const canOpen = !!result?.content;
  const verb = toolVerb(name);
  const fileTool = verb === "read" || verb === "edit" || verb === "write";
  const rawPath = input ? toolPath(input) : fileTool ? subject : "";
  const path = rawPath ? relativePath(rawPath, links?.root) : "";
  const shown = path || subject;
  const openable = !!path && !!links?.onOpenFile && insideProject(rawPath, links?.root) && state !== "denied";
  const stats = editStats(name, input);
  const inputText = input ? JSON.stringify(input, null, 2) : "";
  const hasInput = !!inputText && Object.keys(input ?? {}).length > 0;
  const detailsAvailable = canOpen || hasInput;
  const shownInput = inputText.length > MAX_TOOL_INPUT_CHARS
    ? `${inputText.slice(0, MAX_TOOL_INPUT_CHARS)}\n… Tool input truncated`
    : inputText;
  return (
    <div className={`tool tool-${state}`}>
      <div className={`tool-head${detailsAvailable ? " is-toggle" : ""}`} onClick={() => detailsAvailable && setOpen((o) => !o)}>
        <Icon size={15} strokeWidth={1.7} aria-hidden className="tool-icon" />
        <span className="tool-name" title={name}>{toolLabel(name)}</span>
        {shown &&
          (openable ? (
            <button
              type="button"
              className="tool-subject tool-subject-link mono truncate"
              title={`Open ${path} in the file viewer`}
              onClick={(e) => {
                e.stopPropagation();
                links?.onOpenFile?.(path);
              }}
            >
              {path}
            </button>
          ) : (
            <span className="tool-subject mono truncate" title={shown}>
              {shown}
            </span>
          ))}
        {stats && state !== "denied" && <Stat add={stats.add} del={stats.del} />}
        <span className="spacer" />
        {state === "running" && <Spinner size={13} />}
        {state === "denied" && (
          <span className="tool-flag tool-flag-denied" title="Pegasus refused this call: it is outside the write scope granted to this conversation">
            <ShieldX size={13} aria-hidden /> Denied by scope
          </span>
        )}
        {state === "failed" && (
          <span className="tool-flag tool-flag-failed">
            <CircleAlert size={13} aria-hidden /> Failed
          </span>
        )}
        {state === "done" && <CheckCircle2 size={14} className="tool-ok" aria-label="Done" />}
        {detailsAvailable && (
          <button
            type="button"
            className="tool-chevron"
            aria-expanded={open}
            aria-label={open ? `Hide details for ${toolLabel(name)}` : `Show details for ${toolLabel(name)}`}
            onClick={(e) => {
              e.stopPropagation();
              setOpen((o) => !o);
            }}
          >
            {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          </button>
        )}
      </div>
      {open && detailsAvailable && (
        <div className="tool-body">
          {hasInput && (
            <div className="tool-detail">
              <span className="tool-detail-label">Input</span>
              <CodeBlock code={shownInput} compact maxHeight={240} wrap />
            </div>
          )}
          {result?.content && (
            <div className="tool-detail">
              <span className="tool-detail-label">Result</span>
              <CodeBlock code={result.content} compact maxHeight={320} wrap />
            </div>
          )}
        </div>
      )}
    </div>
  );
}

const PLURAL: Record<string, [string, string]> = {
  read: ["read 1 file", "read # files"],
  edit: ["edited 1 file", "made # edits"],
  write: ["wrote 1 file", "wrote # files"],
  run: ["ran 1 command", "ran # commands"],
  search: ["searched once", "searched # times"],
  fetch: ["fetched 1 page", "fetched # pages"],
  other: ["used 1 other tool", "used # other tools"],
};

/** "Read 3 files, made 2 edits" - what a folded run of tool calls did. */
export function summarizeTools(names: string[]): string {
  const counts = new Map<string, number>();
  for (const n of names) counts.set(toolVerb(n), (counts.get(toolVerb(n)) ?? 0) + 1);
  const parts = [...counts.entries()].map(([verb, n]) => (n === 1 ? PLURAL[verb][0] : PLURAL[verb][1].replace("#", String(n))));
  const text = parts.join(", ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function ToolGroup({ names, flagged, children }: { names: string[]; flagged: "denied" | "failed" | null; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="tool-group">
      <button type="button" className="tool-group-head" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <Layers size={15} strokeWidth={1.7} aria-hidden className="tool-icon" />
        <span className="tool-name truncate">{summarizeTools(names)}</span>
        <span className="faint tool-group-count">{names.length} calls</span>
        <span className="spacer" />
        {flagged === "denied" && (
          <span className="tool-flag tool-flag-denied">
            <ShieldX size={13} aria-hidden /> Some denied
          </span>
        )}
        {flagged === "failed" && (
          <span className="tool-flag tool-flag-failed">
            <CircleAlert size={13} aria-hidden /> Some failed
          </span>
        )}
        {open ? <ChevronDown size={14} className="faint" /> : <ChevronRight size={14} className="faint" />}
      </button>
      {open && <div className="tool-group-body">{children}</div>}
    </div>
  );
}

function blockState(b: ContentBlock, results: Map<string, ContentBlock>): LiveTool["state"] {
  const r = b.tool_id ? results.get(b.tool_id) : undefined;
  return !r ? "done" : r.denied ? "denied" : r.is_error ? "failed" : "done";
}

function Block({
  b,
  results,
  links,
  mode,
}: {
  b: ContentBlock;
  results: Map<string, ContentBlock>;
  links?: TranscriptLinks;
  mode: TranscriptViewMode;
}) {
  switch (b.kind) {
    case "THINKING":
      return b.text ? <Reasoning text={b.text} mode={mode} /> : null;
    case "TEXT":
      return b.text ? <Markdown text={b.text} /> : null;
    case "CODE":
      return <CodeBlock code={b.text ?? ""} language={b.language ?? undefined} title={b.language ?? undefined} />;
    case "TOOL_USE": {
      const r = b.tool_id ? results.get(b.tool_id) : undefined;
      return <ToolRow name={b.tool_name ?? "tool"} subject={toolSubject(b)} input={b.tool_input} state={blockState(b, results)} result={r} links={links} />;
    }
    case "IMAGE":
      return b.data ? <img className="msg-image" alt="" src={`data:${b.media_type ?? "image/png"};base64,${b.data}`} /> : null;
    case "FILE":
      return (
        <div className="msg-file">
          <FileText size={15} aria-hidden /> <span className="mono">{b.path ?? "attached file"}</span>
        </div>
      );
    default:
      return null;
  }
}

function Blocks({
  blocks,
  results,
  links,
  mode,
}: {
  blocks: ContentBlock[];
  results: Map<string, ContentBlock>;
  links?: TranscriptLinks;
  mode: TranscriptViewMode;
}) {
  // Consecutive tool calls fold into one line once there are enough of them to
  // bury the answer; a lone call or two stays visible as it is.
  const out: ReactNode[] = [];
  let i = 0;
  while (i < blocks.length) {
    if (blocks[i].kind === "TOOL_USE") {
      let j = i;
      while (j < blocks.length && (blocks[j].kind === "TOOL_USE" || (blocks[j].kind === "TEXT" && !blocks[j].text?.trim()))) j++;
      const run = blocks.slice(i, j).filter((b) => b.kind === "TOOL_USE");
      if (mode !== "verbose" && run.length >= GROUP_AT) {
        const states = run.map((b) => blockState(b, results));
        const flagged = states.includes("denied") ? "denied" : states.includes("failed") ? "failed" : null;
        out.push(
          <ToolGroup key={i} names={run.map((b) => b.tool_name ?? "tool")} flagged={flagged}>
            {run.map((b, k) => (
              <Block key={k} b={b} results={results} links={links} mode={mode} />
            ))}
          </ToolGroup>,
        );
      } else {
        run.forEach((b, k) => out.push(<Block key={`${i}-${k}`} b={b} results={results} links={links} mode={mode} />));
      }
      i = j;
      continue;
    }
    out.push(<Block key={i} b={blocks[i]} results={results} links={links} mode={mode} />);
    i++;
  }
  return <>{out}</>;
}

/** "2 files changed +14 −3", per turn; each file opens the Diff pane on it. */
function TurnFiles({ files, onOpenDiff }: { files: FileChange[]; onOpenDiff?: (path?: string) => void }) {
  const add = files.reduce((n, f) => n + f.add, 0);
  const del = files.reduce((n, f) => n + f.del, 0);
  return (
    <div className="turn-files" aria-label="Files this turn changed">
      <button type="button" className="turn-files-total" onClick={() => onOpenDiff?.()} disabled={!onOpenDiff} title="Open the working-tree diff">
        <FileDiff size={14} aria-hidden />
        <span>{files.length === 1 ? "1 file changed" : `${files.length} files changed`}</span>
        <Stat add={add} del={del} />
      </button>
      {files.map((f) => (
        <button key={f.path} type="button" className="turn-file mono" onClick={() => onOpenDiff?.(f.path)} disabled={!onOpenDiff} title={`Show ${f.path} in the diff`}>
          <span className="truncate">{f.path.split("/").pop()}</span>
        </button>
      ))}
    </div>
  );
}

function MessageMeta({
  m,
  model,
  switchedFrom,
  continuedOn,
}: {
  m: Message;
  model?: ModelInfo;
  switchedFrom?: string;
  continuedOn?: string;
}) {
  const tokens = m.input_tokens + m.output_tokens;
  return (
    <div className="msg-meta">
      <ProviderMark provider={m.provider} size={20} />
      <span className="msg-model">{model?.display_name ?? m.model_key ?? "Assistant"}</span>
      {switchedFrom && <span className="msg-switched">switched from {switchedFrom}</span>}
      {continuedOn && (
        <span className="msg-switched" title="Another account answered from here; it was sent the conversation so far">
          continued on {continuedOn}
        </span>
      )}
      <time dateTime={m.created_at} title={absoluteTime(m.created_at)} className="faint">
        {clockTime(m.created_at)}
      </time>
      {tokens > 0 && (
        <span className="faint msg-usage" title={`${m.input_tokens} in · ${m.output_tokens} out · ${m.cache_read_tokens} cache read`}>
          · {compact(tokens)} tokens{m.cost ? ` · ${money(m.cost)}` : ""}
        </span>
      )}
    </div>
  );
}

export function Transcript({
  messages,
  live,
  mode,
  models,
  liveModel,
  links,
  accountNames,
  coachReviews,
  actions,
}: {
  /** Copy, retry and edit under messages; absent, only copy is offered. */
  actions?: TranscriptActions;
  messages: Message[];
  mode: TranscriptViewMode;
  /** Message id -> the prompt-coach review behind it, for "Refined by Gemini". */
  coachReviews?: Map<number, CoachReview>;
  live: LiveTurn | null;
  models: Map<string, ModelInfo>;
  /** Account key -> the person's name for it, for "continued on ...". */
  accountNames?: Map<string, string>;
  /** The model the in-flight turn is going to - the thread's current one. */
  liveModel?: ModelInfo;
  links?: TranscriptLinks;
}) {
  const results = indexResults(messages);
  const footers = turnFooters(messages, results, links?.root);
  // Which model answered matters more here than in a one-vendor app, because it
  // changes mid-thread: every assistant turn names it, and a change is called out.
  const nameOf = (key: string | null) => (key ? models.get(key)?.display_name ?? key : "another model");
  let previousModel: string | null | undefined;
  // The account that answered last. Only a change between two *known* accounts
  // is called out: a turn from before accounts were recorded says nothing.
  let previousAccount: string | null | undefined;
  // Retry belongs to the newest answer only: retrying anything earlier would
  // answer a question the conversation has moved past.
  const lastAssistant = [...messages].reverse().find((x) => x.role === "ASSISTANT");
  const lastFallback = [...messages].reverse().find((x) => x.role === "SYSTEM" && x.stop_reason === "quota_fallback");
  const earlier = live && mode !== "verbose" ? live.tools.slice(0, -GROUP_AT) : [];
  const latest = live ? (mode === "verbose" || live.tools.length <= GROUP_AT + 1 ? live.tools : live.tools.slice(-GROUP_AT)) : [];
  return (
    <div className="transcript">
      {messages.map((m) => {
        if (m.role === "USER" && isOnlyToolResults(m)) return null;
        if (m.role === "SYSTEM") {
          // A usage-limit fallback (phase 7) names the model that hit the limit;
          // only the newest one offers to return to it, and only while the chat is elsewhere.
          const back =
            m.stop_reason === "quota_fallback" && m.id === lastFallback?.id && m.model_key && actions?.onSwitchBack && actions.currentModel !== m.model_key
              ? m.model_key
              : null;
          return (
            <div key={m.id} className="msg-system">
              <Info size={14} aria-hidden />
              <span>{m.content.map((b) => b.text).filter(Boolean).join(" ") || m.error || "System note"}</span>
              {back && (
                <button type="button" className="msg-system-action" disabled={actions?.busy} onClick={() => actions?.onSwitchBack?.(back)}>
                  Switch back to {nameOf(back)}
                </button>
              )}
            </div>
          );
        }
        if (m.role === "USER") {
          return (
            <div key={m.id} className="msg msg-user">
              <div className="bubble">
                <Blocks blocks={m.content.filter((b) => b.kind !== "TOOL_RESULT")} results={results} links={links} mode={mode} />
              </div>
              {coachReviews?.get(m.id)?.outcome === "sent_improved" && <RefinedMarker review={coachReviews.get(m.id)!} />}
              <MessageActions m={m} actions={actions} edit />
            </div>
          );
        }
        const model = m.model_key ? models.get(m.model_key) : undefined;
        const switchedFrom = previousModel !== undefined && m.model_key !== previousModel ? nameOf(previousModel) : undefined;
        previousModel = m.model_key;
        const account = m.account_key ?? null;
        const continuedOn =
          account && previousAccount && account !== previousAccount ? accountNames?.get(account) ?? account : undefined;
        if (account) previousAccount = account;
        const files = footers.get(m.id);
        return (
          <article key={m.id} className="msg msg-assistant">
            <MessageMeta m={m} model={model} switchedFrom={switchedFrom} continuedOn={continuedOn} />
            <div className="msg-body">
              {/* A CLI often repeats its error as the reply's only text; shown once, explained, is enough. */}
              {!(m.state === "FAILED" && m.error_info && echoesError(m)) && (
                <Blocks blocks={m.content} results={results} links={links} mode={mode} />
              )}
              {m.state === "FAILED" && m.error_info && <ErrorCard info={m.error_info} compact />}
              {m.state === "FAILED" && !m.error_info && (
                <div className="msg-error" role="alert">
                  <CircleAlert size={15} aria-hidden />
                  <span>{m.error || "The turn failed."} Whatever arrived before the failure is kept above.</span>
                </div>
              )}
              {m.state === "CANCELLED" && (
                <div className="msg-note">
                  <Square size={13} aria-hidden /> Stopped. What arrived before the stop is kept.
                </div>
              )}
              {m.state === "STREAMING" && !live && (
                <div className="msg-note">
                  <Info size={13} aria-hidden /> This turn was interrupted before it finished.
                </div>
              )}
              {files && <TurnFiles files={files} onOpenDiff={links?.onOpenDiff} />}
            </div>
            {m.state !== "STREAMING" && <MessageActions m={m} actions={actions} retry={!live && m.id === lastAssistant?.id} />}
          </article>
        );
      })}

      {live && (
        <article className="msg msg-assistant is-live" aria-live="polite" aria-busy="true">
          <div className="msg-meta">
            {liveModel ? (
              <>
                <ProviderMark provider={liveModel.provider} size={20} />
                <span className="msg-model">{liveModel.display_name}</span>
                <Spinner size={13} />
                <span className="faint">{live.status ?? (live.text ? "Writing" : live.tools.length ? "Working" : "Starting")}</span>
              </>
            ) : (
              <>
                <Spinner size={16} />
                <span className="msg-model">{live.status ?? (live.text ? "Writing" : live.tools.length ? "Working" : "Starting")}</span>
              </>
            )}
            {live.usage && (
              <span className="faint msg-usage">
                · {compact(live.usage.input_tokens + live.usage.output_tokens)} tokens
                {live.usage.cost !== null ? ` · ${money(live.usage.cost)}` : ""}
              </span>
            )}
          </div>
          <div className="msg-body">
            {live.thinking && <Reasoning text={live.thinking} live mode={mode} />}
            {mode !== "verbose" && live.tools.length > GROUP_AT + 1 && (
              <ToolGroup names={earlier.map((t) => t.tool)} flagged={null}>
                {earlier.map((t) => (
                  <ToolRow key={t.id} name={t.tool} subject={t.subject} state={t.state} links={links} />
                ))}
              </ToolGroup>
            )}
            {latest.map((t) => (
              <ToolRow key={t.id} name={t.tool} subject={t.subject} state={t.state} links={links} />
            ))}
            {live.text ? (
              <Markdown text={live.text} />
            ) : !live.tools.length && !live.thinking ? (
              <div className="typing" aria-label="Waiting for the first words">
                <i />
                <i />
                <i />
              </div>
            ) : null}
          </div>
        </article>
      )}
    </div>
  );
}
