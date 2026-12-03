import { forwardRef, type ButtonHTMLAttributes, type ReactNode } from "react";
import type { LucideIcon } from "lucide-react";
import { Spinner } from "./Feedback";

type Variant = "primary" | "secondary" | "ghost" | "danger" | "soft";
type Size = "sm" | "md";

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  size?: Size;
  icon?: LucideIcon;
  iconRight?: LucideIcon;
  loading?: boolean;
  children?: ReactNode;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = "secondary", size = "md", icon: Icon, iconRight: IconRight, loading, children, className, disabled, ...rest },
  ref,
) {
  return (
    <button
      ref={ref}
      type="button"
      className={`btn btn-${variant} btn-${size}${className ? ` ${className}` : ""}`}
      disabled={disabled || loading}
      aria-busy={loading || undefined}
      {...rest}
    >
      {loading ? <Spinner size={14} /> : Icon ? <Icon size={size === "sm" ? 15 : 16} strokeWidth={1.75} aria-hidden /> : null}
      {children !== undefined && <span className="btn-label">{children}</span>}
      {IconRight && !loading ? <IconRight size={15} strokeWidth={1.75} aria-hidden /> : null}
    </button>
  );
});

export interface IconButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  icon: LucideIcon;
  label: string;
  size?: "sm" | "md" | "lg";
  active?: boolean;
  tipSide?: "top" | "bottom" | "left" | "right";
  badge?: number | null;
}

/** An icon-only button. `label` is mandatory: it becomes the aria-label and tooltip. */
export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { icon: Icon, label, size = "md", active, tipSide = "bottom", badge, className, ...rest },
  ref,
) {
  const px = size === "sm" ? 15 : size === "lg" ? 20 : 18;
  return (
    <button
      ref={ref}
      type="button"
      aria-label={label}
      data-tip={label}
      data-tip-side={tipSide}
      className={`icon-btn icon-btn-${size}${active ? " is-active" : ""}${className ? ` ${className}` : ""}`}
      {...rest}
    >
      <Icon size={px} strokeWidth={1.6} aria-hidden />
      {badge ? <span className="icon-btn-badge">{badge > 99 ? "99+" : badge}</span> : null}
    </button>
  );
});
