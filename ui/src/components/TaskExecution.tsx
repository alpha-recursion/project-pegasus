/**
 * Execution, in the user's language (Phase 2C).
 *
 * The previous primary view of execution was an eight-row table of `CRASH`,
 * `QUOTA_LIMIT`, `SUCCESS` and `result: success`. Those are the orchestrator's
 * own words — normalized exit classes, which exist so adapters route
 * identically, not so people read them.
 *
 * What leads now is a sentence about what happened, and the attempt history is
 * still there, one disclosure away and unchanged. Nothing is summarised away:
 * the table is the same table.
 *
 * Every phrase is derived from a real field. `exit_class` is a closed set from
 * `pegasus/enums.py`, so the mapping is exhaustive rather than a guess, and an
 * unrecognised value falls through to the raw class instead of being described
 * wrongly.
 */

import { useState } from "react";
import { Link } from "react-router-dom";
import type { TaskDetail } from "../api";
import { Icon } from "./Icon";
import { EXIT_MEANING } from "../lifecycle";
import { when, tokens, duration } from "../utils/format";
import { useCurrency } from "../context/CurrencyContext";

type Run = TaskDetail["runs"][number];

/** The live phases a run passes through, phrased as activity. */
const RUN_STATE_PHRASE: Record<string, string> = {
  STARTING: "Starting up",
  RUNNING: "Working",
  FINISHED: "Finished",
  ABANDONED: "Lost contact",
};

export function TaskExecution({
  detail,
  project,
  agentName,
  showDenials = true,
}: {
  detail: TaskDetail;
  project: string | null;
  agentName: string | null;
  /** False when the recovery card is already listing them, above. */
  showDenials?: boolean;
}) {
  const [showAttempts, setShowAttempts] = useState(false);
  const { formatCost } = useCurrency();
  const runs = detail.runs;
  const latest = runs.length > 0 ? runs[runs.length - 1] : null;

  if (!latest) {
    return (
      <section className="ws-section" aria-labelledby="execution-heading">
        <div className="ws-section-head">
          <h2 className="ws-section-title" id="execution-heading">Execution</h2>
        </div>
        <p className="ws-empty">
          This task has not run yet. Starting it gives an agent a worktree and
          the instructions below.
        </p>
      </section>
    );
  }

  const live = latest.state === "RUNNING" || latest.state === "STARTING";
  const who = latest.agent ?? agentName;

  return (
    <section className="ws-section" aria-labelledby="execution-heading">
      <div className="ws-section-head">
        <h2 className="ws-section-title" id="execution-heading">Execution</h2>
        <span className="ws-section-note">
          {runs.length} attempt{runs.length === 1 ? "" : "s"} — one task, many agents
        </span>
      </div>

      {/* The headline: who, doing what, right now or last time. */}
      <div className={`exec-status ${live ? "live" : ""}`}>
        {live && <span className="exec-pulse" aria-hidden="true" />}
        <div className="exec-status-main">
          <p className="exec-headline">
            {live
              ? `${who ?? "An agent"} is working`
              : `${who ?? "The agent"} — ${
                  EXIT_MEANING[latest.exit_class ?? ""] ??
                  RUN_STATE_PHRASE[latest.state] ??
                  latest.exit_class ??
                  latest.state
                }`}
          </p>
          <p className="exec-sub small muted">
            Attempt {latest.attempt} · started {when(latest.started_at)}
            {latest.ended_at
              ? ` · ran for ${duration(latest.started_at, latest.ended_at)}`
              : ""}
            {latest.output_tokens > 0 &&
              ` · ${tokens(latest.input_tokens + latest.output_tokens)} tokens · ${formatCost(latest.cost)}`}
          </p>
          {/* The vendor's own words, kept because a wrong-but-visible
              classification must stay diagnosable. */}
          {latest.exit_detail && !live && (
            <p className="exec-detail small">{latest.exit_detail}</p>
          )}
        </div>
      </div>

      <div className="ws-section-actions">
        <button
          type="button"
          className="disclosure"
          aria-expanded={showAttempts}
          onClick={() => setShowAttempts((v) => !v)}
        >
          {showAttempts ? "Hide technical activity" : "View technical activity"}
        </button>
        {project && (
          <Link className="disclosure" to={`/logs?task=${detail.task.ref}`}>
            Open logs
          </Link>
        )}
      </div>

      {showAttempts && (
        <div className="panel attempts-panel">
          <table className="attempts-table">
            <thead>
              <tr>
                <th>#</th>
                <th>agent</th>
                <th>outcome</th>
                <th>tokens</th>
                <th>cost</th>
                <th>detail</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((r: Run) => (
                <tr key={r.id}>
                  <td className="mono">{r.attempt}</td>
                  <td className="mono">{r.agent ?? "—"}</td>
                  <td>
                    <span className={`exit-chip ${(r.exit_class ?? "").toLowerCase()}`}>
                      {r.exit_class ?? r.state}
                    </span>
                  </td>
                  <td className="mono">{tokens(r.input_tokens + r.output_tokens)}</td>
                  <td className="mono">{formatCost(r.cost)}</td>
                  <td className="small muted exec-cell">{r.exit_detail ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* Denials are evidence about the decomposition, not agent misbehaviour
          (section 10.1), so they are phrased that way. */}
      {showDenials && detail.denials.length > 0 && (
        <div className="exec-denials">
          <p className="small">
            <Icon name="shield" />{" "}
            <strong>
              {detail.denials.length} write{detail.denials.length === 1 ? "" : "s"} blocked
            </strong>{" "}
            — the agent reached outside what this task is allowed to change. That
            usually means the task's scope is wrong, not that the agent
            misbehaved.
          </p>
          <ul className="denial-list">
            {detail.denials.slice(0, 5).map((d, i) => (
              <li key={i}>
                <code>{d.path}</code> <span className="muted">— {d.reason}</span>
              </li>
            ))}
            {detail.denials.length > 5 && (
              <li className="muted small">and {detail.denials.length - 5} more</li>
            )}
          </ul>
        </div>
      )}
    </section>
  );
}

