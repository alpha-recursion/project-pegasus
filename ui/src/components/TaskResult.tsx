/**
 * The outcome, in one place (Phase 2F).
 *
 * A person arriving at a finished task wants three things: what happened, what
 * it changed, and what to do next. Previously they had to assemble that from a
 * state chip, an eight-row attempt table and a diff panel at the bottom of the
 * page.
 *
 * Everything here is read from the record:
 *   * the sentence comes from `lifecycle.presentation(state).blurb`, the same
 *     source the chips and buttons use, so the page cannot disagree with itself;
 *   * the file count comes from the checkpoint's `files_changed`;
 *   * the reason comes from `review.notes`, which is what the gate actually
 *     wrote.
 *
 * Nothing is summarised into a number the backend does not hold — in particular
 * there is no test count, because the verification record does not carry one.
 */

import type { TaskDetail } from "../api";
import { presentation, type StateTone } from "../lifecycle";
import { Icon, type IconName } from "./Icon";

/** Which icon reads as this outcome. Tone drives colour; the icon is the
    non-colour half, so the status survives a monochrome screen. */
const TONE_ICON: Record<StateTone, IconName> = {
  active: "refresh",
  attention: "alert-triangle",
  paused: "shield",
  resumable: "refresh",
  waiting: "shield",
  done: "check",
  failed: "close",
  idle: "file",
};

export function TaskResult({
  detail,
  onReviewChanges,
}: {
  detail: TaskDetail;
  onReviewChanges?: () => void;
}) {
  const { task, checkpoint, review } = detail;
  const state = presentation(task.state);

  // Only worth showing once something has actually happened to the task.
  const hasRun = detail.runs.length > 0;
  if (!hasRun) return null;

  const filesChanged = checkpoint?.files_changed?.length ?? 0;
  const blockers = checkpoint?.blockers ?? [];

  return (
    <section className={`result-card tone-${state.tone}`} aria-labelledby="result-heading">
      <div className="result-head">
        <span className={`result-icon tone-${state.tone}`}>
          <Icon name={TONE_ICON[state.tone]} size="lg" />
        </span>
        <div className="result-head-main">
          <h2 className="result-title" id="result-heading">{state.label}</h2>
          <p className="result-blurb">{state.blurb}</p>
        </div>
      </div>

      <dl className="result-facts">
        {filesChanged > 0 && (
          <div className="result-fact">
            <dt>Files changed</dt>
            <dd>{filesChanged}</dd>
          </div>
        )}
        {detail.denials.length > 0 && (
          <div className="result-fact">
            <dt>Writes blocked</dt>
            <dd>{detail.denials.length}</dd>
          </div>
        )}
        <div className="result-fact">
          <dt>Attempts</dt>
          <dd>{detail.runs.length}</dd>
        </div>
      </dl>

      {/* What the review gate actually wrote — the reason a person is being
          asked to look, in the gate's own words. */}
      {review?.notes && (
        <p className="result-reason">
          <strong>Why this needs you:</strong> {review.notes}
        </p>
      )}

      {blockers.length > 0 && (
        <div className="result-blockers">
          <p className="small"><strong>Blockers recorded by the agent</strong></p>
          <ul>
            {blockers.slice(0, 4).map((b, i) => <li key={i}>{b}</li>)}
          </ul>
        </div>
      )}

      {filesChanged > 0 && onReviewChanges && (
        <div className="result-actions">
          <button type="button" className="act act-primary" onClick={onReviewChanges}>
            Review changes
          </button>
        </div>
      )}
    </section>
  );
}
