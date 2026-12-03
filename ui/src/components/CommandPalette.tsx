/**
 * The command palette: everything the shell can do, from the keyboard.
 *
 * It began as a conversation search. What it is for is one keystroke away from
 * anywhere - so it now carries the three kinds of thing somebody actually wants
 * at that moment: an action to take, a surface to go to, and a conversation to
 * reopen. Each entry calls the same handler the visible control does; the
 * palette owns no behaviour of its own, because a second route to an action is
 * a second place for it to drift.
 *
 * One section per kind, filtered together. Sections survive filtering so the
 * result list never becomes an undifferentiated column where a destination and
 * a conversation look alike.
 */

import { useState, useEffect, useRef, useMemo } from "react";
import type { ThreadRow } from "../api";
import { Icon, type IconName } from "./Icon";

interface Entry {
  id: string;
  label: string;
  hint?: string;
  icon: IconName;
  section: string;
  run: () => void;
}

interface CommandPaletteProps {
  isOpen: boolean;
  onClose: () => void;
  threads: ThreadRow[];
  onSelectThread: (ref: string) => void;
  onNewConversation: () => void;
  /** Where the surfaces live. Supplied by the shell so the palette does not
   *  carry its own copy of the route table. */
  onNavigate?: (path: string) => void;
  onRegisterProject?: () => void;
}

const SURFACES: { path: string; label: string; icon: IconName }[] = [
  { path: "/chat", label: "Chat", icon: "message" },
  { path: "/tasks", label: "Tasks", icon: "list-check" },
  { path: "/activity", label: "Activity", icon: "activity" },
  { path: "/graph", label: "Graph", icon: "graph" },
  { path: "/memory", label: "Memory", icon: "database" },
  { path: "/attention", label: "Needs approval", icon: "alert-triangle" },
  { path: "/blocked", label: "Blocked", icon: "shield-off" },
  { path: "/agents", label: "Agents & providers", icon: "plug" },
  { path: "/logs", label: "Logs", icon: "file-text" },
  { path: "/settings", label: "Settings", icon: "settings" },
];

export function CommandPalette({
  isOpen,
  onClose,
  threads,
  onSelectThread,
  onNewConversation,
  onNavigate,
  onRegisterProject,
}: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [selectedIndex, setSelectedIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);

  useEffect(() => {
    if (isOpen) {
      setQuery("");
      setSelectedIndex(0);
      setTimeout(() => inputRef.current?.focus(), 50);
    }
  }, [isOpen]);

  useEffect(() => {
    if (!isOpen) return;
    const selectedEl = listRef.current?.querySelector(".cmd-item.is-selected");
    selectedEl?.scrollIntoView({ block: "nearest" });
  }, [selectedIndex, isOpen]);

  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      if (!isOpen) return;
      if (e.key === "Escape") {
        onClose();
        e.preventDefault();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [isOpen, onClose]);

  const entries = useMemo<Entry[]>(() => {
    const rows: Entry[] = [
      {
        id: "action:new",
        label: "New conversation",
        hint: "⌘N",
        icon: "sparkle",
        section: "Actions",
        run: onNewConversation,
      },
      {
        id: "action:task",
        label: "New task",
        hint: "delegate",
        icon: "layers",
        section: "Actions",
        run: () => onNavigate?.("/tasks/new"),
      },
    ];
    if (onRegisterProject) {
      rows.push({
        id: "action:project",
        label: "Register repository…",
        icon: "folder-plus",
        section: "Actions",
        run: onRegisterProject,
      });
    }
    if (onNavigate) {
      for (const surface of SURFACES) {
        rows.push({
          id: `go:${surface.path}`,
          label: surface.label,
          icon: surface.icon,
          section: "Go to",
          run: () => onNavigate(surface.path),
        });
      }
    }
    for (const thread of threads) {
      rows.push({
        id: `thread:${thread.ref}`,
        label: thread.title || thread.ref,
        hint: thread.ref,
        icon: "message",
        section: "Conversations",
        run: () => onSelectThread(thread.ref),
      });
    }
    return rows;
  }, [threads, onNewConversation, onNavigate, onRegisterProject, onSelectThread]);

  const matches = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return entries;
    return entries.filter(
      (entry) =>
        entry.label.toLowerCase().includes(needle) ||
        entry.hint?.toLowerCase().includes(needle) ||
        entry.section.toLowerCase().includes(needle),
    );
  }, [entries, query]);

  if (!isOpen) return null;

  const choose = (entry: Entry | undefined) => {
    if (!entry) return;
    entry.run();
    onClose();
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowDown") {
      setSelectedIndex((prev) => (matches.length ? (prev + 1) % matches.length : 0));
      e.preventDefault();
    } else if (e.key === "ArrowUp") {
      setSelectedIndex((prev) =>
        matches.length ? (prev - 1 + matches.length) % matches.length : 0,
      );
      e.preventDefault();
    } else if (e.key === "Enter") {
      choose(matches[selectedIndex]);
      e.preventDefault();
    }
  };

  // Section headings are emitted as the list is walked, so filtering can never
  // leave a heading standing over nothing.
  let lastSection: string | null = null;

  return (
    <div className="cmd-palette-overlay" onClick={onClose}>
      <div
        className="cmd-palette"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-label="Command palette"
      >
        <div className="cmd-input-wrap">
          <span className="cmd-icon"><Icon name="search" size="md" /></span>
          <input
            ref={inputRef}
            className="cmd-input"
            placeholder="Search conversations, actions and screens…"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setSelectedIndex(0);
            }}
            onKeyDown={handleKeyDown}
          />
          <kbd className="cmd-esc">esc</kbd>
        </div>
        <ul className="cmd-list" ref={listRef}>
          {matches.length === 0 ? (
            <div className="cmd-empty">Nothing matches “{query}”.</div>
          ) : (
            matches.map((entry, idx) => {
              const heading = entry.section !== lastSection ? entry.section : null;
              lastSection = entry.section;
              return (
                <li key={entry.id} className="cmd-row">
                  {heading && <span className="cmd-section">{heading}</span>}
                  <button
                    type="button"
                    className={`cmd-item ${idx === selectedIndex ? "is-selected" : ""}`}
                    onClick={() => choose(entry)}
                    onMouseEnter={() => setSelectedIndex(idx)}
                  >
                    <span className="cmd-item-icon"><Icon name={entry.icon} size="md" /></span>
                    <span className="cmd-item-label">{entry.label}</span>
                    {entry.hint && <span className="cmd-item-shortcut">{entry.hint}</span>}
                  </button>
                </li>
              );
            })
          )}
        </ul>
      </div>
    </div>
  );
}
