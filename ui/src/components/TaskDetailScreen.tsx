/**
 * Task Detail — "What happened to this task, and what do I do about it?"
 *
 * A routed page at /tasks/:ref. Deep-linkable.
 *
 * The page leads with the state and the one action that state affords, because
 * that is what a person came for. Everything underneath is evidence for that
 * decision, in the order it gets used: what was asked, what was saved, what the
 * checks said, why the agent did what it did. Raw event traffic deliberately
 * stays in Activity - a page that shows every tool call buries the three lines
 * that decide anything.
 *
 * No lifecycle logic lives here. `TaskActions` posts intents and this page
 * re-reads; `revision` bumps whenever the app's socket reports activity, so a run
 * that ends in another process updates this screen without anyone refreshing.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useParams, Link } from "react-router-dom";
import { api, type AgentRow, type TaskDetail,
  errorText,
} from "../api";
import { Icon } from "./Icon";
import { TaskResult } from "./TaskResult";
import { TaskRecovery } from "./TaskRecovery";
import { TaskExecution } from "./TaskExecution";
import { TaskVerification } from "./TaskVerification";
import { TaskFeed } from "./TaskFeed";
import { TaskAgentCard } from "./TaskAgentCard";
import { StateChip } from "./StateChip";
import { RiskChip } from "./RiskChip";
import { TaskRef } from "./TaskRef";
import { StatusBanner } from "./StatusBanner";
import { TaskActions } from "./TaskActions";
import { PausedPanel } from "./PausedPanel";
import { RequestPanel, ContextPanel, PromptPanel, DiffPanel } from "./RequestPanels";
import { presentation } from "../lifecycle";
import { sha } from "../utils/format";

/**
 * Whether context can be edited right now.
 *
 * The backend enforces no state restriction of its own on attaching context -
 * this is a UI-only lock, and it exists for one reason: "locked while the
 * task is in flight, because the record has to describe the run that is
 * actually happening" (RequestPanels.ContextPanel). That reason applies only
 * while an agent is actually holding the task (`tone === "active"`) or the
 * task is waiting on other work with nothing to act on yet (`"waiting"`).
 * Every other tone - paused, stopped-and-resumable, needs-a-person, idle,
 * even a task that gave up - is exactly the moment a person is about to
 * decide whether to retry, and often *because* they want to add something
 * the next attempt should see. Locking it there contradicted its own reason:
 * a task told to "continue with the failures as context" could not attach
 * anything.
 */
function contextEditable(state: string): boolean {
  const tone = presentation(state).tone;
  return tone !== "active" && tone !== "waiting" && tone !== "done";
}

const DEV_MODE_KEY = "pegasus.developerMode";

interface TaskDetailScreenProps {
  project: string | null;
  /** Increments when the live socket reports activity; forces a re-read. */
  revision?: number;
}

export function TaskDetailScreen({ project, revision = 0 }: TaskDetailScreenProps) {
  const { ref } = useParams<{ ref: string }>();
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [stale, setStale] = useState(false);
  const [showVerificationDetails, setShowVerificationDetails] = useState(false);
  const [developerMode, setDeveloperMode] = useState(() => {
    try {
      return window.localStorage.getItem(DEV_MODE_KEY) === "1";
    } catch {
      return false;
    }
  });

  const [agents, setAgents] = useState<
    {
      name: string;
      adapter: string;
      runId: number | null;
      email?: string | null;
      configDir?: string | null;
    }[]
  >([]);
  // The full records too: the agent card shows provider, account and capability
  // detail, and reducing them at fetch time is what forced the old screen to
  // guess at identity.
  const [agentRows, setAgentRows] = useState<AgentRow[]>([]);

  // Which reading of this task is on screen. Overview is the default because
  // it is the one that answers "what do I do next"; the feed answers "what
  // happened, in order", which is the second question, not the first.
  const [view, setView] = useState<"overview" | "feed">("overview");

  // "Review changes" scrolls to the diff rather than opening a second view of
  // it — the diff is already on the page, and a modal copy would be a second
  // place the same data is rendered.
  const changesRef = useRef<HTMLDivElement | null>(null);
  const scrollToChanges = useCallback(() => {
    changesRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, []);

  const [handoffOpen, setHandoffOpen] = useState(false);
  const [handoffText, setHandoffText] = useState<string>("");
  const [copySuccess, setCopySuccess] = useState(false);
  const [busySecondary, setBusySecondary] = useState(false);

  const fetchDetail = useCallback(async () => {
    if (!project || !ref) return;
    try {
      setDetail(await api.task(project, ref));
      setError(null);
      setStale(false);
    } catch (exc) {
      // Keep whatever is on screen and mark it stale rather than blanking the
      // page: a dropped connection is not evidence the task disappeared.
      setStale(true);
      setError(errorText(exc));
    }
  }, [project, ref]);

  useEffect(() => {
    void fetchDetail();
  }, [fetchDetail, revision]);

  useEffect(() => {
    if (!project) return;
    api
      .agents(project)
      .then((rows) => {
        setAgentRows(rows);
        setAgents(
          rows.map((r) => ({
            name: r.agent.name,
            adapter: r.agent.adapter,
            runId: r.run?.id ?? null,
            email: (r.agent.capabilities?.account_email as string | null) ?? null,
            configDir: (r.agent.capabilities?.config_dir as string | null) ?? null,
          })),
        );
      })
      .catch(() => {
        /* the picker degrades to hidden; not worth an error banner */
      });
  }, [project]);

  const toggleDeveloperMode = () => {
    setDeveloperMode((current) => {
      const next = !current;
      try {
        window.localStorage.setItem(DEV_MODE_KEY, next ? "1" : "0");
      } catch {
        /* private browsing; the toggle still works for this session */
      }
      return next;
    });
  };

  if (!detail) {
    return error ? <StatusBanner>{error}</StatusBanner> : <div className="muted">Loading…</div>;
  }

  const { task } = detail;
  const state = presentation(task.state);
  const latestRun = detail.runs.length > 0 ? detail.runs[detail.runs.length - 1] : null;
  // The run record names who ran it — resolved server-side, so a finished run
  // still says. Falling back to the live-agent match only covers a run whose
  // agent row has since been removed.
  const runningAgent =
    latestRun?.agent ??
    (latestRun ? agents.find((a) => a.runId === latestRun.id)?.name ?? null : null);

  // The API returns the kind uppercased ("TASK"/"INTEGRATION"); matching
  // case-insensitively so a casing change on either side cannot silently make
  // verification look like it never ran.
  const taskVerification = [...detail.verifications]
    .reverse()
    .find((v) => v.kind.toUpperCase() === "TASK");
  const integrationVerification = [...detail.verifications]
    .reverse()
    .find((v) => v.kind.toUpperCase() === "INTEGRATION");

  // Who this task is pointed at now, as a full record for the agent card.
  const agentRow =
    agentRows.find((r) => r.run?.id === latestRun?.id) ??
    agentRows.find((r) => r.agent.name === latestRun?.agent) ??
    null;
  const accountEmail = agentRow?.agent.capabilities?.account_email
    ? String(agentRow.agent.capabilities.account_email)
    : null;
  const writeScope = detail.scope.filter((s) => s.mode === "WRITE");
  const readScope = detail.scope.filter((s) => s.mode !== "WRITE");

  // A task that stopped and needs a decision gets the recovery card instead of
  // the plain result. Keyed on tone, not on a hand-listed set of states, so a
  // state added to the lifecycle is covered without editing this file.
  // PAUSED is excluded: it has its own panel and was not a fault.
  const needsRecovery =
    detail.runs.length > 0 &&
    task.state !== "PAUSED" &&
    ["attention", "resumable", "failed"].includes(state.tone);

  const handleCheckpoint = async () => {
    if (!project) return;
    setBusySecondary(true);
    try {
      await api.checkpoint(project, task.ref);
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusySecondary(false);
      await fetchDetail();
    }
  };

  const handleOpenHandoff = async () => {
    if (!project) return;
    setBusySecondary(true);
    try {
      const res = await api.handoff(project, task.ref);
      setHandoffText(res.markdown);
      setHandoffOpen(true);
      setCopySuccess(false);
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusySecondary(false);
    }
  };

  const handleCopyHandoff = async () => {
    try {
      await navigator.clipboard.writeText(handoffText);
      setCopySuccess(true);
      window.setTimeout(() => setCopySuccess(false), 2000);
    } catch {
      /* clipboard denied; the text is selectable in the modal */
    }
  };

  return (
    <div className="workspace">
      <nav className="breadcrumb" aria-label="Breadcrumb">
        {/* The surface is called Tasks in the side panel, so the crumb says
            Tasks. It said "Work", which was the tab's name two names ago. */}
        <Link to="/tasks">Tasks</Link>
        <span aria-hidden="true">/</span>
        <span className="mono">{task.ref}</span>
      </nav>

      {stale && (
        <StatusBanner variant="warn">
          Showing the last known state — the dashboard lost contact with the
          backend. It will reconcile as soon as the connection returns.
        </StatusBanner>
      )}

      {/* ── Header: what this is, where it stands, what to do next ───────── */}
      <header className={`ws-head tone-${state.tone}`}>
        <div className="ws-head-main">
          <div className="ws-head-title">
            <h1 className="ws-title">{task.title}</h1>
            <span className="mono faint ws-ref">{task.ref}</span>
          </div>
          <div className="ws-head-state">
            <StateChip state={task.state} />
            <RiskChip risk={task.risk_tier} />
            {accountEmail && (
              <span className="ws-head-account mono truncate" title={accountEmail}>
                <Icon name="mail" />
                {accountEmail}
              </span>
            )}
          </div>
        </div>

        {/* A blocked task carries its controls inside the recovery card, next
            to the explanation of what they will do. Two copies of the same
            primary button, one of them unexplained, is what made the recovery
            path feel disconnected. */}
        {!needsRecovery && (
          <TaskActions
            project={project}
            taskRef={task.ref}
            state={task.state}
            checkpoint={detail.checkpoint}
            onReconcile={fetchDetail}
            agents={agents}
            developerMode={developerMode}
          />
        )}
      </header>

      {task.state === "PAUSED" && <PausedPanel detail={detail} agentName={runningAgent} />}

      {/* ── What to do now, or what happened ─────────────────────────────── */}
      {needsRecovery ? (
        <TaskRecovery
          detail={detail}
          project={project}
          developerMode={developerMode}
          onReconcile={fetchDetail}
          agents={agents}
        />
      ) : (
        <TaskResult detail={detail} onReviewChanges={scrollToChanges} />
      )}

      {/* Two readings of one record. The header, the state and the recovery
          card stay above both, so switching tabs can never change what the
          task's state appears to be - only which evidence is on screen. */}
      {/* Declaring role="tab" is a promise that arrow keys move between them and
          that only the selected tab is in the tab order (the roving tabindex).
          Half of that pattern is worse than none: a screen reader announces
          "tab, 1 of 2" and then the arrow keys do nothing. */}
      <div
        className="ws-tabs"
        role="tablist"
        aria-label="How to view this task"
        onKeyDown={(event) => {
          if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
          event.preventDefault();
          const next = view === "overview" ? "feed" : "overview";
          setView(next);
          document.getElementById(`tab-${next}`)?.focus();
        }}
      >
        <button
          type="button"
          role="tab"
          id="tab-overview"
          aria-selected={view === "overview"}
          aria-controls="panel-overview"
          tabIndex={view === "overview" ? 0 : -1}
          className={`ws-tab ${view === "overview" ? "is-on" : ""}`}
          onClick={() => setView("overview")}
        >
          Overview
        </button>
        <button
          type="button"
          role="tab"
          id="tab-feed"
          aria-selected={view === "feed"}
          aria-controls="panel-feed"
          tabIndex={view === "feed" ? 0 : -1}
          className={`ws-tab ${view === "feed" ? "is-on" : ""}`}
          onClick={() => setView("feed")}
        >
          Activity feed
        </button>
      </div>

      {view === "feed" ? (
        <div role="tabpanel" id="panel-feed" aria-labelledby="tab-feed">
          <TaskFeed
            detail={detail}
            project={project}
            agents={agents}
            developerMode={developerMode}
            onReconcile={fetchDetail}
            revision={revision}
          />
        </div>
      ) : (
      /* ── Two columns: the story, and who is behind it ─────────────────── */
      <div className="ws-grid" role="tabpanel" id="panel-overview" aria-labelledby="tab-overview">
        <div className="ws-main">
          <RequestPanel
            objective={task.objective}
            title={task.title}
            agent={runningAgent}
            state={task.state}
            developerMode={developerMode}
          />

          <ContextPanel
            project={project}
            taskRef={task.ref}
            items={detail.context}
            editable={contextEditable(task.state)}
            developerMode={developerMode}
            onChanged={fetchDetail}
          />

          <PromptPanel project={project} taskRef={task.ref} revision={revision} />

          <TaskExecution
            detail={detail}
            project={project}
            agentName={runningAgent}
            showDenials={!needsRecovery}
          />

          <div ref={changesRef}>
            <DiffPanel project={project} taskRef={task.ref} revision={revision} />
          </div>

          <TaskVerification
            task={taskVerification}
            integration={integrationVerification}
            onOpenFailures={() => setShowVerificationDetails(true)}
            blockedLabel={needsRecovery ? state.label : null}
          />

          {/* Everything an operator needs and a developer does not read first. */}
          <details className="ws-advanced" open={showVerificationDetails}>
            <summary>Advanced details</summary>
            <div className="ws-advanced-body">
              <dl className="detail-list">
                <dt>State</dt>
                <dd className="mono">{task.state}</dd>
                {task.branch && (
                  <>
                    <dt>Branch</dt>
                    <dd className="mono wrap-anywhere">{task.branch}</dd>
                  </>
                )}
                {task.base_commit && (
                  <>
                    <dt>Base commit</dt>
                    <dd className="mono">{sha(task.base_commit)}</dd>
                  </>
                )}
                {detail.workspace && (
                  <>
                    <dt>Worktree</dt>
                    <dd className="mono wrap-anywhere">{detail.workspace.path}</dd>
                  </>
                )}
                {latestRun && (
                  <>
                    <dt>Latest run</dt>
                    <dd className="mono">#{latestRun.id} · attempt {latestRun.attempt}</dd>
                  </>
                )}
                <dt>Write scope</dt>
                <dd className="mono wrap-anywhere">
                  {writeScope.length > 0
                    ? writeScope.map((sc) => sc.path_glob).join(", ")
                    : "none declared"}
                </dd>
                {readScope.length > 0 && (
                  <>
                    <dt>Read scope</dt>
                    <dd className="mono wrap-anywhere">
                      {readScope.map((sc) => sc.path_glob).join(", ")}
                    </dd>
                  </>
                )}
              </dl>

              {detail.checkpoint && (
                <div className="ws-advanced-block">
                  <h3 className="ws-aside-title">Latest checkpoint</h3>
                  <p className="small muted">{detail.checkpoint.summary}</p>
                  {detail.checkpoint.files_changed.length > 0 && (
                    <ul className="plain small file-list-scroll">
                      {detail.checkpoint.files_changed.map((f, i) => (
                        <li key={i}>
                          <code>{f}</code>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}

              {detail.decisions.length > 0 && (
                <div className="ws-advanced-block">
                  <h3 className="ws-aside-title">Decisions recorded</h3>
                  {detail.decisions.slice(0, 6).map((d, i) => (
                    <div key={i} className="decision-item">
                      <div className="statement">{d.statement}</div>
                      {d.rationale && <div className="rationale">{d.rationale}</div>}
                    </div>
                  ))}
                </div>
              )}

              <div className="dev-actions">
                <button
                  type="button"
                  className="act act-neutral act-sm"
                  onClick={handleCheckpoint}
                  disabled={busySecondary}
                >
                  Capture checkpoint
                </button>
                <button
                  type="button"
                  className="act act-neutral act-sm"
                  onClick={handleOpenHandoff}
                  disabled={busySecondary}
                >
                  View handoff package
                </button>
                <button
                  type="button"
                  className="act act-neutral act-sm"
                  onClick={toggleDeveloperMode}
                >
                  Developer mode {developerMode ? "on" : "off"}
                </button>
              </div>
              {error && <p className="small bad">{error}</p>}
            </div>
          </details>
        </div>

        <aside className="ws-aside">
          <TaskAgentCard row={agentRow} ranAs={latestRun?.agent ?? runningAgent} />

          {(detail.depends_on.length > 0 ||
            detail.unblocks.length > 0 ||
            detail.conflicts_with.length > 0) && (
            <section className="ws-aside-card">
              <h3 className="ws-aside-title">Related work</h3>
              {detail.depends_on.length > 0 && (
                <p className="small">
                  <span className="muted">Waits for</span>{" "}
                  {detail.depends_on.map((t) => (
                    <TaskRef key={t.ref} taskRef={t.ref} />
                  ))}
                </p>
              )}
              {detail.unblocks.length > 0 && (
                <p className="small">
                  <span className="muted">Unblocks</span>{" "}
                  {detail.unblocks.map((t) => (
                    <TaskRef key={t.ref} taskRef={t.ref} />
                  ))}
                </p>
              )}
              {detail.conflicts_with.length > 0 && (
                <p className="small">
                  <span className="muted">Conflicts with</span>{" "}
                  {detail.conflicts_with.map((t) => (
                    <TaskRef key={t.ref} taskRef={t.ref} />
                  ))}
                </p>
              )}
            </section>
          )}
        </aside>
      </div>
      )}

      {/* ── Handoff modal ───────────────────────────────────────────────── */}
      {handoffOpen && (
        <div className="modal-backdrop" onClick={() => setHandoffOpen(false)}>
          <div
            className="modal"
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
          >
            <div className="modal-head">
              <h2 className="modal-title">
                Handoff package <span className="mono faint">{task.ref}</span>
              </h2>
              <div className="row-sm">
                <button type="button" className="act act-neutral" onClick={handleCopyHandoff}>
                  {copySuccess ? "Copied" : "Copy Markdown"}
                </button>
                <button
                  type="button"
                  className="icon-button"
                  onClick={() => setHandoffOpen(false)}
                  aria-label="Close"
                >
                  <Icon name="close" />
                </button>
              </div>
            </div>
            <div className="modal-body mono">{handoffText}</div>
          </div>
        </div>
      )}
    </div>
  );
}

