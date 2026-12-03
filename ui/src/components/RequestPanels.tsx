/**
 * "What did I ask for?" and "what actually changed?"
 *
 * Three panels that share one property: every word in them came from the server.
 *
 * `PromptPanel` shows the execution instructions rendered by `prompt.py` - the
 * same function the runner calls. There is deliberately no client-side version.
 * The screen distinguishes the objective (the user's words, carried unchanged)
 * from the instructions (what the orchestrator composed around them), because
 * the question people actually have is whether the system quietly rewrote their
 * request.
 *
 * `DiffPanel` shows the change between the task's base commit and its branch,
 * read from the project repository rather than the worktree so it survives the
 * worktree being reclaimed. Out-of-scope files are flagged using the backend's
 * own scope judgement, not a glob match computed here.
 */

import { useCallback, useEffect, useState } from "react";
import { api, type ContextItem, type DiffView, type PromptView,
  errorText,
} from "../api";
import { ContextChips, ContextPicker } from "./ContextPicker";
import { StatusBanner } from "./StatusBanner";

/* -------------------------------------------------------------------------
 * Request
 * ---------------------------------------------------------------------- */

export function RequestPanel({
  objective,
  title,
  agent,
  state,
  developerMode = false,
}: {
  objective: string;
  title: string;
  agent: string | null;
  state: string;
  /** Show the raw backend enum alongside the agent. The task's state is
   *  already rendered once, as the human label in the page header (StateChip)
   *  - repeating it here as bare text reads as a second, competing state. */
  developerMode?: boolean;
}) {
  return (
    <div className="ws-section">
      <div className="ws-section-head">
        <h2 className="ws-section-title">What you asked for</h2>
        <span className="ws-section-note">your words, sent unchanged</span>
      </div>
      <div className="ws-section-body">
        <div className="objective-body">{objective || title}</div>
        {!objective && (
          <p className="small muted note-flush-end">
            No separate objective was written, so the title is what the agent is
            given.
          </p>
        )}
        <div className="request-meta">
          <span>
            agent{" "}
            <span className="mono">
              {agent ?? "not assigned yet"}
            </span>
          </span>
          {developerMode && (
            <span title="Raw lifecycle state. The human-readable state is shown above, in the page header.">
              raw state <span className="mono">{state}</span>
            </span>
          )}
        </div>
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------
 * Context
 * ---------------------------------------------------------------------- */

export function ContextPanel({
  project,
  taskRef,
  items,
  editable,
  developerMode,
  onChanged,
}: {
  project: string | null;
  taskRef: string;
  items: ContextItem[];
  /** False once the work has started: changing the inputs mid-run would mean
   *  the record no longer described the run that is happening. */
  editable: boolean;
  developerMode: boolean;
  onChanged: () => void | Promise<void>;
}) {
  const [error, setError] = useState<string | null>(null);

  const add = async (paths: string[]) => {
    if (!project) return;
    try {
      await api.addContext(project, taskRef, paths);
      setError(null);
      await onChanged();
    } catch (exc) {
      setError(errorText(exc));
    }
  };

  const remove = async (path: string) => {
    if (!project) return;
    try {
      await api.removeContext(project, taskRef, path);
      setError(null);
      await onChanged();
    } catch (exc) {
      setError(errorText(exc));
    }
  };

  const missing = items.filter((i) => !i.valid);

  return (
    <div className="ws-section">
      <div className="ws-section-head">
        <h2 className="ws-section-title">Context you attached</h2>
        <span className="ws-section-note">
          named in the instructions the agent receives
        </span>
      </div>
      <div className="ws-section-body">
        {error && <StatusBanner variant="error">{error}</StatusBanner>}
        {missing.length > 0 && (
          <StatusBanner variant="warn">
            {missing.length} attachment{missing.length === 1 ? " is" : "s are"} no
            longer at the recorded path. It is still named in the instructions, so
            the agent will look for it and not find it.
          </StatusBanner>
        )}
        {editable ? (
          <ContextPicker
            project={project}
            selected={items}
            onAdd={add}
            onRemove={remove}
            developerMode={developerMode}
          />
        ) : (
          <>
            <ContextChips
              items={items}
              emptyNote="Nothing was attached to this task."
            />
            <p className="small muted note-flush-end">
              Locked while the task is in flight — the record has to describe the
              run that is actually happening.
            </p>
          </>
        )}
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------
 * Prompt
 * ---------------------------------------------------------------------- */

export function PromptPanel({
  project,
  taskRef,
  revision,
}: {
  project: string | null;
  taskRef: string;
  revision: number;
}) {
  const [prompt, setPrompt] = useState<PromptView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);

  const load = useCallback(async () => {
    if (!project) return;
    try {
      setPrompt(await api.taskPrompt(project, taskRef));
      setError(null);
    } catch (exc) {
      setError(errorText(exc));
    }
  }, [project, taskRef]);

  useEffect(() => {
    void load();
  }, [load, revision]);

  return (
    <div className="ws-section">
      <div className="ws-section-head">
        <h2 className="ws-section-title">Execution instructions</h2>
        <span className="ws-section-note">
          exactly what is handed to the agent, rendered by the orchestrator
        </span>
        <button className="ghost" onClick={() => setOpen((o) => !o)}>
          {open ? "Hide" : "Show"}
        </button>
      </div>
      <div className="ws-section-body">
        {error && <StatusBanner variant="error">{error}</StatusBanner>}
        {prompt && (
          <>
            {/* Where the instructions come from. The execution prompt is
                generated — from the request, the attached context and the
                declared scope — and that is invisible unless it is drawn. It is
                read-only for the same reason: the objective and the context are
                the editable inputs, and a second editable instruction surface
                would be a second source of truth for what the agent was told. */}
            <ol className="prompt-chain" aria-label="How the instructions are built">
              <li><span className="prompt-chain-step">Your request</span></li>
              <li><span className="prompt-chain-step">Context and file scope</span></li>
              <li><span className="prompt-chain-step is-output">Execution prompt</span></li>
              <li><span className="prompt-chain-step">Agent</span></li>
            </ol>

            <p className="small muted note-flush-start">
              {prompt.note}
            </p>
            <div className="prompt-facts">
              {prompt.resumes_from_checkpoint && (
                <span className="fact">
                  resumes from the saved checkpoint — no earlier conversation is
                  included
                </span>
              )}
              {!prompt.provisioned && (
                <span className="fact">
                  no worktree yet, so the workspace lines are a placeholder
                </span>
              )}
            </div>
            {open && (
              <>
                <div className="prompt-body mono">{prompt.instructions}</div>
                <button
                  className="ghost"
                  onClick={() => {
                    void navigator.clipboard
                      .writeText(prompt.instructions)
                      .then(() => {
                        setCopied(true);
                        window.setTimeout(() => setCopied(false), 2000);
                      })
                      .catch(() => {
                        /* clipboard denied; the text above is selectable */
                      });
                  }}
                >
                  {copied ? "Copied" : "Copy"}
                </button>
              </>
            )}
          </>
        )}
        {!prompt && !error && <div className="muted small">Loading…</div>}
      </div>
    </div>
  );
}

/* -------------------------------------------------------------------------
 * Diff
 * ---------------------------------------------------------------------- */

export function DiffPanel({
  project,
  taskRef,
  revision,
}: {
  project: string | null;
  taskRef: string;
  revision: number;
}) {
  const [diff, setDiff] = useState<DiffView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [file, setFile] = useState<string | null>(null);
  const [open, setOpen] = useState(false);

  const load = useCallback(
    async (path: string | null) => {
      if (!project) return;
      try {
        setDiff(await api.taskDiff(project, taskRef, path ?? undefined));
        setError(null);
      } catch (exc) {
        setError(errorText(exc));
      }
    },
    [project, taskRef],
  );

  useEffect(() => {
    void load(file);
  }, [load, file, revision]);

  const outOfScope = (diff?.files ?? []).filter((f) => !f.in_scope);

  return (
    <div className="ws-section">
      <div className="ws-section-head">
        <h2 className="ws-section-title">What changed</h2>
        <span className="ws-section-note">
          base commit to branch head, read from the repository
        </span>
        {diff?.available && (
          <button className="ghost" onClick={() => setOpen((o) => !o)}>
            {open ? "Hide the patch" : "Show the patch"}
          </button>
        )}
      </div>
      <div className="ws-section-body">
        {error && <StatusBanner variant="error">{error}</StatusBanner>}
        {diff && !diff.available && (
          <p className="small muted note-flush">
            {diff.reason}
          </p>
        )}
        {diff?.available && (
          <>
            {/* The headline in words, the revisions in monospace — a sha is a
                literal machine value, "3 files changed" is not. */}
            <div className="diff-summary">
              <strong className="diff-count">
                {diff.files.length} file{diff.files.length === 1 ? "" : "s"} changed
              </strong>
              <span className="diff-stat ok">+{diff.insertions ?? 0}</span>
              <span className="diff-stat bad">−{diff.deletions ?? 0}</span>
              <span className="faint mono small truncate" title={`${diff.base} → ${diff.head}`}>
                {diff.base?.slice(0, 12)} → {diff.head}
              </span>
            </div>

            {outOfScope.length > 0 && (
              <StatusBanner variant="warn">
                {outOfScope.length} file{outOfScope.length === 1 ? "" : "s"} outside
                what this task was allowed to write. That is the signal the
                decomposition was wrong, not that the change is bad.
              </StatusBanner>
            )}

            <div className="diff-files-scroll">
            <table className="diff-files">
              <thead>
                <tr>
                  <th>file</th>
                  <th>change</th>
                  <th>+</th>
                  <th>−</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {diff.files.map((f) => (
                  <tr key={f.path} className={f.in_scope ? "" : "out-of-scope"}>
                    <td className="mono small">{f.path}</td>
                    <td className="small">{describeChange(f.change)}</td>
                    <td className="mono small ok">{f.insertions}</td>
                    <td className="mono small bad">{f.deletions}</td>
                    <td>
                      <button
                        className="ghost"
                        onClick={() => {
                          setFile(file === f.path ? null : f.path);
                          setOpen(true);
                        }}
                      >
                        {file === f.path ? "all files" : "just this"}
                      </button>
                    </td>
                  </tr>
                ))}
                {diff.files.length === 0 && (
                  <tr>
                    <td colSpan={5} className="muted">
                      The branch exists but has no changes against its base commit.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
            </div>

            {open && (
              diff.text ? (
                <pre className="diff-text">{diff.text}</pre>
              ) : (
                <p className="small muted note-over">
                  No patch text is available for this selection.
                </p>
              )
            )}
          </>
        )}
        {!diff && !error && <div className="muted small">Loading…</div>}
      </div>
    </div>
  );
}

function describeChange(code: string): string {
  switch (code) {
    case "A":
      return "added";
    case "D":
      return "deleted";
    case "R":
      return "renamed";
    case "C":
      return "copied";
    default:
      return "modified";
  }
}
