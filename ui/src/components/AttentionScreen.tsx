/**
 * Attention — "Do I need to do something?"
 *
 * The highest-priority workflow. An ordered queue of items needing human
 * intervention, with the complete approval lifecycle and a success-oriented
 * empty state.
 */

import { useState } from "react";
import { Link } from "react-router-dom";
import { errorText, type AttentionRow, type Overview } from "../api";
import { StateChip } from "./StateChip";
import { TaskRef } from "./TaskRef";
import { EmptyState } from "./EmptyState";
import { TaskActions } from "./TaskActions";
import { presentation } from "../lifecycle";
import { ScreenHeader } from "./ScreenHeader";
import { Icon } from "./Icon";

interface AttentionScreenProps {
  rows: AttentionRow[];
  onApprove: (ref: string) => Promise<void>;
  overview: Overview | null;
  project: string | null;
  onReconcile: () => void | Promise<void>;
}

type ApproveState = "idle" | "confirming" | "pending" | "success" | "error";

export function AttentionScreen({
  rows,
  onApprove,
  overview,
  project,
  onReconcile,
}: AttentionScreenProps) {
  const [approveState, setApproveState] = useState<Record<string, ApproveState>>({});
  const [approveError, setApproveError] = useState<string | null>(null);

  const getState = (ref: string): ApproveState => approveState[ref] ?? "idle";

  const requestConfirm = (ref: string) => {
    setApproveState((prev) => ({ ...prev, [ref]: "confirming" }));
  };

  const cancelConfirm = (ref: string) => {
    setApproveState((prev) => ({ ...prev, [ref]: "idle" }));
  };

  const approve = async (ref: string) => {
    setApproveError(null);
    setApproveState((prev) => ({ ...prev, [ref]: "pending" }));
    try {
      await onApprove(ref);
      setApproveState((prev) => ({ ...prev, [ref]: "success" }));
    } catch (exc) {
      setApproveError(errorText(exc));
      setApproveState((prev) => ({ ...prev, [ref]: "error" }));
    }
  };

  // Empty state
  if (rows.length === 0) {
    /* A project with no tasks used to read "0 tasks: 0 running, 0 completed, 0
       other" - four zeros that look like something failed to load rather than
       like an empty project. The counts are worth printing only when there is
       something to count. */
    const counts = overview?.tasks;
    const summary =
      counts && counts.total > 0
        ? `${counts.total} tasks: ${counts.active} running, ${counts.completed} completed, ` +
          `${counts.total - counts.active - counts.completed} other. ` +
          "All are progressing without human intervention."
        : counts
          ? "This project has no tasks yet."
          : "All tasks are progressing without human intervention.";

    return (
      <>
        <ScreenHeader title="Needs a person" subtitle="Nothing is waiting right now" />
        <EmptyState
          title="Nothing is waiting on you"
          description={summary}
          linkText="What changed recently"
          linkTo="/activity"
        />
      </>
    );
  }

  return (
    <>
      <ScreenHeader
        title="Needs a person"
        subtitle={`${rows.length} item${rows.length !== 1 ? "s" : ""}. ${
          rows.filter((r) => r.can_approve).length > 0
            ? `${rows.filter((r) => r.can_approve).length} can be approved now.`
            : "None can be approved right now."
        }`}
      />

      {approveError && <div className="banner">{approveError}</div>}

      {/* ── Queue table ──────────────────────────────────────────────── */}
      <div className="panel is-clipped">
        <table>
          <thead>
            <tr>
              <th className="col-index">#</th>
              <th className="col-task">Task</th>
              <th>Reason</th>
              <th className="col-action">Action</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row, index) => {
              const state = getState(row.task.ref);
              const isWarn = ["REVIEWING", "NEEDS_HUMAN", "AUTH_ERROR"].includes(row.task.state);
              return (
                <tr key={row.task.id} className={`queue-row ${isWarn ? "is-warn" : "is-bad"}`}>
                  <td className="mono faint">{index + 1}</td>
                  <td>
                    <div className="queue-task-head">
                      <TaskRef taskRef={row.task.ref} />
                      <StateChip state={row.task.state} />
                      {row.review && <span className="risk-chip">risk {row.review.risk_tier}</span>}
                    </div>
                    <p className="queue-task-title">{row.task.title}</p>
                    <div className="queue-task-meta">
                      {row.task.attempt_count} attempt{row.task.attempt_count !== 1 ? "s" : ""}
                      {row.review ? ` · review #${row.review.id}` : ""}
                    </div>
                  </td>
                  <td>
                    <p className={`queue-reason ${isWarn ? "is-warn" : "is-bad"}`}>{row.reason}</p>
                    {row.can_approve && (
                      <div className="queue-note">
                        Approving merges the task branch and re-runs the whole suite against the baseline. It can take minutes.
                      </div>
                    )}
                  </td>
                  <td>
                    <div className="queue-actions">
                      {row.can_approve && (
                        <>
                          {state === "idle" && (
                            <button
                              className="action warning"
                              onClick={() => requestConfirm(row.task.ref)}
                            >
                              Approve &amp; integrate
                            </button>
                          )}
                          {state === "confirming" && (
                            <div className="queue-confirm">
                              <p className="queue-confirm-text">
                                This will merge the branch and re-run the full suite. Continue?
                              </p>
                              <div className="queue-confirm-row">
                                <button
                                  className="action warning"
                                  onClick={() => approve(row.task.ref)}
                                >
                                  Yes, approve
                                </button>
                                <button
                                  className="ghost"
                                  onClick={() => cancelConfirm(row.task.ref)}
                                >
                                  cancel
                                </button>
                              </div>
                            </div>
                          )}
                          {state === "pending" && (
                            <p className="queue-status is-running">
                              <span className="act-spinner" aria-hidden="true" />
                              Integrating…
                            </p>
                          )}
                          {state === "success" && (
                            <p className="queue-status is-ok">
                              <Icon name="check" size="sm" /> Integrated successfully
                            </p>
                          )}
                          {state === "error" && (
                            <p className="queue-status is-bad">
                              <Icon name="close" size="sm" /> Integration failed
                            </p>
                          )}
                        </>
                      )}
                      {!row.can_approve && row.task.state !== "BLOCKED" && (
                        <TaskActions
                          project={project}
                          taskRef={row.task.ref}
                          state={row.task.state}
                          onReconcile={onReconcile}
                          compact
                        />
                      )}
                      <Link to={`/tasks/${row.task.ref}`} className="mono small">
                        open {row.task.ref} →
                      </Link>
                      {row.task.state === "BLOCKED" && (
                        <Link to="/blocked" className="ghost">
                          see why in Blocked →
                        </Link>
                      )}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {/* ── Queue order footer ───────────────────────────────────────── */}
      <div className="queue-order">
        <span>Queue order</span>
        {["AUTH_ERROR", "NEEDS_HUMAN", "CONFLICT", "REVIEWING", "INTEGRATION_FAILURE", "TEST_FAILURE", "BLOCKED"].map((state) => {
          const count = rows.filter((r) => r.task.state === state).length;
          return (
            <span
              key={state}
              className={`state-chip tone-${presentation(state).tone}`}
              title={state}
            >
              {presentation(state).label} {count}
            </span>
          );
        })}
      </div>
    </>
  );
}
