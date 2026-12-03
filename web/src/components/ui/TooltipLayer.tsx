import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";

/**
 * One tooltip for the whole app, driven by `data-tip` attributes. A portal at
 * the root is the only placement that scrolling containers (the rail sidebar,
 * tables) cannot clip.
 */
export function TooltipLayer() {
  const [tip, setTip] = useState<{ text: string; x: number; y: number; side: string } | null>(null);
  const timer = useRef<number | null>(null);
  const current = useRef<HTMLElement | null>(null);

  useEffect(() => {
    const show = (el: HTMLElement) => {
      const text = el.dataset.tip;
      if (!text) return;
      const side = el.dataset.tipSide ?? "bottom";
      const r = el.getBoundingClientRect();
      let x = r.left + r.width / 2;
      let y = r.bottom + 8;
      if (side === "top") y = r.top - 8;
      if (side === "right") {
        x = r.right + 10;
        y = r.top + r.height / 2;
      }
      if (side === "left") {
        x = r.left - 10;
        y = r.top + r.height / 2;
      }
      setTip({ text, x, y, side });
    };
    const find = (t: EventTarget | null) => (t instanceof Element ? (t.closest("[data-tip]") as HTMLElement | null) : null);
    const over = (e: Event) => {
      const el = find(e.target);
      if (el === current.current) return;
      current.current = el;
      if (timer.current) window.clearTimeout(timer.current);
      setTip(null);
      if (el) timer.current = window.setTimeout(() => show(el), e.type === "focusin" ? 0 : 350);
    };
    const hide = () => {
      current.current = null;
      if (timer.current) window.clearTimeout(timer.current);
      setTip(null);
    };
    document.addEventListener("mouseover", over);
    document.addEventListener("focusin", (e) => {
      if ((e.target as HTMLElement).matches?.(":focus-visible")) over(e);
    });
    document.addEventListener("focusout", hide);
    document.addEventListener("mousedown", hide);
    window.addEventListener("scroll", hide, true);
    return () => {
      document.removeEventListener("mouseover", over);
      document.removeEventListener("focusout", hide);
      document.removeEventListener("mousedown", hide);
      window.removeEventListener("scroll", hide, true);
    };
  }, []);

  // Keep the tooltip inside the window: measure after paint and shift it.
  const box = useRef<HTMLDivElement>(null);
  const [shift, setShift] = useState(0);
  useLayoutEffect(() => {
    setShift(0);
    if (!tip || !box.current) return;
    const r = box.current.getBoundingClientRect();
    if (r.right > window.innerWidth - 8) setShift(window.innerWidth - 8 - r.right);
    else if (r.left < 8) setShift(8 - r.left);
  }, [tip]);

  if (!tip) return null;
  return createPortal(
    <div ref={box} className={`tooltip tooltip-${tip.side}`} style={{ left: tip.x + shift, top: tip.y }} role="tooltip">
      {tip.text}
    </div>,
    document.body,
  );
}
