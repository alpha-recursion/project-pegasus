import { Component, type ErrorInfo, type ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import { AlertTriangle, CircleAlert, Info, RotateCw, CheckCircle2 } from "lucide-react";
import { ApiError } from "../../api/client";
import { Button } from "./Button";

export function Spinner({ size = 16, className }: { size?: number; className?: string }) {
  return (
    <svg
      className={`spinner${className ? ` ${className}` : ""}`}
      width={size}
      height={size}
      viewBox="0 0 24 24"
      aria-hidden
    >
      <circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" strokeOpacity="0.2" strokeWidth="3" />
      <path d="M21 12a9 9 0 0 0-9-9" fill="none" stroke="currentColor" strokeWidth="3" strokeLinecap="round" />
    </svg>
  );
}

export function Skeleton({ w, h = 14, r, className }: { w?: number | string; h?: number | string; r?: number; className?: string }) {
  return (
    <span
      className={`skeleton${className ? ` ${className}` : ""}`}
      style={{ width: w ?? "100%", height: h, borderRadius: r }}
      aria-hidden
    />
  );
}

/** Placeholder shaped like a list of rows, so content does not jump in. */
export function SkeletonRows({ rows = 5, cols = 4 }: { rows?: number; cols?: number }) {
  return (
    <div className="skeleton-rows" role="status" aria-label="Loading">
      {Array.from({ length: rows }).map((_, i) => (
        <div className="skeleton-row" key={i}>
          {Array.from({ length: cols }).map((__, j) => (
            <Skeleton key={j} w={j === 0 ? "38%" : `${14 + ((i + j) % 3) * 6}%`} />
          ))}
        </div>
      ))}
    </div>
  );
}

export function SkeletonCards({ count = 4, height = 120 }: { count?: number; height?: number }) {
  return (
    <div className="card-grid" role="status" aria-label="Loading">
      {Array.from({ length: count }).map((_, i) => (
        <div className="card" key={i} style={{ minHeight: height }}>
          <Skeleton w="45%" h={16} />
          <div style={{ height: 14 }} />
          <Skeleton w="70%" />
          <div style={{ height: 8 }} />
          <Skeleton w="30%" h={24} />
        </div>
      ))}
    </div>
  );
}

export function EmptyState({
  icon: Icon,
  title,
  children,
  action,
  compact,
}: {
  icon: LucideIcon;
  title: string;
  children?: ReactNode;
  action?: ReactNode;
  compact?: boolean;
}) {
  return (
    <div className={`empty${compact ? " empty-compact" : ""}`}>
      <span className="empty-icon">
        <Icon size={compact ? 18 : 22} strokeWidth={1.6} aria-hidden />
      </span>
      <div className="empty-title">{title}</div>
      {children && <div className="empty-body">{children}</div>}
      {action && <div className="empty-action">{action}</div>}
    </div>
  );
}

export function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.detail;
  if (error instanceof Error) return error.message;
  return String(error ?? "Something went wrong");
}

export function ErrorState({ error, onRetry, compact }: { error: unknown; onRetry?: () => void; compact?: boolean }) {
  const offline = error instanceof ApiError && error.status === 0;
  return (
    <div className={`empty empty-error${compact ? " empty-compact" : ""}`} role="alert">
      <span className="empty-icon">
        <CircleAlert size={20} strokeWidth={1.6} aria-hidden />
      </span>
      <div className="empty-title">{offline ? "Backend unreachable" : "Couldn't load this"}</div>
      <div className="empty-body">{errorText(error)}</div>
      {onRetry && (
        <div className="empty-action">
          <Button icon={RotateCw} size="sm" onClick={onRetry}>
            Retry
          </Button>
        </div>
      )}
    </div>
  );
}

export class ErrorBoundary extends Component<
  { children: ReactNode; fallback?: ReactNode },
  { hasError: boolean; error: unknown }
> {
  state = { hasError: false, error: null };
  static getDerivedStateFromError(error: unknown) {
    return { hasError: true, error };
  }
  componentDidCatch(error: unknown, info: ErrorInfo) {
    console.error("ErrorBoundary caught:", error, info);
  }
  render() {
    if (this.state.hasError) {
      return (
        this.props.fallback || (
          <div style={{ padding: 32, display: "flex", justifyContent: "center" }}>
            <ErrorState
              error={this.state.error}
              onRetry={() => this.setState({ hasError: false, error: null })}
            />
          </div>
        )
      );
    }
    return this.props.children;
  }
}

type BannerTone = "warn" | "danger" | "info" | "success";
const BANNER_ICON: Record<BannerTone, LucideIcon> = {
  warn: AlertTriangle,
  danger: CircleAlert,
  info: Info,
  success: CheckCircle2,
};

/** The reference's "read-only mode" strip: one condition, one way out. */
export function Banner({
  tone = "warn",
  children,
  action,
  icon,
}: {
  tone?: BannerTone;
  children: ReactNode;
  action?: ReactNode;
  icon?: LucideIcon;
}) {
  const Icon = icon ?? BANNER_ICON[tone];
  return (
    <div className={`banner banner-${tone}`} role={tone === "danger" ? "alert" : "status"}>
      <Icon size={18} strokeWidth={1.75} aria-hidden className="banner-icon" />
      <div className="banner-text">{children}</div>
      {action && <div className="banner-action">{action}</div>}
    </div>
  );
}

export function Meter({
  value,
  max,
  tone,
  label,
}: {
  value: number | null;
  max: number | null;
  tone?: "accent" | "warn" | "danger" | "success";
  label?: string;
}) {
  const pct = value !== null && max ? Math.min(100, Math.max(0, (value / max) * 100)) : null;
  const auto = pct === null ? "accent" : pct >= 90 ? "danger" : pct >= 70 ? "warn" : "accent";
  return (
    <div
      className={`meter meter-${tone ?? auto}${pct === null ? " meter-unknown" : ""}`}
      role="meter"
      aria-label={label}
      aria-valuenow={pct ?? undefined}
      aria-valuemin={0}
      aria-valuemax={100}
    >
      <span style={{ width: pct === null ? "100%" : `${pct}%` }} />
    </div>
  );
}
