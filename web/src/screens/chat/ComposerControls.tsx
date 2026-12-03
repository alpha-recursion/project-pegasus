import { useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Brain, ChevronDown, ChevronRight, CheckCircle2, CircleAlert, Code, Eye, FileDiff, FileText, FlaskConical, Gauge, ImagePlus, ListTree,
  Paperclip, Play, Plus, ScrollText, ShieldOff, ShieldQuestion, Shuffle, Sparkles, X, Folder,
} from "lucide-react";
import type { ChecksRun, ModelInfo, PermissionMode, PlanUsage, ThreadContext, ThreadScope, ThreadUsage } from "../../api/types";
import { Button, IconButton } from "../../components/ui/Button";
import { Chip } from "../../components/ui/Badge";
import { Input, Toggle } from "../../components/ui/Form";
import { Popover, MenuItem, MenuLabel, MenuDivider } from "../../components/ui/Popover";
import { Dialog } from "../../components/ui/Dialog";
import { Banner, ErrorState, SkeletonRows, Spinner, errorText } from "../../components/ui/Feedback";
import { CodeBlock } from "../../components/ui/CodeBlock";
import { ProviderMark, providerName } from "../../components/domain/ProviderMark";
import { useToast } from "../../components/ui/Toast";
import { api } from "../../api/client";
import { invalidate, useResource, type Resource } from "../../api/resource";
import { compact, duration, money, num, relativeTime } from "../../lib/format";
import type { TranscriptViewMode } from "./Transcript";

/* ---------- + menu ---------- */

export function PlusMenu({
  onAttach,
  onAttachImage,
  onRunChecks,
  onReviewChanges,
  coachAuto,
  onFallback,
  fallbackOn,
}: {
  onAttach: () => void;
  onAttachImage: () => void;
  onRunChecks: () => void;
  onReviewChanges: () => void;
  /** The automatic prompt coach in this chat, when the coach can run here. */
  coachAuto?: { on: boolean; set: (on: boolean) => void };
  /** Opens the usage-limit fallback settings for this chat (phase 7). */
  onFallback?: () => void;
  fallbackOn?: boolean;
}) {
  return (
    <Popover
      width={240}
      trigger={
        <button type="button" className="cchip cchip-icon" aria-label="Add context and tools" data-tip="Add context and tools" data-tip-side="top">
          <Plus size={16} strokeWidth={1.8} aria-hidden />
        </button>
      }
    >
      <MenuItem icon={Paperclip} onSelect={onAttach}>Attach files</MenuItem>
      <MenuItem icon={ImagePlus} onSelect={onAttachImage}>Add an image</MenuItem>
      <MenuDivider />
      <MenuItem icon={FlaskConical} onSelect={onRunChecks}>Run checks</MenuItem>
      <MenuItem icon={FileDiff} onSelect={onReviewChanges}>Review working tree</MenuItem>
      {coachAuto && (
        <>
          <MenuDivider />
          <MenuItem icon={Sparkles} onSelect={() => coachAuto.set(!coachAuto.on)}>
            {coachAuto.on ? "Stop auto-reviewing prompts here" : "Auto-review weak prompts here"}
          </MenuItem>
        </>
      )}
      {onFallback && (
        <>
          <MenuDivider />
          <MenuItem icon={Shuffle} onSelect={onFallback}>
            {fallbackOn ? "Usage-limit fallback: on" : "Usage-limit fallback…"}
          </MenuItem>
        </>
      )}
    </Popover>
  );
}

/** Attached files, shown above the input. Attaching never grants a write. */
export function ContextChips({ project, threadRef, context }: { project: string; threadRef: string; context: ThreadContext[] }) {
  const toast = useToast();
  if (context.length === 0) return null;
  return (
    <div className="composer-context" aria-label="Attached context">
      {context.map((c) => (
        <Chip
          key={c.id}
          icon={FileText}
          mono
          title={`${c.path}. Included in every turn's context; attaching never grants a write.`}
          onRemove={async () => {
            try {
              await api.detachThreadContext(project, threadRef, c.path);
              invalidate(`p:${project}:thread:${threadRef}`);
            } catch (e) {
              toast.error("Couldn't detach", e);
            }
          }}
        >
          {c.path.split("/").filter(Boolean).pop() ?? c.path}
        </Chip>
      ))}
    </div>
  );
}

/* ---------- Model details, shown at the foot of the model picker ---------- */

export function ModelFacts({ model, running }: { model: ModelInfo | undefined; running: boolean }) {
  // Only what changes a decision. Context size and pricing were here and were
  // noise in a menu used to switch models; the boundary note stays because an
  // advisory model must never look enforced.
  if (!model) return null;
  const advisory = model.capabilities.runtime && model.write_boundary === "advisory";
  if (!advisory && !running) return null;
  return (
    <>
      {advisory && (
        <p className="pop-foot-note">
          <ShieldOff size={12} aria-hidden /> Pegasus can't block {providerName(model.provider)}'s file writes. Allowed paths are instructions only.
        </p>
      )}
      {running && <p className="pop-foot-note">Switching takes effect from the next turn.</p>}
    </>
  );
}

/* ---------- Modes ----------
 * The mode is stored on the chat (thread.permission_mode, schema v19) and the
 * Claude Code hook reads it on every call (pegasus/permissions.py):
 *   Ask permissions    inside the allowed paths edits go ahead; anything else
 *                      pauses and asks you (allow once / allow the path / deny).
 *   Auto-accept edits  inside the allowed paths edits go ahead; anything else is refused.
 *   Plan               nothing in the repository changes; the model answers with a plan.
 * For an advisory model (Gemini) nothing can be held or refused, so each mode is
 * an instruction and the menu says so.
 */

/** No level chosen means the model decides, which is what "Auto" says. */
function effortLabel(e: string | null): string {
  if (!e) return "Auto";
  return e === "xhigh" ? "Extra high" : e[0].toUpperCase() + e.slice(1);
}

export const MODE_LABEL: Record<PermissionMode, string> = {
  ask: "Ask permissions",
  auto: "Auto-accept edits",
  plan: "Plan",
};

const TRANSCRIPT_VIEW_LABEL: Record<TranscriptViewMode, string> = {
  normal: "Normal",
  thinking: "Thinking",
  verbose: "Verbose",
};

export function TranscriptViewChip({
  mode,
  onChange,
}: {
  mode: TranscriptViewMode;
  onChange: (mode: TranscriptViewMode) => void;
}) {
  const label = TRANSCRIPT_VIEW_LABEL[mode];
  const Icon = mode === "thinking" ? Brain : mode === "verbose" ? ListTree : Eye;

  return (
    <Popover
      align="end"
      width={280}
      trigger={
        <button
          type="button"
          className="cchip"
          aria-label={`Transcript view: ${label}`}
          data-tip={`Transcript view: ${label}`}
          data-tip-side="bottom"
        >
          <Icon size={14} strokeWidth={1.8} aria-hidden />
          <span className="cchip-text cchip-label">{label}</span>
          <ChevronDown size={13} strokeWidth={1.8} aria-hidden className="cchip-caret" />
        </button>
      }
    >
      <MenuLabel>Transcript view</MenuLabel>
      <MenuItem icon={Eye} checked={mode === "normal"} onSelect={() => onChange("normal")}>
        <span className="menu-two-line">
          <span className="mode-name">Normal</span>
          <span className="menu-sub">Keep tool activity compact; group longer runs.</span>
        </span>
      </MenuItem>
      <MenuItem icon={Brain} checked={mode === "thinking"} onSelect={() => onChange("thinking")}>
        <span className="menu-two-line">
          <span className="mode-name">Thinking</span>
          <span className="menu-sub">Show reasoning summaries when available.</span>
        </span>
      </MenuItem>
      <MenuItem icon={ListTree} checked={mode === "verbose"} onSelect={() => onChange("verbose")}>
        <span className="menu-two-line">
          <span className="mode-name">Verbose</span>
          <span className="menu-sub">Show every tool call separately; expand for inputs and results.</span>
        </span>
      </MenuItem>
    </Popover>
  );
}

export function ModeChip({
  project,
  threadRef,
  mode,
  onMode,
  thinking,
  setThinking,
  advisory,
}: {
  project: string;
  threadRef: string;
  mode: PermissionMode;
  onMode: (m: PermissionMode) => Promise<void>;
  thinking: boolean;
  setThinking: (v: boolean) => void;
  /** The model's writes are not blocked by Pegasus, so the mode is only an instruction. */
  advisory: boolean;
}) {
  const scopeKey = `p:${project}:thread-scope:${threadRef}`;
  const scope = useResource<ThreadScope>(scopeKey, () => api.threadScope(project, threadRef));
  const [switching, setSwitching] = useState(false);

  const pick = async (m: PermissionMode) => {
    if (m === mode || switching) return;
    setSwitching(true);
    try {
      await onMode(m);
    } finally {
      setSwitching(false);
    }
  };

  const modeLabel = MODE_LABEL[mode];
  const advisoryNote = "Not enforced for this model: Pegasus cannot block or pause its file writes.";
  const Icon = mode === "plan" ? ScrollText : mode === "auto" ? Code : ShieldQuestion;

  const option = (m: PermissionMode, icon: typeof Code, sub: string) => (
    <MenuItem icon={icon} checked={mode === m} keepOpen disabled={switching} className="mode-option" onSelect={() => void pick(m)}>
      <span className="menu-two-line">
        <span className="mode-name">{MODE_LABEL[m]}</span>
        <span className="menu-sub">{sub}</span>
      </span>
    </MenuItem>
  );

  return (
    <Popover
      width={336}
      trigger={
        <button
          type="button"
          className={`cchip${mode === "auto" ? " is-write" : ""}${mode === "plan" ? " is-plan" : ""}${advisory ? " is-advisory" : ""}`}
          aria-label={`Mode: ${modeLabel}.${advisory ? ` ${advisoryNote}` : ""}`}
          data-tip={advisory ? advisoryNote : undefined}
          data-tip-side="top"
        >
          {advisory ? <ShieldOff size={14} strokeWidth={1.8} aria-hidden /> : <Icon size={14} strokeWidth={1.8} aria-hidden />}
          <span className="cchip-text cchip-label">{modeLabel}</span>
          <ChevronDown size={13} strokeWidth={1.8} aria-hidden className="cchip-caret" />
        </button>
      }
    >
      <MenuLabel>Modes</MenuLabel>
      {advisory && (
        <p className="mode-advisory">
          <ShieldOff size={13} aria-hidden />
          <span>
            Not enforced for this model. It runs its own tools and Pegasus cannot pause or refuse them, so the mode and the paths you allow
            are instructions it is asked to follow, not a boundary.
          </span>
        </p>
      )}
      {option(
        "ask",
        ShieldQuestion,
        advisory
          ? "Gemini can't stop to ask. Here it means: stay within the allowed paths."
          : "Edits inside the allowed paths go ahead. Anything else pauses and asks you.",
      )}
      {option(
        "auto",
        Code,
        advisory
          ? "Tells the model which paths it may edit. Nothing stops a write outside them."
          : "Edits inside the allowed paths go ahead. Anything else is refused.",
      )}
      {option(
        "plan",
        ScrollText,
        advisory
          ? "Asks the model to explore and propose a plan without editing files."
          : "Reads and proposes a plan. Pegasus refuses every change until you approve it.",
      )}
      {mode !== "plan" && <GrantPaths project={project} threadRef={threadRef} scope={scope} autoFocus={false} advisory={advisory} mode={mode} />}

      <MenuDivider />
      <div className="mode-reasoning">
        <Toggle checked={thinking} onChange={setThinking} label="Show reasoning" />
      </div>
    </Popover>
  );
}

function GrantPaths({
  project,
  threadRef,
  scope,
  autoFocus,
  advisory,
  mode,
}: {
  project: string;
  threadRef: string;
  scope: Resource<ThreadScope>;
  autoFocus: boolean;
  advisory: boolean;
  mode: PermissionMode;
}) {
  const toast = useToast();
  const scopeKey = `p:${project}:thread-scope:${threadRef}`;
  const [glob, setGlob] = useState("");
  const [grantError, setGrantError] = useState<string | null>(null);

  const grant = async () => {
    const g = glob.trim();
    if (!g) return;
    setGrantError(null);
    try {
      await api.grantThreadScope(project, threadRef, g);
      setGlob("");
      invalidate(scopeKey);
    } catch (e) {
      setGrantError(errorText(e));
    }
  };

  if (scope.error) return <div className="mode-grants"><ErrorState error={scope.error} onRetry={scope.reload} compact /></div>;
  if (!scope.data) return <div className="mode-grants"><SkeletonRows rows={1} cols={1} /></div>;
  const writes = scope.data.write;
  return (
    <div className="mode-grants">
      <div className="mode-grants-title">
        {advisory
          ? writes.length ? "Paths the model is asked to stay within" : "Name a path the model may edit"
          : writes.length ? "Allowed paths" : mode === "ask" ? "Allowed paths: none yet, so every edit asks" : "Allow a path to start editing"}
      </div>
      {writes.length > 0 && (
        <ul className="grant-list">
          {writes.map((w) => (
            <li key={w.id}>
              <span className="mono truncate grow" title={w.granted_by ? `${w.path_glob} · granted by ${w.granted_by}` : w.path_glob}>{w.path_glob}</span>
              <IconButton
                icon={X}
                size="sm"
                label={`Revoke ${w.path_glob}`}
                onClick={async () => {
                  try {
                    await api.revokeThreadScope(project, threadRef, w.path_glob);
                    invalidate(scopeKey);
                  } catch (e) {
                    toast.error("Couldn't revoke", e);
                  }
                }}
              />
            </li>
          ))}
        </ul>
      )}
      <form className="inline-form" onSubmit={(e) => { e.preventDefault(); void grant(); }}>
        <Input mono value={glob} onChange={(e) => setGlob(e.target.value)} placeholder="src/**" aria-label="Path glob to allow" autoFocus={autoFocus} />
        <Button type="submit" size="sm" icon={Plus} disabled={!glob.trim()}>Allow</Button>
      </form>
      {grantError && <div className="field-error">{grantError}</div>}
      <p className="pop-note">
        {advisory ? (
          <>Edits land in your working tree, not an isolated branch, and can reach outside it. Shell commands: decided by the model's own CLI, not Pegasus.</>
        ) : (
          <>Edits land in your working tree, not an isolated branch. Shell commands: <span className="mono">{scope.data.shell_policy}</span>.</>
        )}
      </p>
    </div>
  );
}

const SHORT: Record<string, string> = { medium: "Med", xhigh: "X-High" };
const shortEffort = (e: string | null) => (e ? SHORT[e] ?? effortLabel(e) : "Auto");

/** Auto (the model decides), then the model's own levels, as stops on one rail. Arrow keys move it. */
export function EffortSlider({ efforts, value, onChange }: { efforts: string[]; value: string | null; onChange: (v: string | null) => void }) {
  const stops: (string | null)[] = [null, ...efforts];
  const index = Math.max(0, stops.indexOf(value));
  const vars = { ["--stops" as string]: stops.length, ["--at" as string]: index };
  return (
    <div className="effort">
      <div className="effort-head">
        <span className="effort-title">Effort</span>
        <span className="effort-value">{effortLabel(value)}</span>
      </div>
      <div
        className="effort-rail"
        role="radiogroup"
        aria-label="Effort"
        style={vars}
        onKeyDown={(e) => {
          const step = e.key === "ArrowRight" || e.key === "ArrowUp" ? 1 : e.key === "ArrowLeft" || e.key === "ArrowDown" ? -1 : 0;
          if (!step) return;
          e.preventDefault();
          const next = Math.min(stops.length - 1, Math.max(0, index + step));
          onChange(stops[next]);
        }}
      >
        <span className="effort-fill" aria-hidden />
        {stops.map((s, i) => (
          <button
            key={s ?? "auto"}
            type="button"
            role="radio"
            aria-checked={i === index}
            aria-label={effortLabel(s)}
            tabIndex={i === index ? 0 : -1}
            style={{ ["--i" as string]: i }}
            className={`effort-stop${i < index ? " is-on" : ""}${i === index ? " is-current" : ""}`}
            onClick={() => onChange(s)}
          />
        ))}
      </div>
      <div className="effort-labels" style={vars} aria-hidden>
        {stops.map((s, i) => (
          <span key={s ?? "auto"} className={`effort-tick${i === index ? " is-current" : ""}`} style={{ ["--i" as string]: i }}>
            {shortEffort(s)}
          </span>
        ))}
      </div>
      <p className="effort-note">Higher effort thinks longer and uses more of your allowance.</p>
    </div>
  );
}

/** Effort as text next to the model, like Claude Code's "Low". Only for models that have levels. */
export function EffortChip({ efforts, value, onChange }: { efforts: string[]; value: string | null; onChange: (v: string | null) => void }) {
  if (efforts.length === 0) return null;
  return (
    <Popover
      width={300}
      trigger={
        <button type="button" className="cchip cchip-effort" aria-label={`Effort: ${effortLabel(value)}. Change effort`}>
          <span className="cchip-text">{effortLabel(value)}</span>
        </button>
      }
    >
      <EffortSlider efforts={efforts} value={value} onChange={onChange} />
    </Popover>
  );
}

/** The project this chat belongs to. A chat's project is fixed; a new chat picks one on Home. */
export function ProjectLabel({ name }: { name: string }) {
  return (
    <span className="cchip cchip-static" title={`This chat works in ${name}`}>
      <Folder size={14} strokeWidth={1.7} aria-hidden />
      <span className="cchip-text truncate">{name}</span>
    </span>
  );
}

/* ---------- Usage ---------- */

const PLAN_PROVIDERS = ["claude_code", "gemini_cli"];

function sessionWindow(u: PlanUsage | undefined) {
  return u?.available ? u.windows.find((w) => w.key === "five_hour") : undefined;
}

/** "Sep 22, 4:10pm (Asia/Kolkata)" reads as "4:10pm" today and "Sep 23, 4:10pm" otherwise. */
function shortReset(text: string): string {
  const bare = text.replace(/\s*\([^)]*\)\s*$/, "");
  const today = new Date().toLocaleDateString("en-US", { month: "short", day: "numeric" });
  return bare.startsWith(`${today}, `) ? bare.slice(today.length + 2) : bare;
}

function tone(pct: number | null | undefined): string {
  if (pct === null || pct === undefined) return "";
  return pct >= 90 ? " is-danger" : pct >= 70 ? " is-warn" : "";
}

function Ring({ pct }: { pct: number | null }) {
  const r = 5.5;
  const c = 2 * Math.PI * r;
  const filled = pct === null ? 0 : Math.min(100, Math.max(0, pct)) / 100;
  return (
    <svg width={15} height={15} viewBox="0 0 15 15" className="usage-ring" aria-hidden>
      <circle cx={7.5} cy={7.5} r={r} className="usage-ring-track" />
      <circle cx={7.5} cy={7.5} r={r} className="usage-ring-fill" strokeDasharray={`${c * filled} ${c}`} transform="rotate(-90 7.5 7.5)" />
    </svg>
  );
}

/**
 * The composer shows one number: the current provider's 5-hour window. Both
 * providers, and this chat's own spend, are one click away.
 */
export function UsageIndicator({ project, provider, threadUsage }: { project: string; provider: string | undefined; threadUsage: ThreadUsage | undefined }) {
  const planned = !!provider && PLAN_PROVIDERS.includes(provider);
  const usage = useResource<PlanUsage>(planned ? `usage:${provider}` : null, () => api.planUsage(provider!), { interval: 60000 });
  const w = sessionWindow(usage.data);
  const pct = w?.percent_used ?? null;
  const showPct = planned && !!w;
  const tip = showPct
    ? pct === null
      ? `${providerName(provider)}: 5-hour window not measured`
      : `${providerName(provider)}: ${Math.round(pct)}% of the 5-hour window used`
    : "Model usage";

  return (
    <Popover
      align="end"
      width={288}
      trigger={
        <button type="button" className={`cchip usage-chip${tone(pct)}`} aria-label={tip} data-tip={tip} data-tip-side="top">
          {showPct ? (
            <>
              <Ring pct={pct} />
              <span className="tabular">{pct === null ? "–" : `${Math.round(pct)}%`}</span>
            </>
          ) : (
            <Gauge size={15} strokeWidth={1.7} aria-hidden />
          )}
        </button>
      }
    >
      <div className="pop-pad usage-pop">
        <div className="pop-title">Model usage</div>
        {PLAN_PROVIDERS.map((p) => <UsageRow key={p} provider={p} current={p === provider} />)}
        {threadUsage && threadUsage.turns > 0 && (
          <div className="usage-chat">
            This chat · {num(threadUsage.turns)} {threadUsage.turns === 1 ? "turn" : "turns"}
            {threadUsage.input_tokens + threadUsage.output_tokens > 0 ? ` · ${compact(threadUsage.input_tokens + threadUsage.output_tokens)} tokens` : ""}
            {threadUsage.cost > 0 ? ` · ${money(threadUsage.cost)}` : ""}
          </div>
        )}
      </div>
      <MenuDivider />
      <UsageLink project={project} />
    </Popover>
  );
}

function UsageLink({ project }: { project: string }) {
  const navigate = useNavigate();
  return (
    <MenuItem icon={Gauge} hint="→" onSelect={() => navigate(`/p/${encodeURIComponent(project)}/insights`)}>
      Insights and usage
    </MenuItem>
  );
}

function UsageRow({ provider, current }: { provider: string; current: boolean }) {
  const usage = useResource<PlanUsage>(`usage:${provider}`, () => api.planUsage(provider), { interval: 60000 });
  const u = usage.data;
  const w = sessionWindow(u);
  const pct = w?.percent_used ?? null;
  const resets = w ? (w.resets_text ? shortReset(w.resets_text) : w.resets_at ? relativeTime(w.resets_at) : null) : null;
  return (
    <div className={`usage-row${current ? " is-current" : ""}`}>
      <div className="usage-row-head">
        <ProviderMark provider={provider} size={18} />
        <span className="grow">{providerName(provider)}</span>
        <span className={`usage-row-pct tabular${tone(pct)}`}>{!u ? "" : !u.available ? "—" : pct === null ? "–" : `${Math.round(pct)}%`}</span>
      </div>
      <div className="usage-row-sub">
        {!u ? (usage.error ? "Couldn't read usage" : "Reading…") : !u.available ? (u.reason ?? "Not set up on this machine") : `5h window${resets ? ` · resets ${resets}` : ""}`}
      </div>
    </div>
  );
}

/* ---------- Checks and working tree ---------- */

export function ChecksDialog({ project, threadRef, open, onClose }: { project: string; threadRef: string; open: boolean; onClose: () => void }) {
  const [checks, setChecks] = useState<ChecksRun | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);
  const run = async () => {
    setChecking(true);
    setCheckError(null);
    try {
      setChecks(await api.threadChecks(project, threadRef));
    } catch (e) {
      setCheckError(errorText(e));
    } finally {
      setChecking(false);
    }
  };
  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="Checks"
      description="Runs the project's allowlisted checks against the working tree. The model cannot choose the command."
      width={640}
      footer={
        <Button variant="primary" icon={Play} loading={checking} onClick={run}>
          {checking ? "Running checks…" : checks ? "Run again" : "Run checks"}
        </Button>
      }
    >
      {checkError && <div className="field-error">{checkError}</div>}
      {checks ? <ChecksResult checks={checks} /> : !checking && !checkError && <p className="panel-empty">Nothing has run in this session yet.</p>}
      {checking && !checks && <div className="row muted"><Spinner /> Running checks…</div>}
    </Dialog>
  );
}

function ChecksResult({ checks }: { checks: ChecksRun }) {
  if (!checks.ran) return <p className="field-help">{checks.reason ?? "No checks ran."}</p>;
  const fresh = checks.newly_failing ?? [];
  const old = checks.still_failing ?? [];
  const fixed = checks.newly_passing ?? [];
  const baseline = checks.baseline_commit ? checks.baseline_commit.slice(0, 12) : null;
  // The verdict is the backend's: nothing newly failing against a baseline, or
  // all-green when there is none. The summary only puts it into words.
  const summary = checks.passed
    ? old.length
      ? `No new failures · ${old.length} already failing before this change`
      : "All checks passed"
    : fresh.length
      ? `${fresh.length} new failure${fresh.length === 1 ? "" : "s"}`
      : "Some checks failed";
  return (
    <div className="stack">
      <div className={`checks-summary ${checks.passed ? "is-pass" : "is-fail"}`}>
        {checks.passed ? <CheckCircle2 size={16} aria-hidden /> : <CircleAlert size={16} aria-hidden />}
        <span>{summary}</span>
        <span className="faint">· {duration(checks.seconds)}</span>
      </div>
      {checks.reason && (
        <Banner tone="info">{checks.reason}</Banner>
      )}
      {checks.compared && (fresh.length > 0 || old.length > 0 || fixed.length > 0) && (
        <div className="stack">
          {fresh.length > 0 && (
            <div className="check-group is-new">
              <div className="check-group-title">
                <CircleAlert size={14} aria-hidden /> Newly failing
              </div>
              <ul>{fresh.map((f) => <li key={f} className="mono">{f}</li>)}</ul>
            </div>
          )}
          {old.length > 0 && <AlreadyFailing items={old} baseline={baseline} />}
          {fixed.length > 0 && (
            <div className="check-group is-fixed">
              <div className="check-group-title">
                <CheckCircle2 size={14} aria-hidden /> Newly passing
              </div>
              <ul>{fixed.map((f) => <li key={f} className="mono">{f}</li>)}</ul>
            </div>
          )}
        </div>
      )}
      {checks.checks.map((c, i) => (
        <div key={i} className="check-item">
          <div className="row">
            <Chip tone={c.passed ? "success" : "danger"}>{c.kind.toLowerCase()}</Chip>
            <span className="mono truncate grow" title={c.command}>{c.command}</span>
            <span className="faint">{duration(c.seconds)}</span>
          </div>
          {c.timed_out && <div className="field-error">Timed out.</div>}
          {c.failing.length > 0 && (
            <ul className="check-failing">
              {c.failing.map((f) => <li key={f} className="mono">{f}</li>)}
            </ul>
          )}
          {!c.passed && c.stderr_tail && <CodeBlock code={c.stderr_tail} compact maxHeight={160} wrap />}
        </div>
      ))}
    </div>
  );
}

/** Failures that were already there at the baseline: listed, collapsed, never blamed. */
function AlreadyFailing({ items, baseline }: { items: string[]; baseline: string | null }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="check-group is-old">
      <button type="button" className="disclosure check-group-title" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        {open ? <ChevronDown size={14} aria-hidden /> : <ChevronRight size={14} aria-hidden />}
        {items.length} already failing{baseline ? ` at ${baseline}` : ""} — not caused by this change
      </button>
      {open && <ul>{items.map((f) => <li key={f} className="mono">{f}</li>)}</ul>}
    </div>
  );
}
