/**
 * The paused card: what was saved, and what resuming will actually do.
 *
 * Everything here is read from the backend's checkpoint and run rows. Nothing is
 * counted, summarised or estimated in the browser - the checkpoint summary is
 * composed server-side from the event log and Git, and that is precisely the
 * value of showing it rather than a number this component invented.
 *
 * The card is deliberately not styled as a failure. A paused task is the user's
 * own decision and the work is intact; red would be a lie, and amber would put it
 * in the attention queue in the reader's head even though it is not there.
 *
 * It is also honest about the one thing resume does not do. Continuity here comes
 * from the checkpoint, not from a vendor conversation - so a resumed run is a new
 * attempt reading a summary, not the old process waking up. Saying that plainly
 * is cheaper than letting somebody discover it from a token bill.
 */

import type { TaskDetail } from "../api";
import { checkpointHasProgress } from "../lifecycle";
import { duration } from "../utils/format";

interface PausedPanelProps {
  detail: TaskDetail;
  /** Agent name for the paused run, when the API can identify it. */
  agentName?: string | null;
}

export function PausedPanel({ detail, agentName }: PausedPanelProps) {
  const { checkpoint, runs, decisions } = detail;
  // The most recent attempt is the one that was paused.
  const run = runs.length > 0 ? runs[runs.length - 1] : null;
  const hasProgress = checkpointHasProgress(checkpoint);

  return (
    <section className="paused-panel" aria-label="Paused task summary">
      <header className="paused-header">
        <span className="paused-mark" aria-hidden="true" />
        <div>
          <h2 className="paused-title">Paused by you</h2>
          <p className="paused-sub">
            {run ? `Attempt ${run.attempt}` : "No attempt recorded"}
            {agentName ? ` · ${agentName}` : ""}
            {run?.started_at ? ` · ${duration(run.started_at, run.ended_at)} of execution` : ""}
          </p>
        </div>
      </header>

      {checkpoint ? (
        <div className="paused-body">
          {/* Server-composed. The counts in it are the orchestrator's, not ours. */}
          <div className="paused-block">
            <h3 className="section-label">Saved</h3>
            <p className="paused-summary">{checkpoint.summary}</p>
            <ul className="paused-counts">
              <li>
                <strong>{checkpoint.files_changed.length}</strong> file
                {checkpoint.files_changed.length === 1 ? "" : "s"} changed
              </li>
              <li>
                <strong>{decisions.length}</strong> decision
                {decisions.length === 1 ? "" : "s"} recorded
              </li>
              {checkpoint.phase && (
                <li>
                  reached <span className="mono">{checkpoint.phase}</span>
                </li>
              )}
            </ul>
          </div>

          {checkpoint.done.length > 0 && (
            <div className="paused-block">
              <h3 className="section-label">Done</h3>
              <ul className="paused-list">
                {checkpoint.done.slice(0, 8).map((item, i) => (
                  <li key={i}>{item}</li>
                ))}
              </ul>
              {checkpoint.done.length > 8 && (
                <p className="faint small">
                  and {checkpoint.done.length - 8} more — the full checkpoint is below
                </p>
              )}
            </div>
          )}

          {checkpoint.undone.length > 0 && (
            <div className="paused-block">
              <h3 className="section-label">Still open</h3>
              <ul className="paused-list open">
                {checkpoint.undone.slice(0, 8).map((item, i) => (
                  <li key={i}>{item}</li>
                ))}
              </ul>
            </div>
          )}

          {checkpoint.blockers.length > 0 && (
            <div className="paused-block">
              <h3 className="section-label">Blockers</h3>
              <ul className="paused-list open">
                {checkpoint.blockers.map((item, i) => (
                  <li key={i}>{item}</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      ) : (
        <p className="paused-empty">
          No checkpoint was recorded for this task, so there is nothing saved to
          continue from. Resuming will start the task again from the beginning.
        </p>
      )}

      <p className="paused-note">
        {hasProgress
          ? "Resuming starts a new attempt that reads this checkpoint. The agent re-reads the branch to confirm it — it does not carry on mid-thought, and it can be a different agent than the one that stopped."
          : "Resuming starts this task again from the beginning."}
      </p>
    </section>
  );
}
