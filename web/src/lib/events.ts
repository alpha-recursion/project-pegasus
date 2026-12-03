import type { LucideIcon } from "lucide-react";
import {
  CirclePlay, Send, FileText, FileCheck, FilePen, Terminal, FlaskConical, Lightbulb, ShieldX, OctagonAlert,
  GitCommitHorizontal, Coins, Activity, TriangleAlert, Gauge, Save, CircleStop, Pause, Play, Dot,
} from "lucide-react";
import { EVENT_LABEL, EXIT_META, type Tone } from "./states";

export interface EventView {
  icon: LucideIcon;
  label: string;
  /** The one thing the event is about: a path, a command, a statement. */
  subject: string | null;
  mono: boolean;
  tone: Tone;
  detail: string | null;
}

const ICONS: Record<string, LucideIcon> = {
  RUN_STARTED: CirclePlay,
  PROMPT_SENT: Send,
  FILE_READ: FileText,
  FILE_EDITED: FilePen,
  COMMAND_RUN: Terminal,
  TEST_RUN: FlaskConical,
  DECISION: Lightbulb,
  SCOPE_DENIED: ShieldX,
  BLOCKER: OctagonAlert,
  COMMIT: GitCommitHorizontal,
  TOKEN_USAGE: Coins,
  HEARTBEAT: Activity,
  BUDGET_WARNING: TriangleAlert,
  BUDGET_EXCEEDED: Gauge,
  CHECKPOINT_WRITTEN: Save,
  RUN_ENDED: CircleStop,
  RESULT: FileCheck,
  TASK_PAUSED: Pause,
  TASK_RESUMED: Play,
};

function str(v: unknown): string | null {
  if (typeof v === "string" && v.trim()) return v;
  if (typeof v === "number") return String(v);
  return null;
}

/**
 * How a run event reads in a timeline. Payloads are free-form, so an unknown
 * kind still renders: its label is derived from the kind and no subject is
 * guessed.
 */
export function describeEvent(kind: string, payload: Record<string, unknown>): EventView {
  const p = payload ?? {};
  const icon = ICONS[kind] ?? Dot;
  const label = EVENT_LABEL[kind] ?? kind.replace(/_/g, " ").toLowerCase().replace(/^./, (c) => c.toUpperCase());
  let subject: string | null = null;
  let mono = false;
  let tone: Tone = "neutral";
  let detail: string | null = null;

  switch (kind) {
    case "FILE_READ":
    case "FILE_EDITED":
      subject = str(p.path) ?? str(p.file_path);
      mono = true;
      break;
    case "COMMAND_RUN":
      subject = str(p.command);
      mono = true;
      break;
    case "TEST_RUN":
      subject = str(p.command) ?? str(p.kind);
      mono = !!str(p.command);
      if (p.passed === true) tone = "success";
      if (p.passed === false) tone = "danger";
      break;
    case "DECISION":
      subject = str(p.statement);
      detail = str(p.rationale);
      tone = "violet";
      break;
    case "SCOPE_DENIED":
      subject = str(p.path);
      mono = true;
      detail = str(p.reason);
      tone = "danger";
      break;
    case "BLOCKER":
      subject = str(p.description) ?? str(p.message) ?? str(p.reason);
      tone = "warn";
      break;
    case "COMMIT":
      subject = str(p.subject) ?? str(p.message);
      detail = str(p.sha) ? String(p.sha).slice(0, 8) : null;
      tone = "info";
      break;
    case "PROMPT_SENT":
      subject = typeof p.chars === "number" ? `${p.chars.toLocaleString()} characters` : null;
      break;
    case "RESULT":
      // The text itself is shown under Overview → Output, not in the trace.
      subject = typeof p.chars === "number" ? `${p.chars.toLocaleString()} characters` : null;
      detail = p.truncated === true ? "Truncated when stored" : "Shown under Overview → Output";
      tone = "success";
      break;
    case "BUDGET_WARNING":
    case "BUDGET_EXCEEDED":
      subject = str(p.reason) ?? str(p.detail) ?? str(p.message);
      tone = "warn";
      break;
    case "RUN_ENDED":
      subject = str(p.exit_class) ? EXIT_META[String(p.exit_class)]?.label ?? str(p.exit_class) : null;
      detail = str(p.exit_detail) ?? str(p.detail);
      tone = p.exit_class === "SUCCESS" ? "success" : p.exit_class ? "warn" : "neutral";
      break;
    case "RUN_STARTED":
      subject = str(p.agent);
      tone = "accent";
      break;
    case "CHECKPOINT_WRITTEN":
      subject = str(p.phase) ?? str(p.summary);
      break;
    case "TASK_PAUSED":
    case "TASK_RESUMED":
      subject = str(p.by) ?? str(p.requested_by);
      break;
    default:
      subject = str(p.path) ?? str(p.command) ?? str(p.message) ?? null;
  }
  return { icon, label, subject, mono, tone, detail };
}
