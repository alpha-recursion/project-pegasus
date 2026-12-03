import { useRef } from "react";

/**
 * Up/Down in the composer recalls earlier prompts for this project, like a
 * shell (and Claude Code). Kept in this browser's storage: a per-viewer
 * convenience, not a record - the messages themselves are the record. Project
 * names are unique across tiers, so a Work prompt never shows in Personal.
 */
const MAX = 100;

function key(project: string) {
  return `pegasus.history.${project}`;
}

function read(project: string): string[] {
  try {
    const raw = JSON.parse(localStorage.getItem(key(project)) ?? "[]");
    return Array.isArray(raw) ? raw.filter((x): x is string => typeof x === "string") : [];
  } catch {
    return [];
  }
}

export function rememberPrompt(project: string, text: string) {
  const t = text.trim();
  if (!t) return;
  const next = [...read(project).filter((x) => x !== t), t].slice(-MAX);
  try {
    localStorage.setItem(key(project), JSON.stringify(next));
  } catch {
    /* storage can be full or blocked; history is a convenience */
  }
}

/**
 * `recall(-1)` steps back, `recall(1)` forward; returns the text to show, or
 * null when there is nothing further. Stepping forward past the newest returns
 * whatever was being typed before browsing started.
 */
export function usePromptHistory(project: string) {
  const index = useRef<number | null>(null);
  const stash = useRef("");
  return {
    recall(direction: -1 | 1, current: string): string | null {
      const items = read(project);
      if (!items.length) return null;
      if (index.current === null) {
        if (direction === 1) return null;
        stash.current = current;
        index.current = items.length;
      }
      const next = index.current + direction;
      if (next < 0) return null;
      if (next >= items.length) {
        index.current = null;
        return stash.current;
      }
      index.current = next;
      return items[next];
    },
    reset() {
      index.current = null;
    },
  };
}
