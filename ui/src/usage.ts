/**
 * Plan consumption: one reader, two presentations.
 *
 * The inspector shows the full block and the side panel shows two compact
 * rows, and both are the *same* numbers - so the fetch, the polling and the
 * wording of a reset live here rather than in either component. A second copy
 * of `resetLabel` is how two panels end up disagreeing about when the week
 * rolls over.
 *
 * Nothing here computes a percentage. `percent_used` is the CLI's own figure or
 * it is `null`, and null renders as "Unavailable" everywhere - see
 * `pegasus/claudeusage.py` for why a token ratio is not an approximation of it.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { api, type PlanUsage,
  errorText,
} from "./api";

interface PlanUsageState {
  usage: PlanUsage | null;
  error: string | null;
  loading: boolean;
  reload: (refresh?: boolean) => Promise<void>;
}

/**
 * One provider's plan consumption.
 *
 * Parametrized rather than copied, so a second CLI provider costs a panel and
 * not a second polling loop. Each call owns its own state: the panels read
 * different subscriptions through different commands, and one failing must
 * leave the other showing its real figures rather than blanking in sympathy.
 */
export function usePlanUsage(provider = "claude_code", enabled = true): PlanUsageState {
  const [usage, setUsage] = useState<PlanUsage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  // Drives the "just now -> 4m ago" label without refetching.
  const [, tick] = useState(0);

  /** A single follow-up read, pending while the server refreshes behind a
   *  stale answer. Held in a ref so it can be cancelled on unmount and never
   *  stacks up into a queue of timers. */
  const followUp = useRef<number | null>(null);

  const reload = useCallback(async (refresh = false) => {
    setLoading(true);
    try {
      const next = await api.planUsage(refresh, provider);
      setUsage(next);
      setError(null);
      // The server served what it had and is reading the CLI behind it. That
      // takes a few seconds, so come back for the result rather than leaving
      // the stale figures up until the next 120s poll.
      if (next.refreshing) {
        if (followUp.current !== null) window.clearTimeout(followUp.current);
        followUp.current = window.setTimeout(() => {
          followUp.current = null;
          void reload();
        }, 10_000);
      }
    } catch (exc) {
      // The message alone; `errorText(err)` prefixes it with "ApiError:", which is
      // this codebase's own class name and means nothing to whoever is reading.
      setError(errorText(exc));
    } finally {
      setLoading(false);
    }
  }, [provider]);

  useEffect(
    () => () => {
      if (followUp.current !== null) window.clearTimeout(followUp.current);
    },
    [],
  );

  useEffect(() => {
    // Nothing is read for a panel nobody has open. Each read spawns the
    // vendor's CLI, so polling a collapsed panel would run two subprocesses
    // every two minutes for figures on nobody's screen. Expanding fetches,
    // because this effect re-runs when `enabled` flips.
    if (!enabled) return;
    void reload();
    // A turn in another terminal spends the same plan, so this re-reads on a
    // slow tick. The backend caches the report, so it is cheap.
    const poll = window.setInterval(() => void reload(), 120_000);
    const clock = window.setInterval(() => tick((n) => n + 1), 30_000);
    return () => {
      window.clearInterval(poll);
      window.clearInterval(clock);
    };
  }, [reload, enabled]);

  return { usage, error, loading, reload };
}

/** Which way a bar reads: fine, getting close, nearly out, or not known. */
export function usageTone(percent: number | null): "ok" | "warn" | "bad" | "unset" {
  if (percent == null) return "unset";
  if (percent > 90) return "bad";
  if (percent > 75) return "warn";
  return "ok";
}

/** "Resets in 3h 31m" from a timestamp; otherwise the CLI's own phrasing. */
export function resetLabel(iso: string | null, text: string | null): string {
  if (!iso) return text ? `Resets ${text}` : "Reset time unknown";
  const at = new Date(iso).getTime();
  if (Number.isNaN(at)) return "Reset time unknown";
  const ms = at - Date.now();
  if (ms <= 0) return `Resets at ${new Date(at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", hour12: true }).replace(/\s+/g, "").toUpperCase()}`;
  const minutes = Math.floor(ms / 60_000);
  if (minutes < 60) return `Resets in ${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `Resets in ${hours}h ${minutes % 60}m`;
  return `Resets ${new Date(at).toLocaleString([], {
    weekday: "short",
    hour: "numeric",
    minute: "2-digit",
  })}`;
}

export function sinceLabel(iso: string): string {
  if (!iso) return "unknown";
  const ms = Date.now() - new Date(iso).getTime();
  if (Number.isNaN(ms)) return "unknown";
  if (ms < 60_000) return "just now";
  const minutes = Math.floor(ms / 60_000);
  if (minutes < 60) return `${minutes}m ago`;
  return `${Math.floor(minutes / 60)}h ago`;
}

/** 1,284 / 12.9K / 1.2M - the stat-tile compaction rule. */
export function compact(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 10_000) return `${Math.round(n / 1000)}K`;
  if (n >= 1_000) return `${(n / 1000).toFixed(1)}K`;
  return n.toLocaleString();
}

