import { useSyncExternalStore } from "react";

/**
 * Personal or Work: which half of Pegasus the window is showing
 * (docs/PLAN-ACCOUNTS-AND-TIERS.md). The backend keeps the two in separate
 * databases and decides a project's tier itself; this only says which one the
 * screens that name no project (the project list, models, accounts, usage,
 * settings) are about, and colours the shell so Work is never mistaken for
 * Personal.
 */
export type Tier = "personal" | "work";

export const TIER_LABEL: Record<Tier, string> = { personal: "Personal", work: "Work" };

const KEY = "pegasus.tier";
const listeners = new Set<() => void>();

function read(): Tier {
  try {
    return localStorage.getItem(KEY) === "work" ? "work" : "personal";
  } catch {
    return "personal";
  }
}

let active: Tier = read();
apply(active);

function apply(tier: Tier) {
  if (typeof document !== "undefined") document.documentElement.dataset.tier = tier;
}

export function activeTier(): Tier {
  return active;
}

/** Switch the window to `tier`. Callers re-read their data afterwards. */
export function setActiveTier(tier: Tier) {
  if (tier === active) return;
  active = tier;
  try {
    localStorage.setItem(KEY, tier);
  } catch {
    /* a private window still switches, it just won't remember */
  }
  apply(tier);
  listeners.forEach((l) => l());
}

export function useActiveTier(): Tier {
  return useSyncExternalStore(
    (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
    () => active,
    () => active,
  );
}
