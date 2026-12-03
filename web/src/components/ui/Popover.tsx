import {
  cloneElement, createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState,
  type ReactElement, type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import type { LucideIcon } from "lucide-react";
import { Check } from "lucide-react";

type Align = "start" | "end";

const CloseCtx = createContext<() => void>(() => {});

/**
 * A floating panel anchored to its trigger. Closes on outside click, Escape and
 * item selection, flips upward when there is no room below, and returns focus to
 * the trigger.
 */
export function Popover({
  trigger,
  children,
  align = "start",
  width,
  className,
}: {
  trigger: ReactElement;
  children: ReactNode;
  align?: Align;
  width?: number;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const anchor = useRef<HTMLElement | null>(null);
  const panel = useRef<HTMLDivElement | null>(null);
  const [pos, setPos] = useState<{ top: number; left: number; maxH: number } | null>(null);

  const close = useCallback(() => {
    setOpen(false);
    anchor.current?.focus();
  }, []);

  useLayoutEffect(() => {
    if (!open || !anchor.current) return;
    const place = () => {
      const r = anchor.current!.getBoundingClientRect();
      const pw = panel.current?.offsetWidth ?? width ?? 240;
      const ph = panel.current?.offsetHeight ?? 200;
      const below = window.innerHeight - r.bottom - 12;
      const above = r.top - 12;
      const flip = ph > below && above > below;
      let left = align === "end" ? r.right - pw : r.left;
      left = Math.max(8, Math.min(left, window.innerWidth - pw - 8));
      const top = flip ? Math.max(8, r.top - 6 - Math.min(ph, above)) : r.bottom + 6;
      setPos({ top, left, maxH: Math.max(160, flip ? above : below) });
    };
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    // Content that grows while open (a section expanding) must re-place, or a
    // panel that opened upward extends past the bottom of the screen.
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(place) : null;
    if (panel.current) observer?.observe(panel.current);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
      observer?.disconnect();
    };
  }, [open, align, width]);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      const t = e.target as Node;
      if (panel.current?.contains(t) || anchor.current?.contains(t)) return;
      setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        close();
      }
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        const items = Array.from(panel.current?.querySelectorAll<HTMLElement>("[data-menu-item]:not([disabled])") ?? []);
        if (!items.length) return;
        e.preventDefault();
        const i = items.indexOf(document.activeElement as HTMLElement);
        const next = e.key === "ArrowDown" ? (i + 1) % items.length : (i - 1 + items.length) % items.length;
        items[next].focus();
      }
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey, true);
    };
  }, [open, close]);

  const triggerEl = cloneElement(trigger, {
    ref: (node: HTMLElement | null) => {
      anchor.current = node;
    },
    onClick: (e: React.MouseEvent) => {
      trigger.props.onClick?.(e);
      setOpen((o) => !o);
    },
    "aria-haspopup": "menu",
    "aria-expanded": open,
  } as Record<string, unknown>);

  return (
    <>
      {triggerEl}
      {open &&
        createPortal(
          <div
            ref={panel}
            className={`popover${className ? ` ${className}` : ""}`}
            style={{
              top: pos?.top ?? -9999,
              left: pos?.left ?? -9999,
              width,
              maxHeight: pos?.maxH,
              visibility: pos ? "visible" : "hidden",
            }}
            role="menu"
          >
            <CloseCtx.Provider value={() => setOpen(false)}>{children}</CloseCtx.Provider>
          </div>,
          document.body,
        )}
    </>
  );
}

export function MenuItem({
  icon: Icon,
  children,
  hint,
  onSelect,
  danger,
  checked,
  disabled,
  keepOpen,
  bare,
  className,
}: {
  icon?: LucideIcon;
  children: ReactNode;
  hint?: ReactNode;
  onSelect?: () => void;
  danger?: boolean;
  checked?: boolean;
  disabled?: boolean;
  keepOpen?: boolean;
  /** Custom content: no icon gap, no check mark. */
  bare?: boolean;
  className?: string;
}) {
  const close = useContext(CloseCtx);
  return (
    <button
      type="button"
      role="menuitem"
      data-menu-item
      disabled={disabled}
      className={`menu-item${danger ? " is-danger" : ""}${checked ? " is-checked" : ""}${className ? ` ${className}` : ""}`}
      onClick={() => {
        if (!keepOpen) close();
        onSelect?.();
      }}
    >
      {bare ? null : Icon ? <Icon size={16} strokeWidth={1.6} aria-hidden /> : <span className="menu-item-gap" />}
      <span className="menu-item-label">{children}</span>
      {hint && <span className="menu-item-hint">{hint}</span>}
      {checked && <Check size={15} strokeWidth={2} className="menu-item-check" aria-hidden />}
    </button>
  );
}

export function MenuLabel({ children }: { children: ReactNode }) {
  return <div className="menu-label">{children}</div>;
}

export function MenuDivider() {
  return <div className="menu-divider" role="separator" />;
}
