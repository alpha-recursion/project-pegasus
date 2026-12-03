/**
 * How to unblock a stopped task.
 *
 * The screen already said *why* a task stopped. What it never said was what to
 * do about it: the diagnosis sat in one card, the current scope in an Advanced
 * disclosure, the blocked paths in a third panel, and the button that claimed to
 * "fix scope" in a fourth — and that button only re-ran the task.
 *
 * This puts the whole recovery in one place: why it stopped, what was blocked,
 * what has to change, the scope as it stands, and the real next action.
 *
 * Two honesty rules shape it:
 *
 *   * **A denial is only offered as fixable when scope can actually fix it.**
 *     `ScopePolicy` refuses `.git/**`, `.pegasus/**` and `.env` beneath the
 *     allowlist ("protected path"), and refuses anything outside the workspace
 *     — no glob grants those. Offering "add it to scope" there would be a button
 *     that cannot work, so those are listed with what they actually mean.
 *   * **Every action comes from the lifecycle registry.** The buttons are the
 *     same `TaskActions` the header renders, so this cannot offer a transition
 *     the backend would refuse.
 */

import { useState } from "react";
import { api, type TaskDetail,
  errorText,
} from "../api";
import { TaskActions } from "./TaskActions";
import { Icon } from "./Icon";
import { presentation } from "../lifecycle";

/** Denials whose reason means no write scope could ever have allowed them. */
function grantable(reason: string): boolean {
  const r = reason.toLowerCase();
  if (r.includes("protected path")) return false;
  if (r.includes("outside the task workspace")) return false;
  // Shell denials name the program, not a path scope could widen.
  if (r.includes("changes the repository")) return false;
  return r.includes("declared write scope") || r.includes("out of scope");
}

/** A short label for what kind of block this was. */
function denialKind(reason: string): string {
  const r = reason.toLowerCase();
  if (r.includes("protected path")) return "Protected path";
  if (r.includes("outside the task workspace")) return "Outside the workspace";
  if (r.includes("changes the repository")) return "Git command";
  if (r.includes("declared write scope")) return "Outside declared scope";
  return "Blocked";
}

export function TaskRecovery({
  detail,
  project,
  developerMode,
  onReconcile,
  agents,
}: {
  detail: TaskDetail;
  project: string | null;
  developerMode: boolean;
  onReconcile: () => void | Promise<void>;
  agents: { name: string; adapter: string; runId: number | null; email?: string | null }[];
}) {
  const { task } = detail;
  const state = presentation(task.state);
  const [glob, setGlob] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showOverride, setShowOverride] = useState(false);

  const writeScope = detail.scope.filter((s) => s.mode === "WRITE");
  const denials = detail.denials;
  const fixable = denials.filter((d) => grantable(d.reason));

  const failures = (() => {
    const v = [...detail.verifications].reverse().find((x) => x.kind.toUpperCase() === "TASK");
    return [...(v?.newly_failing ?? []), ...(v?.still_failing ?? [])];
  })();

  const isScopeBlock = denials.length > 0;
  const isQuota = task.state === "QUOTA_EXHAUSTED";
  const isAuth = task.state === "AUTH_ERROR";
  const isTestFail = task.state === "TEST_FAILURE" || failures.length > 0;

  async function addScope() {
    const value = glob.trim();
    if (!project || !value) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await api.addTaskScope(project, task.ref, value);
      setNotice(`Added ${value} to this task's write scope.`);
      setGlob("");
      await onReconcile();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className={`recovery tone-${state.tone}`} aria-labelledby="recovery-heading">
      <div className="recovery-head">
        <span className={`recovery-icon tone-${state.tone}`}>
          <Icon name="alert-triangle" size="lg" />
        </span>
        <h2 className="recovery-title" id="recovery-heading">
          {isScopeBlock
            ? "This task tried to change files outside its allowed scope"
            : isQuota
              ? "The agent ran out of available quota"
              : isAuth
                ? "The Claude account is not authenticated"
                : isTestFail
                  ? `${failures.length || "Some"} check${failures.length === 1 ? "" : "s"} failed`
                  : state.blurb}
        </h2>
      </div>

      {/* ── Why it stopped ───────────────────────────────────────────────── */}
      <div className="recovery-block">
        <h3 className="recovery-subtitle">Why it stopped</h3>
        <p className="recovery-text">
          {isScopeBlock ? (
            <>
              {denials.length} write{denials.length === 1 ? " was" : "s were"} blocked
              during the run because {denials.length === 1 ? "it was" : "they were"}{" "}
              outside what this task is allowed to change.
            </>
          ) : isQuota ? (
            <>The provider account reached its limit. The work is saved, and a different account can pick it up.</>
          ) : isAuth ? (
            <>The agent could not sign in, so no task on this provider account will run.</>
          ) : isTestFail ? (
            <>Checks that passed before this task now fail against the captured baseline.</>
          ) : (
            state.blurb
          )}
        </p>
        {detail.review?.notes && (
          <p className="recovery-note">{detail.review.notes}</p>
        )}
      </div>

      {/* ── What was blocked ─────────────────────────────────────────────── */}
      {isScopeBlock && (
        <div className="recovery-block">
          <h3 className="recovery-subtitle">Blocked writes</h3>
          <ul className="blocked-list">
            {denials.map((d, i) => (
              <li key={i} className={grantable(d.reason) ? "is-fixable" : ""}>
                <code className="blocked-path">{d.path}</code>
                <span className="blocked-kind">{denialKind(d.reason)}</span>
                <span className="blocked-reason">{d.reason}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {isTestFail && failures.length > 0 && (
        <div className="recovery-block">
          <h3 className="recovery-subtitle">What failed</h3>
          <ul className="blocked-list">
            {failures.slice(0, 10).map((f) => (
              <li key={f}><code className="blocked-path">{f}</code></li>
            ))}
            {failures.length > 10 && (
              <li className="muted small">and {failures.length - 10} more</li>
            )}
          </ul>
        </div>
      )}

      {/* ── What needs to change ─────────────────────────────────────────── */}
      <div className="recovery-block">
        <h3 className="recovery-subtitle">What needs to change</h3>
        {isScopeBlock && fixable.length > 0 && (
          <>
            <p className="recovery-text">
              Widen this task's write scope so the agent can make the changes it
              needs, then run it again.
            </p>
            <div className="scope-add">
              <label className="sr-only" htmlFor="recovery-glob">
                Path pattern to add to the write scope
              </label>
              <input
                id="recovery-glob"
                className="field-control mono"
                placeholder="src/reports/**"
                value={glob}
                onChange={(e) => setGlob(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") { e.preventDefault(); void addScope(); }
                }}
              />
              <button
                type="button"
                className="act act-neutral"
                onClick={() => void addScope()}
                disabled={busy || !glob.trim()}
              >
                {busy ? "Adding…" : "Add to scope"}
              </button>
            </div>
          </>
        )}

        {isScopeBlock && fixable.length === 0 && (
          <p className="recovery-text">
            None of these can be allowed by widening the scope — they are
            refused beneath the allowlist, not by it. Pegasus commits this task's
            in-scope work itself, so the agent does not need to run{" "}
            <code>git add</code>, and it cannot write outside its own worktree.
            Re-running is usually enough; if the agent keeps trying, the
            objective is asking for something outside this task's boundary.
          </p>
        )}

        {isQuota && (
          <p className="recovery-text">
            Choose an agent on a different provider account below, then
            continue. The checkpoint is what the next agent receives — no
            conversation carries over.
          </p>
        )}
        {isAuth && (
          <p className="recovery-text">
            Sign the account in with the Claude CLI, then use{" "}
            <strong>Check account</strong> on the Agents screen to pick it up
            before retrying.
          </p>
        )}
        {isTestFail && (
          <p className="recovery-text">
            Continue the task with the failures as context, or fix them yourself
            on the branch and re-run the checks.
          </p>
        )}

        {notice && <p className="recovery-ok"><Icon name="check" /> {notice}</p>}
        {error && <p className="small bad">{error}</p>}
      </div>

      {/* ── Current scope ────────────────────────────────────────────────── */}
      {isScopeBlock && (
        <div className="recovery-block">
          <h3 className="recovery-subtitle">Current scope</h3>
          {writeScope.length > 0 ? (
            <ul className="scope-chips">
              {writeScope.map((s, i) => (
                <li key={i}><code>{s.path_glob}</code></li>
              ))}
            </ul>
          ) : (
            <p className="recovery-text">
              No write scope is declared, so every write would be denied.
            </p>
          )}
        </div>
      )}

      {/* ── The next action ──────────────────────────────────────────────── */}
      <div className="recovery-actions">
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
      </div>

      {/* ── The safety override, deliberately not an equal option ────────── */}
      {isScopeBlock && developerMode && (
        <div className="recovery-override">
          <button
            type="button"
            className="disclosure"
            aria-expanded={showOverride}
            onClick={() => setShowOverride((v) => !v)}
          >
            Advanced
          </button>
          {showOverride && (
            <div className="recovery-override-body">
              <p className="small">
                <strong>Run without file-scope enforcement.</strong> The agent may
                then write anywhere inside its worktree, and out-of-scope writes
                are neither refused nor recorded.
              </p>
              <p className="small muted">
                This is a deliberate safety override, not the recommended repair.
                Scope denials are how Pegasus tells you the task was described
                wrongly — turning them off hides the signal rather than fixing it.
                The option lives on the run controls above under developer mode.
              </p>
            </div>
          )}
        </div>
      )}
    </section>
  );
}

