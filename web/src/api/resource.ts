import { useCallback, useEffect, useRef, useSyncExternalStore } from "react";

/*
 * A small stale-while-revalidate cache.
 *
 * Every read goes through here so a screen that is revisited paints its last
 * known data at once and refreshes underneath, instead of flashing a skeleton.
 * `invalidate(prefix)` is how a mutation or a live event says "what you are
 * showing may be stale" - the UI never patches data locally, it re-reads.
 */

interface Entry {
  data?: unknown;
  error?: unknown;
  loading: boolean;
  fetchedAt: number;
  promise?: Promise<void>;
  fetcher?: () => Promise<unknown>;
  version: number;
}

const entries = new Map<string, Entry>();
const listeners = new Map<string, Set<() => void>>();

function entry(key: string): Entry {
  let e = entries.get(key);
  if (!e) {
    e = { loading: false, fetchedAt: 0, version: 0 };
    entries.set(key, e);
  }
  return e;
}

function emit(key: string) {
  const e = entry(key);
  e.version++;
  listeners.get(key)?.forEach((fn) => fn());
}

function load(key: string, fetcher: () => Promise<unknown>): Promise<void> {
  const e = entry(key);
  e.fetcher = fetcher;
  if (e.promise) return e.promise;
  e.loading = true;
  emit(key);
  e.promise = fetcher()
    .then((data) => {
      e.data = data;
      e.error = undefined;
    })
    .catch((error) => {
      e.error = error;
    })
    .finally(() => {
      e.loading = false;
      e.fetchedAt = Date.now();
      e.promise = undefined;
      emit(key);
    });
  return e.promise;
}

/** Re-fetch every mounted resource whose key starts with `prefix`. */
export function invalidate(prefix: string) {
  for (const [key, e] of entries) {
    if (!key.startsWith(prefix)) continue;
    if (listeners.get(key)?.size && e.fetcher) void load(key, e.fetcher);
    else e.fetchedAt = 0; // stale; refetched when next mounted
  }
}

/**
 * Drop everything cached and re-read what is on screen. For a switch between
 * Personal and Work: stale-while-revalidate would otherwise paint the other
 * tier's projects and chats for a moment - and act on them (the root redirect
 * would open the other tier's project).
 */
export function forgetAll() {
  for (const [key, e] of entries) {
    e.data = undefined;
    e.error = undefined;
    e.fetchedAt = 0;
    if (listeners.get(key)?.size && e.fetcher) void load(key, e.fetcher);
    else emit(key);
  }
}

export interface Resource<T> {
  data: T | undefined;
  error: unknown;
  /** True only when there is nothing to show yet. */
  loading: boolean;
  /** True while a background refresh runs over data already on screen. */
  refreshing: boolean;
  reload: () => Promise<void>;
}

export function useResource<T>(
  key: string | null,
  fetcher: () => Promise<T>,
  options: { interval?: number; staleMs?: number } = {},
): Resource<T> {
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  const stable = useCallback(() => fetcherRef.current(), []);

  const subscribe = useCallback(
    (fn: () => void) => {
      if (!key) return () => {};
      let set = listeners.get(key);
      if (!set) listeners.set(key, (set = new Set()));
      set.add(fn);
      return () => set!.delete(fn);
    },
    [key],
  );
  const version = useSyncExternalStore(subscribe, () => (key ? entry(key).version : -1));
  void version;

  useEffect(() => {
    if (!key) return;
    const e = entry(key);
    const staleMs = options.staleMs ?? 2000;
    if (!e.fetchedAt || Date.now() - e.fetchedAt > staleMs || e.error) void load(key, stable);
    else e.fetcher = stable;
    if (!options.interval) return;
    const id = window.setInterval(() => {
      if (document.visibilityState === "visible") void load(key, stable);
    }, options.interval);
    return () => window.clearInterval(id);
  }, [key, stable, options.interval, options.staleMs]);

  const e = key ? entry(key) : undefined;
  return {
    data: e?.data as T | undefined,
    error: e?.error,
    loading: !!key && e?.data === undefined && (e?.loading || !e?.fetchedAt) && !e?.error,
    refreshing: !!e?.loading && e.data !== undefined,
    reload: () => (key ? load(key, stable) : Promise.resolve()),
  };
}

/** Is any resource currently fetching? Drives the thin top progress bar. */
export function useAnyLoading(): boolean {
  const subscribe = useCallback((fn: () => void) => {
    const id = window.setInterval(fn, 150);
    return () => window.clearInterval(id);
  }, []);
  return useSyncExternalStore(subscribe, () => {
    for (const e of entries.values()) if (e.loading) return true;
    return false;
  });
}
