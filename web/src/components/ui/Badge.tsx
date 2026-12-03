import type { ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import type { RiskTier, TaskState } from "../../api/types";
import { RISK_META, STATE_META, LIVE, type Tone } from "../../lib/states";

export function Chip({
  children,
  tone = "neutral",
  icon: Icon,
  mono,
  title,
  onRemove,
}: {
  children: ReactNode;
  tone?: Tone | "plain";
  icon?: LucideIcon;
  mono?: boolean;
  title?: string;
  onRemove?: () => void;
}) {
  return (
    <span className={`chip chip-${tone}${mono ? " chip-mono" : ""}`} title={title}>
      {Icon && <Icon size={13} strokeWidth={1.75} aria-hidden />}
      <span className="chip-text">{children}</span>
      {onRemove && (
        <button type="button" className="chip-x" onClick={onRemove} aria-label={`Remove ${String(children)}`}>
          ×
        </button>
      )}
    </span>
  );
}

export function StateBadge({ state, stop }: { state: TaskState; stop?: "pause" | "cancel" | null }) {
  const meta = STATE_META[state] ?? { label: state, tone: "neutral" as Tone, hint: "" };
  if (stop) {
    return (
      <span className="badge badge-neutral" title="A stop was requested; the run is winding down">
        <span className="dot dot-pulse" />
        {stop === "pause" ? "Pausing…" : "Cancelling…"}
      </span>
    );
  }
  return (
    <span className={`badge badge-${meta.tone}`} title={meta.hint}>
      <span className={`dot${LIVE.includes(state) ? " dot-pulse" : ""}`} />
      {meta.label}
    </span>
  );
}

export function RiskBadge({ risk, compact }: { risk: RiskTier; compact?: boolean }) {
  const meta = RISK_META[risk] ?? RISK_META.LOW;
  return (
    <span className={`risk risk-${risk.toLowerCase()}`} title={meta.hint}>
      <span className="risk-bars" aria-hidden>
        <i />
        <i />
        <i />
      </span>
      {compact ? risk[0] + risk.slice(1).toLowerCase() : meta.label}
    </span>
  );
}

export function Kbd({ children }: { children: ReactNode }) {
  return <kbd className="kbd">{children}</kbd>;
}
