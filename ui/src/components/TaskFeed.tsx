/**
 * The task, as a story in the order it happened.
 *
 * The structured Task Detail view answers "what is the state of this task?" by
 * subject - request here, changes there, verification below. It is the right
 * shape for deciding what to do next, and it stays the default. What it cannot
 * show is *sequence*: which command the agent ran before it made that edit, and
 * what it hit right before it stopped. Those rows existed - `pegasus task events`
 * prints them - but nothing in the browser could reach them.
 *
 * This is that view, and it is additive: a second reading of the same records,
 * no new state, no second control plane.
 *
 * Two honesty rules shape it:
 *
 *   * **Every line is one recorded event.** Nothing here is inferred, summarised
 *     across events, or invented to smooth the narrative. If the log has a gap,
 *     the feed has a gap - a story with invented connective tissue is worse than
 *     a sparse one, because it reads as evidence.
 *   * **The composer is not a chat.** Pegasus has no channel to a running agent
 *     and deliberately so: a run is one attempt, and what crosses to the next
 *     one is a checkpoint, never a conversation. A message box that appeared to
 *     talk to the agent would be the single most misleading control this product
 *     could ship. What sits at the bottom instead is what actually influences
 *     the next attempt - the real actions, and the real context attachments.
 */

import { useCallback, useEffect, useState } from "react";
import { api, type FeedItem, type TaskDetail, type TaskFeed as TaskFeedView,
  errorText,
} from "../api";
import { EXIT_MEANING, presentation } from "../lifecycle";
import { StatusBanner } from "./StatusBanner";
import { TaskActions } from "./TaskActions";
import { when } from "../utils/format";

/** The gutter mark for each kind. Text, not icons: it is read, not decorated. */
const MARK: Record<string, string> = {
  RUN_STARTED: "▸",
  PROMPT_SENT: "▸",
  COMMAND_RUN: "$",
  FILE_EDITED: "✎",
  TEST_RUN: "✓",
  COMMIT: "●",
  DECISION: "❝",
  SCOPE_DENIED: "⚠",
  BLOCKER: "⚠",
  BUDGET_WARNING: "⚠",
  BUDGET_EXCEEDED: "⚠",
  CHECKPOINT_WRITTEN: "◆",
  RUN_ENDED: "●",
  TASK_PAUSED: "❙❙",
  TASK_RESUMED: "▸",
};

/** Kinds that mean something went wrong, for tone only. */
const BAD = new Set(["SCOPE_DENIED", "BLOCKER", "BUDGET_EXCEEDED"]);

function str(value: unknown): string {
  return value === null || value === undefined ? "" : String(value);
}

/**
 * A worktree path as the repository sees it.
 *
 * The agent reports absolute paths inside its own worktree
 * (`C:\Users\...\.pegasus\worktrees\my-app\T-001\src\Main.java`), which is
 * true but unreadable, and on Windows long enough to dominate the line. The
 * workspace path is on the task record, so this is a real prefix strip rather
 * than a guess at where the repo root is. Falls back to the full path.
 */
function relative(path: string, workspace: string | null): string {
  if (!workspace) return path;
  const norm = (s: string) => s.replace(/\\/g, "/").replace(/\/+$/, "");
  const p = norm(path);
  const w = norm(workspace);
  return p.toLowerCase().startsWith(w.toLowerCase() + "/") ? p.slice(w.length + 1) : path;
}

/** One line of the story. Returns the text, and nothing it was not given. */
function describe(item: FeedItem, workspace: string | null): {
  text: string;
  detail?: string;
  mono?: boolean;
} {
  const p = item.payload;
  switch (item.kind) {
    case "RUN_STARTED":
      return { text: `Attempt ${item.attempt} started` };
    case "PROMPT_SENT":
      return {
        text: "Instructions sent to the agent",
        detail: p.chars ? `${p.chars} characters — the exact text is under Execution instructions` : undefined,
      };
    case "COMMAND_RUN": {
      const code = p.exit_code;
      return {
        text: str(p.command),
        mono: true,
        detail: code === 0 || code === undefined ? undefined : `exited ${str(code)}`,
      };
    }
    case "FILE_EDITED": {
      const path = relative(str(p.path), workspace);
      const ins = Number(p.insertions ?? 0);
      const del = Number(p.deletions ?? 0);
      const churn = ins || del ? ` +${ins} −${del}` : "";
      return { text: `${str(p.summary) || "Edited"} ${path}${churn}`.trim(), mono: true };
    }
    case "TEST_RUN":
      return {
        text: `Checks ${p.passed ? "passed" : "failed"}`,
        detail: str(p.command),
      };
    case "COMMIT":
      return { text: `Committed ${str(p.sha).slice(0, 12)}`, detail: str(p.subject) };
    case "DECISION":
      return { text: str(p.statement), detail: str(p.rationale) };
    case "SCOPE_DENIED":
      return { text: `Blocked write to ${str(p.path)}`, detail: str(p.reason) };
    case "BLOCKER":
      return { text: str(p.description) };
    case "BUDGET_WARNING":
      return { text: "Approaching this run's budget", detail: str(p.detail) };
    case "BUDGET_EXCEEDED":
      return { text: "Run stopped at its budget", detail: str(p.detail) };
    case "CHECKPOINT_WRITTEN":
      return { text: "Checkpoint saved — this is what a later attempt resumes from" };
    case "RUN_ENDED": {
      const cls = str(p.exit_class);
      return {
        text: EXIT_MEANING[cls] ?? (cls ? `Run ended: ${cls}` : "Run ended"),
        detail: str(p.detail) || undefined,
      };
    }
    case "TASK_PAUSED":
      return { text: `Paused by ${str(p.by) || "a person"}` };
    case "TASK_RESUMED":
      return { text: "Resumed from the saved checkpoint" };
    default:
      // An unknown kind still renders: the backend's event set can grow, and a
      // silently dropped line is a hole in the evidence.
      return { text: item.kind, detail: JSON.stringify(p).slice(0, 200) };
  }
}

export function TaskFeed({
  detail,
  project,
  agents,
  developerMode,
  onReconcile,
  revision,
}: {
  detail: TaskDetail;
  project: string | null;
  agents: { name: string; adapter: string; runId: number | null; email?: string | null;
            configDir?: string | null }[];
  developerMode: boolean;
  onReconcile: () => void | Promise<void>;
  revision?: number;
}) {
  const { task } = detail;
  const [feed, setFeed] = useState<TaskFeedView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const items = feed?.items ?? null;
  const state = presentation(task.state);
  const workspace = detail.workspace?.path ?? null;

  const load = useCallback(async () => {
    if (!project) return;
    try {
      setFeed(await api.taskFeed(project, task.ref));
      setError(null);
    } catch (exc) {
      setError(errorText(exc));
    }
  }, [project, task.ref]);

  useEffect(() => {
    void load();
  }, [load, detail.runs.length, task.updated_at, revision]);

  // Grouped by attempt, because "attempt 3 did this" is the unit a person
  // reasons in - one task, many agents, and the boundary matters.
  const groups: { attempt: number; agent: string | null; items: FeedItem[] }[] = [];
  for (const item of items ?? []) {
    const last = groups[groups.length - 1];
    if (last && last.attempt === item.attempt) last.items.push(item);
    else groups.push({ attempt: item.attempt, agent: item.agent, items: [item] });
  }

  return (
    <div className="feed">
      {error && <StatusBanner variant="error">{error}</StatusBanner>}

      {/* What was asked. The one thing here that is not an agent event. */}
      <section className="feed-request" aria-label="The request">
        <div className="feed-request-who">
          You{feed?.created_at ? ` · ${when(feed.created_at)}` : ""}
        </div>
        <p className="feed-request-body">{feed?.objective || task.objective || task.title}</p>
      </section>

      {items === null && !error && <p className="muted small">Loading the activity…</p>}

      {items !== null && items.length === 0 && (
        <p className="ws-empty">
          Nothing has happened yet. When an agent runs, every command, edit and
          decision it records appears here in order.
        </p>
      )}

      {groups.map((group) => (
        <section key={group.attempt} className="feed-group" aria-label={`Attempt ${group.attempt}`}>
          <header className="feed-group-head">
            <span className="feed-attempt">Attempt {group.attempt}</span>
            {group.agent && <span className="feed-agent mono truncate">{group.agent}</span>}
            <span className="feed-time">{when(group.items[0]?.ts)}</span>
          </header>

          <ol className="feed-lines">
            {group.items.map((item) => {
              const d = describe(item, workspace);
              return (
                <li
                  key={`${item.run_id}-${item.seq}`}
                  className={`feed-line ${BAD.has(item.kind) ? "is-bad" : ""} ${
                    item.kind === "DECISION" ? "is-thought" : ""
                  }`}
                >
                  <span className="feed-mark" aria-hidden="true">{MARK[item.kind] ?? "·"}</span>
                  <span className="feed-body">
                    <span className={`feed-text ${d.mono ? "mono" : ""}`} title={d.text}>
                      {d.text}
                    </span>
                    {d.detail && <span className="feed-detail">{d.detail}</span>}
                  </span>
                </li>
              );
            })}
          </ol>
        </section>
      ))}

      {/* The composer's honest shape: what actually influences the next attempt.
          Deliberately not a message box - see the note at the top of this file. */}
      <div className="feed-composer">
        <div className="feed-composer-state">
          <span className={`feed-composer-dot tone-${state.tone}`} aria-hidden="true" />
          <div className="feed-composer-copy">
            <strong>{state.label}</strong>
            <span className="small muted">{state.blurb}</span>
          </div>
        </div>
        <TaskActions
          project={project}
          taskRef={task.ref}
          state={task.state}
          checkpoint={detail.checkpoint}
          onReconcile={onReconcile}
          agents={agents}
          developerMode={developerMode}
          hideHint
        />
        <p className="feed-composer-note small muted">
          There is no message box here on purpose: a run is one attempt, and what
          carries to the next one is the checkpoint, never a conversation. To
          change what the next attempt sees, edit the objective, the scope or the
          attached context on the Overview tab.
        </p>
      </div>
    </div>
  );
}

