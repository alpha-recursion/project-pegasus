/**
 * Verification as a first-class result (Phase 2E).
 *
 * Previously two dim lines reading "Task verification — its own worktree — not
 * run". Verification is the thing that decides whether a task is COMPLETED, so
 * it gets to look like a result.
 *
 * Everything here comes from the verification record. There is deliberately no
 * "42 tests passed" anywhere: the engine records which checks ran, their exit
 * codes, and the *names* of what failed — it does not count passing tests, so a
 * total would be invented. What is real is the check list and `failing`, and
 * that is what is shown.
 *
 * Status is never colour alone: every row carries an icon and a word, because a
 * red dot and a green dot are the same dot to a person who cannot separate them.
 */

import { useState } from "react";
import type { Verification, VerificationCheck } from "../api";
import { Icon } from "./Icon";

/** Human names for the check kinds the engine runs. */
const KIND_LABEL: Record<string, string> = {
  BUILD: "Build",
  TEST: "Tests",
  LINT: "Lint",
  TYPECHECK: "Types",
};

function label(kind: string): string {
  return KIND_LABEL[kind.toUpperCase()] ?? kind;
}

/** A check passed if it exited zero and did not blow its deadline. */
function checkPassed(c: VerificationCheck): boolean {
  return c.returncode === 0 && !c.timed_out;
}

export function TaskVerification({
  task,
  integration,
  onOpenFailures,
  blockedLabel,
}: {
  task?: Verification;
  integration?: Verification;
  onOpenFailures?: () => void;
  /**
   * The task's own recovery label (e.g. "Needs rework") when the task is
   * stuck on something verification does not decide - a scope denial, say.
   * Checks passing and the task being blocked are both true at once; without
   * this the two facts read as contradictory rather than independent.
   */
  blockedLabel?: string | null;
}) {
  const [showCommands, setShowCommands] = useState(false);

  const checks = task?.detail?.checks ?? [];
  const reason = task?.detail?.reason;
  const failures = [...(task?.newly_failing ?? []), ...(task?.still_failing ?? [])];

  // "Not run" is a third state, not a failure. A project with no configured
  // checks cannot complete a task, and saying so is the useful message.
  const neverRan = !task || (checks.length === 0 && task.passed !== true);

  return (
    <section className="ws-section" aria-labelledby="verification-heading">
      <div className="ws-section-head">
        <h2 className="ws-section-title" id="verification-heading">Verification</h2>
        {checks.length > 0 && (
          <button
            type="button"
            className="disclosure"
            aria-expanded={showCommands}
            onClick={() => setShowCommands((v) => !v)}
          >
            {showCommands ? "Hide commands" : "Show commands"}
          </button>
        )}
      </div>

      {/* These commands are configured once for the whole project (detected
          from the repo, or set in Settings) and run unchanged for every task -
          there is no per-task, per-language selection. Said explicitly so a
          check that looks unrelated to what this task changed reads as
          "how this project verifies," not as an unexplained false failure. */}
      {!neverRan && checks.length > 0 && (
        <p className="small muted verify-project-note">
          Project-wide checks — configured once for this repository, run the
          same way for every task regardless of what it changed.
        </p>
      )}

      {neverRan ? (
        <div className="verify-empty">
          <Icon name="alert-triangle" />
          <div>
            <strong>Not run.</strong>{" "}
            {reason ??
              "The checks have not run for this task yet, so nothing has been verified."}
            {reason?.includes("no verification commands") && (
              <p className="small muted note-under">
                A project with no configured checks cannot complete a task —
                treating "nothing to check" as a pass would approve everything.
              </p>
            )}
          </div>
        </div>
      ) : (
        <>
          <ul className="verify-list">
            {checks.map((c, i) => {
              const ok = checkPassed(c);
              return (
                <li key={`${c.kind}-${i}`} className={`verify-row ${ok ? "ok" : "bad"}`}>
                  <span className="verify-name">{label(c.kind)}</span>
                  <span className={`verify-state ${ok ? "ok" : "bad"}`}>
                    <Icon name={ok ? "check" : "close"} />
                    {ok
                      ? "Passed"
                      : c.timed_out
                        ? "Timed out"
                        : c.failing.length > 0
                          ? `${c.failing.length} failed`
                          : "Failed"}
                  </span>
                  {c.flaky && <span className="verify-flag">flaky — passed on retry</span>}
                  {showCommands && <code className="verify-command">{c.command}</code>}
                </li>
              );
            })}
          </ul>

          <div className={`verify-overall ${task?.passed ? "ok" : "bad"}`}>
            <Icon name={task?.passed ? "check" : "alert-triangle"} />
            <span>
              {/* Deliberately not "Ready for review": the checks passing is a
                  statement about the checks. Whether the task is ready is the
                  review gate's decision, and it can escalate a green run for
                  reasons verification never sees — a scope denial, say. */}
              <strong>{task?.passed ? "All checks passed" : "Needs attention"}</strong>
              {!task?.passed && failures.length > 0 && (
                <> — {failures.length} check{failures.length === 1 ? "" : "s"} failing</>
              )}
            </span>
            {!task?.passed && failures.length > 0 && onOpenFailures && (
              <button type="button" className="act act-neutral act-sm" onClick={onOpenFailures}>
                View failures
              </button>
            )}
          </div>

          {/* Both true at once, not contradictory: the checks are one gate,
              the task's own recovery state is another. Say so explicitly
              rather than leaving a green result next to a blocked task. */}
          {task?.passed && blockedLabel && (
            <p className="verify-reconcile small muted">
              <Icon name="alert-triangle" />
              Checks passed, but this task still can't continue — it's{" "}
              <strong>{blockedLabel}</strong>, which the checks above don't decide.
            </p>
          )}

          {failures.length > 0 && (
            <ul className="verify-failures">
              {failures.slice(0, 12).map((f) => (
                <li key={f}><code>{f}</code></li>
              ))}
              {failures.length > 12 && (
                <li className="muted small">and {failures.length - 12} more</li>
              )}
            </ul>
          )}
        </>
      )}

      {/* The integration gate is the second, separate claim: green merged, not
          green alone. It only exists once a task reaches it. */}
      {integration && (
        <div className={`verify-gate ${integration.passed ? "ok" : "bad"}`}>
          <Icon name={integration.passed ? "check" : "close"} />
          <span>
            <strong>Integration gate</strong> —{" "}
            {integration.passed
              ? "merged with everyone else's work and still passing"
              : "did not survive merging with other tasks"}
          </span>
        </div>
      )}
    </section>
  );
}
