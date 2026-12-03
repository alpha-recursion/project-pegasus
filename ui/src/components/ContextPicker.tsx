/**
 * Choosing what the agent gets to look at.
 *
 * The design constraint is a usability one: nobody should have to type a path
 * from memory and find out it was wrong when the run produces nothing. So the
 * primary way to add context is to browse the actual repository, one directory
 * at a time, and click.
 *
 * Two rules keep this honest.
 *
 * **Validity is the server's answer, never this component's.** Whether a path
 * exists, whether it is a directory, whether it counts as a document and whether
 * it lies inside the repository are all decided by `pegasus/context.py` and read
 * back. A browser that guessed from the file extension would eventually disagree
 * with what the run actually gets.
 *
 * **Selection here is a list of paths and nothing else.** What an attachment
 * *implies* - the read-scope row, the prompt section - is the backend's business.
 * This component collects intent; it does not model the consequence.
 */

import { useCallback, useEffect, useState } from "react";
import { api, type BrowseEntry, type BrowseView, type ContextItem,
  errorText,
} from "../api";
import { Icon, type IconName } from "./Icon";

const ICON: Record<string, IconName> = {
  DIRECTORY: "folder",
  FILE: "file",
  DOCUMENT: "file-text",
};

const KIND_WORD: Record<string, string> = {
  DIRECTORY: "directory",
  FILE: "file",
  DOCUMENT: "document",
};

export function contextIcon(kind: string): IconName {
  return ICON[kind] ?? "file";
}

export function contextWord(kind: string): string {
  return KIND_WORD[kind] ?? "file";
}

function size(bytes: number | null): string {
  if (bytes === null || bytes === undefined) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/**
 * The chips. Used by the composer and by Task Detail, so "what is attached"
 * looks the same before and after the work exists.
 */
export function ContextChips({
  items,
  onRemove,
  emptyNote,
}: {
  items: ContextItem[];
  onRemove?: (path: string) => void;
  emptyNote?: string;
}) {
  if (items.length === 0) {
    return (
      <p className="small muted note-flush">
        {emptyNote ?? "Nothing attached. The agent still sees the whole repository it is working in — attaching something says where to start."}
      </p>
    );
  }
  // "3 files · 1 folder" — counted from what is actually attached. There is no
  // page count here because the backend has no notion of page ranges; adding
  // "pages 1-4" would be a label for a selection nobody can make.
  const counts = items.reduce<Record<string, number>>((acc, i) => {
    const word = contextWord(i.kind);
    acc[word] = (acc[word] ?? 0) + 1;
    return acc;
  }, {});
  const summary = Object.entries(counts)
    .map(([word, n]) => `${n} ${word}${n === 1 ? "" : "s"}`)
    .join(" · ");
  const invalid = items.filter((i) => !i.valid).length;

  return (
    <div className="context-selected">
      <p className="context-summary small">
        <span className="muted">Selected context</span> {summary}
        {invalid > 0 && <span className="bad"> · {invalid} missing</span>}
      </p>
    <div className="context-chips">
      {items.map((item) => (
        <span
          key={item.path}
          className={`context-chip${item.valid ? "" : " invalid"}`}
          title={item.valid ? `${contextWord(item.kind)} · ${item.path}` : item.reason}
        >
          <Icon name={contextIcon(item.kind)} />
          <span className="context-chip-path">{item.display || item.path}</span>
          <span className="context-chip-kind">{contextWord(item.kind)}</span>
          {item.size_bytes ? (
            <span className="context-chip-kind">{size(item.size_bytes)}</span>
          ) : null}
          {!item.valid && <span className="context-chip-bad">missing</span>}
          {onRemove && (
            <button
              type="button"
              className="context-chip-x"
              aria-label={`Remove ${item.display || item.path}`}
              onClick={() => onRemove(item.path)}
            >
              ×
            </button>
          )}
        </span>
      ))}
    </div>
    </div>
  );
}

interface ContextPickerProps {
  project: string | null;
  /** Paths already chosen. Kept by the parent so this stays a picker, not a store. */
  selected: ContextItem[];
  onAdd: (paths: string[]) => void | Promise<void>;
  onRemove: (path: string) => void | Promise<void>;
  /** Developer mode reveals the free-text field for a path outside the repo. */
  developerMode?: boolean;
}

export function ContextPicker({
  project,
  selected,
  onAdd,
  onRemove,
  developerMode = false,
}: ContextPickerProps) {
  const [open, setOpen] = useState(false);
  const [view, setView] = useState<BrowseView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [manual, setManual] = useState("");
  const [manualError, setManualError] = useState<string | null>(null);

  const chosen = new Set(selected.map((s) => s.path));

  const load = useCallback(
    async (path: string) => {
      if (!project) return;
      setBusy(true);
      try {
        setView(await api.browse(project, path));
        setError(null);
      } catch (exc) {
        setError(errorText(exc));
      } finally {
        setBusy(false);
      }
    },
    [project],
  );

  useEffect(() => {
    setView(null);
  }, [project]);

  useEffect(() => {
    if (open && view === null) void load("");
  }, [open, view, load]);

  const pick = async (entry: BrowseEntry) => {
    if (chosen.has(entry.path)) {
      await onRemove(entry.path);
      return;
    }
    await onAdd([entry.path]);
  };

  const addManual = async () => {
    const text = manual.trim();
    if (!text || !project) return;
    setManualError(null);
    try {
      // Asked before it is attached, so an unusable path is refused with the
      // server's own words rather than accepted and quietly ignored later.
      const resolved = await api.resolveContext(project, [text]);
      const item = resolved.items[0];
      if (!item?.valid) {
        setManualError(item?.reason || "that path could not be resolved");
        return;
      }
      await onAdd([text]);
      setManual("");
    } catch (exc) {
      setManualError(errorText(exc));
    }
  };

  return (
    <div className="context-picker">
      <div className="context-head">
        <span className="section-label">Context</span>
        <span className="section-subtitle">
          what the agent should read before it starts
        </span>
        <button
          type="button"
          className="ghost"
          onClick={() => setOpen((o) => !o)}
          disabled={!project}
        >
          {open ? "Done adding" : "+ Add context"}
        </button>
      </div>

      <ContextChips items={selected} onRemove={(p) => void onRemove(p)} />

      {open && (
        <div className="context-browser">
          {error && <p className="small bad">{error}</p>}
          <div className="context-crumbs">
            <button type="button" className="ghost" onClick={() => void load("")}>
              repository root
            </button>
            {view?.path ? <span className="mono small">/{view.path}</span> : null}
            {view?.parent !== null && view?.parent !== undefined && (
              <button
                type="button"
                className="ghost"
                onClick={() => void load(view.parent ?? "")}
              >
                <Icon name="arrow-up" /> up
              </button>
            )}
            {busy && <span className="small muted">loading…</span>}
          </div>

          <ul className="context-list">
            {(view?.entries ?? []).map((entry) => {
              const picked = chosen.has(entry.path);
              return (
                <li key={entry.path} className={picked ? "picked" : ""}>
                  {entry.kind === "DIRECTORY" ? (
                    <button
                      type="button"
                      className="context-open"
                      onClick={() => void load(entry.path)}
                      title="Open this directory"
                    >
                      <Icon name={contextIcon(entry.kind)} /> {entry.name}/
                    </button>
                  ) : (
                    <span className="context-open static">
                      <Icon name={contextIcon(entry.kind)} /> {entry.name}
                    </span>
                  )}
                  <span className="context-kind small muted">
                    {contextWord(entry.kind)}
                    {entry.size_bytes ? ` · ${size(entry.size_bytes)}` : ""}
                  </span>
                  <button
                    type="button"
                    className={picked ? "act act-neutral" : "ghost"}
                    onClick={() => void pick(entry)}
                  >
                    {picked ? <><Icon name="check" size="sm" /> Attached</> : "Attach"}
                  </button>
                </li>
              );
            })}
            {view && view.entries.length === 0 && (
              <li className="muted small">This directory is empty.</li>
            )}
          </ul>
          {view?.truncated && (
            <p className="small muted">
              Only the first entries are listed. Open a subdirectory to narrow it.
            </p>
          )}

          {developerMode && (
            <div className="context-manual">
              <label className="section-label is-tight">
                Or paste a path
              </label>
              <p className="small muted note-between">
                A repo-relative path, or an absolute one for a document that lives
                outside the repository. It is checked before it is attached.
              </p>
              <div className="context-manual-row">
                <input
                  type="text"
                  value={manual}
                  onChange={(e) => setManual(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      void addManual();
                    }
                  }}
                  placeholder="docs/API.md  ·  C:\\specs\\requirements.pdf"
                />
                <button type="button" className="ghost" onClick={() => void addManual()}>
                  Attach
                </button>
              </div>
              {manualError && <p className="small bad">{manualError}</p>}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

