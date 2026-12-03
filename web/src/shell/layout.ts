import { useCallback, useEffect, useState } from "react";
import { syncTitleBar } from "../lib/desktop";

/*
 * The sidebar has three presentations and the window width picks which are
 * possible:
 *   >= 1024px  docked, either expanded (labels) or rail (icons + tooltips)
 *   <  1024px  a drawer over the content, opened from the top-bar toggle
 * The expanded/rail preference is remembered; below 1280px the default is rail.
 */

export type SidebarMode = "expanded" | "rail" | "drawer";

function read(key: string): string | null {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}
function write(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* storage unavailable: the preference just won't persist */
  }
}

export function useMedia(query: string): boolean {
  const [match, setMatch] = useState(() => window.matchMedia(query).matches);
  useEffect(() => {
    const mq = window.matchMedia(query);
    const on = () => setMatch(mq.matches);
    mq.addEventListener("change", on);
    on();
    return () => mq.removeEventListener("change", on);
  }, [query]);
  return match;
}

export function useSidebar() {
  const docked = useMedia("(min-width: 1024px)");
  const wide = useMedia("(min-width: 1280px)");
  const [pref, setPref] = useState<"expanded" | "rail" | null>(() => {
    const v = read("pegasus.sidebar");
    return v === "expanded" || v === "rail" ? v : null;
  });
  const [drawerOpen, setDrawerOpen] = useState(false);

  useEffect(() => {
    if (docked) setDrawerOpen(false);
  }, [docked]);

  const mode: SidebarMode = !docked ? "drawer" : (pref ?? (wide ? "expanded" : "rail"));

  const toggle = useCallback(() => {
    if (!docked) {
      setDrawerOpen((o) => !o);
      return;
    }
    const next = mode === "expanded" ? "rail" : "expanded";
    setPref(next);
    write("pegasus.sidebar", next);
  }, [docked, mode]);

  return { mode, drawerOpen, setDrawerOpen, toggle };
}

export function usePersistentState<T extends string>(key: string, initial: T): [T, (v: T) => void] {
  const [value, setValue] = useState<T>(() => (read(key) as T | null) ?? initial);
  const set = useCallback(
    (v: T) => {
      setValue(v);
      write(key, v);
    },
    [key],
  );
  return [value, set];
}

/*
 * Whether the frozen orchestration screens (tasks, review queue, schedule,
 * graph, activity, agents, logs) appear in the navigation. Off by default:
 * the product is chat-first (docs/PLAN-CHAT-FIRST.md). The routes keep working
 * either way; this only decides what is offered. One shared value so the
 * Settings switch updates the sidebar, top bar and palette at once.
 */
const ORCH_KEY = "pegasus.orchestration";
let orchestration = read(ORCH_KEY) === "on";
const orchListeners = new Set<(v: boolean) => void>();

export function setShowOrchestration(on: boolean) {
  orchestration = on;
  write(ORCH_KEY, on ? "on" : "off");
  orchListeners.forEach((l) => l(on));
}

export function useShowOrchestration(): boolean {
  const [value, setValue] = useState(orchestration);
  useEffect(() => {
    orchListeners.add(setValue);
    setValue(orchestration);
    return () => {
      orchListeners.delete(setValue);
    };
  }, []);
  return value;
}

export type Theme = "light" | "dark";

export function useTheme(): [Theme, () => void] {
  const [theme, setTheme] = useState<Theme>(() => (document.documentElement.dataset.theme as Theme) || "light");
  const toggle = useCallback(() => {
    setTheme((t) => {
      const next = t === "dark" ? "light" : "dark";
      document.documentElement.dataset.theme = next;
      write("pegasus.theme", next);
      return next;
    });
  }, []);
  // In the desktop app the window buttons are native and must follow the theme.
  // After paint, so the computed tokens are the new theme's.
  useEffect(() => {
    const frame = requestAnimationFrame(syncTitleBar);
    return () => cancelAnimationFrame(frame);
  }, [theme]);
  return [theme, toggle];
}
