/**
 * The conversation list, hoisted out of the chat screen.
 *
 * It lived inside `ChatScreen` while the thread rail was part of that screen.
 * The rail is now the app's side panel and is mounted beside every route, so
 * two components need the same list and the same selection - and the one thing
 * that must not happen is two fetches disagreeing about which thread is open.
 *
 * This owns the list and nothing else. It does not own a transcript: messages,
 * deltas and the socket stay in `ChatScreen`, because those belong to the
 * conversation being *watched*, not to the list of conversations. That is the
 * same split the rest of this UI makes between what a screen is looking at and
 * what the shell knows about.
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { api, type ThreadRow,
  errorText,
} from "../api";

const PIN_KEY = "pegasus.pinnedThreads";

/** Pins are a per-browser convenience, like `developerMode` and the currency
 *  preference: the backend has no notion of a pinned thread, so inventing a
 *  column for one would be a schema change bought by a bookmark. */
function readPins(): string[] {
  try {
    const raw = window.localStorage.getItem(PIN_KEY);
    return raw ? (JSON.parse(raw) as string[]) : [];
  } catch {
    return [];
  }
}

interface ThreadsValue {
  threads: ThreadRow[];
  active: string | null;
  setActive: (ref: string | null) => void;
  reload: () => Promise<void>;
  startThread: () => Promise<string | null>;
  pinned: string[];
  isPinned: (ref: string) => boolean;
  togglePin: (ref: string) => void;
  renameThread: (ref: string, title: string) => Promise<void>;
  deleteThread: (ref: string) => Promise<void>;
  error: string | null;
}

const ThreadsContext = createContext<ThreadsValue | null>(null);

export function ThreadsProvider({
  project,
  children,
}: {
  project: string | null;
  children: ReactNode;
}) {
  const [threads, setThreads] = useState<ThreadRow[]>([]);
  const [active, setActive] = useState<string | null>(null);
  const [pinned, setPinned] = useState<string[]>(readPins);
  const [error, setError] = useState<string | null>(null);

  const reload = useCallback(async () => {
    if (!project) {
      setThreads([]);
      return;
    }
    try {
      const rows = await api.threads(project);
      setThreads(rows);
      // Only fills an empty selection. Re-selecting on every refresh would
      // yank the open conversation out from under a turn that just ended,
      // which is exactly when this refetches.
      setActive((current) =>
        current && rows.some((row) => row.ref === current)
          ? current
          : rows[0]?.ref ?? null,
      );
      setError(null);
    } catch (exc) {
      setError(errorText(exc));
    }
  }, [project]);

  // Switching projects clears the selection first: a thread ref from the old
  // project would spend one render addressing a conversation that project
  // does not have, and the socket would open on it.
  useEffect(() => {
    setActive(null);
    void reload();
  }, [project, reload]);

  const startThread = useCallback(async () => {
    if (!project) return null;
    try {
      const created = await api.createThread(project);
      await reload();
      setActive(created.ref);
      return created.ref;
    } catch (exc) {
      setError(errorText(exc));
      return null;
    }
  }, [project, reload]);

  const togglePin = useCallback((ref: string) => {
    setPinned((current) => {
      const next = current.includes(ref)
        ? current.filter((row) => row !== ref)
        : [...current, ref];
      try {
        window.localStorage.setItem(PIN_KEY, JSON.stringify(next));
      } catch {
        // Not remembering a pin is survivable; failing to render is not.
      }
      return next;
    });
  }, []);

  const renameThread = useCallback(
    async (ref: string, title: string) => {
      if (!project) return;
      try {
        await api.updateThread(project, ref, { title: title.trim() || ref });
        await reload();
      } catch (exc) {
        setError(errorText(exc));
      }
    },
    [project, reload],
  );

  const deleteThread = useCallback(
    async (ref: string) => {
      if (!project) return;
      try {
        await api.deleteThread(project, ref);
        // If the deleted thread was the active one, let reload pick a new selection.
        setActive((current) => (current === ref ? null : current));
        await reload();
      } catch (exc) {
        setError(errorText(exc));
      }
    },
    [project, reload],
  );

  const value = useMemo<ThreadsValue>(
    () => ({
      threads,
      active,
      setActive,
      reload,
      startThread,
      pinned,
      isPinned: (ref: string) => pinned.includes(ref),
      togglePin,
      renameThread,
      deleteThread,
      error,
    }),
    [threads, active, reload, startThread, pinned, togglePin, renameThread, deleteThread, error],
  );

  return <ThreadsContext.Provider value={value}>{children}</ThreadsContext.Provider>;
}

export function useThreads(): ThreadsValue {
  const value = useContext(ThreadsContext);
  if (!value) throw new Error("useThreads must be used inside a ThreadsProvider");
  return value;
}

