/** Status banner for scheduling halted, verification failures, stale agents, etc. */

interface StatusBannerProps {
  variant?: "error" | "warn" | "info" | "ok";
  children: React.ReactNode;
}

export function StatusBanner({ variant = "error", children }: StatusBannerProps) {
  const className = variant === "error"
    ? "banner"
    : variant === "warn"
      ? "banner warn-banner"
      : variant === "ok"
        ? "banner ok-banner"
        : "banner info-banner";

  return <div className={className}>{children}</div>;
}
