/**
 * The per-row action menu on Agents.
 *
 * Four actions do not fit a table row. Edit stays inline because it is the one
 * that gets used; re-probing, disabling and deleting move here, which also
 * stops a destructive action sitting in a line of identical neutral buttons
 * where the wrong one is one pixel away from the right one.
 *
 * **It is `position: fixed`, and that is not a style choice.** The table lives
 * inside `.panel.is-clipped` (`overflow: hidden`, for the panel's own rounded
 * corners), which clips an absolutely-positioned child: the menu would be cut
 * off at the panel edge for the first and last rows. A fixed element is
 * positioned against the viewport instead, so no ancestor can clip it - and
 * the viewport is the right frame of reference for "does this fit below?"
 * anyway. The cost is that it does not follow the page, so scrolling closes it
 * rather than leaving it somewhere stale.
 */

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Icon, type IconName } from "./Icon";

export interface RowMenuItem {
  label: string;
  icon?: IconName;
  onSelect: () => void;
  danger?: boolean;
  disabled?: boolean;
  /** Why it is disabled. Shown in the menu, not as a title: a tooltip is
   *  unreachable on a touch screen, and this is the reason somebody needs. */
  hint?: string;
  /** Draw a divider above this item. */
  separated?: boolean;
}

/** Enough room for the menu, or it opens upward instead. */
const ESTIMATED_HEIGHT = 150;
const WIDTH = 220;
const GAP = 6;

export function AgentRowMenu({
  label,
  items,
  disabled = false,
}: {
  label: string;
  items: RowMenuItem[];
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);

  const place = useCallback(() => {
    const node = trigger.current;
    if (!node) return;
    const rect = node.getBoundingClientRect();
    const below = window.innerHeight - rect.bottom;
    const top =
      below < ESTIMATED_HEIGHT && rect.top > below
        ? Math.max(GAP, rect.top - ESTIMATED_HEIGHT - GAP)
        : rect.bottom + GAP;
    // Right-aligned to the trigger, then pulled back inside the viewport - the
    // actions column is the last one, so a left-aligned menu runs off the edge.
    const left = Math.max(GAP, Math.min(rect.right - WIDTH, window.innerWidth - WIDTH - GAP));
    setPos({ top, left });
  }, []);

  useLayoutEffect(() => {
    if (open) place();
  }, [open, place]);

  useEffect(() => {
    if (!open) return;
    const away = (event: MouseEvent) => {
      const target = event.target as Node;
      if (trigger.current?.contains(target)) return;
      if (!panel.current?.contains(target)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        trigger.current?.focus();
      }
    };
    // Capture: a scroll inside the table body does not bubble to the document.
    const dismiss = () => setOpen(false);
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    window.addEventListener("scroll", dismiss, true);
    window.addEventListener("resize", dismiss);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", escape);
      window.removeEventListener("scroll", dismiss, true);
      window.removeEventListener("resize", dismiss);
    };
  }, [open]);

  return (
    <>
      <button
        type="button"
        ref={trigger}
        className="agent-row-menu-trigger"
        onClick={() => setOpen((v) => !v)}
        disabled={disabled}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`More actions for ${label}`}
      >
        <Icon name="more" size="sm" />
      </button>

      {open && pos && (
        <div
          className="agent-row-menu-panel"
          ref={panel}
          role="menu"
          aria-label={`Actions for ${label}`}
          style={{ top: pos.top, left: pos.left, width: WIDTH }}
        >
          {items.map((item) => (
            <div key={item.label} className={item.separated ? "agent-row-menu-group" : undefined}>
              <button
                type="button"
                role="menuitem"
                className={`agent-row-menu-item ${item.danger ? "is-danger" : ""}`}
                disabled={item.disabled}
                onClick={() => {
                  setOpen(false);
                  item.onSelect();
                }}
              >
                {item.icon && <Icon name={item.icon} size="sm" />}
                <span>{item.label}</span>
              </button>
              {item.disabled && item.hint && (
                <p className="agent-row-menu-hint">{item.hint}</p>
              )}
            </div>
          ))}
        </div>
      )}
    </>
  );
}
