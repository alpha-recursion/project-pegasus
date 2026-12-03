/**
 * Overview — "What is happening right now?"
 *
 * The first screen most people see. Three metric cards at the top answer
 * the primary question, then state breakdown, provider capacity, integration
 * and baseline give the supporting context.
 */

import { Link } from "react-router-dom";
import type { Overview } from "../api";
import { StatusBanner } from "./StatusBanner";
import { ScreenHeader } from "./ScreenHeader";
import { tokens, sha } from "../utils/format";
import { useCurrency } from "../context/CurrencyContext";

export function OverviewScreen({ overview }: { overview: Overview }) {
  const { tasks, budget, integration, baseline } = overview;
  const { formatCost } = useCurrency();
  const total = tasks.total || 1; // avoid division by zero

  // Compute progress bar segments
  const completedPct = (tasks.completed / total) * 100;
  const activePct = (tasks.active / total) * 100;
  const byState = tasks.by_state;
  const reviewingCount = (byState["REVIEWING"] ?? 0) + (byState["NEEDS_HUMAN"] ?? 0) + (byState["AUTH_ERROR"] ?? 0);
  const reviewingPct = (reviewingCount / total) * 100;
  const blockedCount = (byState["BLOCKED"] ?? 0) + (byState["FAILED"] ?? 0) +
    (byState["TEST_FAILURE"] ?? 0) + (byState["INTEGRATION_FAILURE"] ?? 0) + (byState["CONFLICT"] ?? 0);
  const blockedPct = (blockedCount / total) * 100;
  const remainingPct = Math.max(0, 100 - completedPct - activePct - reviewingPct - blockedPct);

  // Paused work is deliberate, so it is reported as inventory rather than as a
  // problem: findable at a glance, never counted as something wrong and never
  // raised as an alert. The attention queue is the backend's decision and it
  // does not include PAUSED, which is the behaviour this mirrors.
  const pausedCount = byState["PAUSED"] ?? 0;

  // Non-zero states for the chip bar
  const nonZeroStates = Object.entries(byState).filter(([, count]) => count > 0);

  return (
    <>
      <ScreenHeader
        title="System"
        subtitle="Progress, capacity, and the integration branch"
      />

      {budget.scheduling_halted && (
        <StatusBanner>
          <strong>Scheduling is halted</strong> — {budget.halt_reason ?? "unknown reason"}.
          {" "}Nothing new starts until a run succeeds or an operator clears it.
        </StatusBanner>
      )}

      {/* ── Metric cards ─────────────────────────────────────────────── */}
      <div className="flex-row">
        <div className="metric-card">
          <h2 className="section-label">Progress</h2>
          <div className="metric-line">
            <span className="metric-value">{tasks.completed}</span>
            <span className="metric-label">of {tasks.total} tasks completed</span>
          </div>
          <div className="progress-bar">
            {completedPct > 0 && <div className="segment ok" style={{ width: `${completedPct}%` }} />}
            {activePct > 0 && <div className="segment accent" style={{ width: `${activePct}%` }} />}
            {reviewingPct > 0 && <div className="segment warn" style={{ width: `${reviewingPct}%` }} />}
            {blockedPct > 0 && <div className="segment bad" style={{ width: `${blockedPct}%` }} />}
            {remainingPct > 0 && <div className="segment muted-seg" style={{ width: `${remainingPct}%` }} />}
          </div>
          <div className="metric-detail">
            Completed means both gates passed.{" "}
            <Link to="/tasks?state=RUNNING">{tasks.active} in flight</Link>,{" "}
            <Link to="/attention">{reviewingCount} waiting on you</Link>,{" "}
            <Link to="/blocked">{blockedCount > 0 ? `${blockedCount} that cannot start` : "nothing blocked"}</Link>
            {byState["READY"] ? `, ${byState["READY"]} ready` : ""}.
          </div>
        </div>

        <div className="metric-card">
          <h2 className="section-label">In Flight</h2>
          <div className="metric-line">
            <span className="metric-value accent">{tasks.active}</span>
            <span className="metric-label">{tasks.active === 1 ? "agent holds a task" : "agents hold tasks"} right now</span>
          </div>
          <div className="metric-slots small mono dim">
            {budget.providers.map((p) => (
              <span key={p.name}>{p.name}: {p.max_concurrent} slot{p.max_concurrent !== 1 ? "s" : ""}{p.exhausted ? " · exhausted" : ""}</span>
            ))}
          </div>
        </div>

        {pausedCount > 0 && (
          <div className="metric-card tone-paused">
            <h2 className="section-label">Paused by you</h2>
            <div className="metric-line">
              <span className="metric-value paused">{pausedCount}</span>
              <span className="metric-label">
                {pausedCount === 1 ? "task is" : "tasks are"} waiting on you to pick them up
              </span>
            </div>
            <div className="metric-detail">
              Stopped on purpose, with the work saved.{" "}
              <Link to="/tasks?state=PAUSED">Review and resume</Link>.
            </div>
          </div>
        )}

        <div className="metric-card">
          <h2 className="section-label">Scheduling</h2>
          <div className="metric-line">
            <span className={`metric-value ${budget.scheduling_halted ? "bad" : ""}`}>
              {budget.consecutive_failures}
            </span>
            <span className="metric-label">of {budget.threshold} consecutive failures</span>
          </div>
          <div className="metric-detail">
            {budget.scheduling_halted
              ? "Scheduling is halted. Nothing new starts until the breaker is cleared."
              : `Scheduling is running. At ${budget.threshold}, nothing new starts.`
            }
          </div>
        </div>
      </div>

      {/* ── By state chips ───────────────────────────────────────────── */}
      <div className="panel">
        <div className="panel-header">
          <h2 className="section-label">By State</h2>
          <span className="section-subtitle">
            click a chip to filter the task list ·{" "}
            {22 - nonZeroStates.length} of 22 states have no tasks
          </span>
        </div>
        <div className="panel-body state-chip-row">
          {nonZeroStates.map(([state, count]) => (
            <Link
              key={state}
              to={`/tasks?state=${state}`}
              className={`state-chip is-countable ${state.toLowerCase()}`}
            >
              {state}
              <span className="state-chip-count">{count}</span>
            </Link>
          ))}
        </div>
      </div>

      {/* ── Provider capacity + Integration ───────────────────────────── */}
      <div className="flex-row">
        <div className="panel is-wide">
          <div className="panel-header">
            <h2 className="section-label">Provider Capacity</h2>
          </div>
          <table>
            <thead>
              <tr>
                <th>account</th>
                <th>concurrency</th>
                <th>tokens today</th>
                <th>cost today</th>
                <th>state</th>
              </tr>
            </thead>
            <tbody>
              {budget.providers.map((p) => (
                <tr key={p.name}>
                  <td className="mono">{p.name}</td>
                  <td>{p.max_concurrent}</td>
                  <td>
                    {tokens(p.tokens_today)}
                    {p.daily_token_budget ? ` / ${tokens(p.daily_token_budget)}` : ""}
                  </td>
                  <td>
                    {formatCost(p.cost_today)}
                    {p.daily_cost_budget ? ` / ${formatCost(p.daily_cost_budget)}` : ""}
                  </td>
                  <td className={p.exhausted ? "bad" : "ok"}>
                    {p.exhausted ? "exhausted" : "available"}
                  </td>
                </tr>
              ))}
              {budget.providers.length === 0 && (
                <tr><td colSpan={5} className="muted">No providers registered.</td></tr>
              )}
            </tbody>
          </table>
        </div>

        <div className="panel is-even">
          <div className="panel-header">
            <h2 className="section-label">Integration Branch</h2>
          </div>
          <div className="panel-body">
            <div className="small mono strong">{integration.branch}</div>
            {integration.exists ? (
              <div className="small muted spaced">
                head <span className="mono">{sha(integration.head)}</span> ·{" "}
                {integration.integrated.length} task{integration.integrated.length !== 1 ? "s" : ""} merged and re-verified
              </div>
            ) : (
              <div className="small muted spaced">
                Not created yet; the first integration makes it.
              </div>
            )}
          </div>

          <div className="panel-divider">
            <div className="panel-header">
              <h2 className="section-label">Baseline</h2>
            </div>
            <div className="panel-body">
              {baseline ? (
                <div className="small muted">
                  <span className="mono">{sha(baseline.commit_sha)}</span> ·{" "}
                  {baseline.failing.length} check{baseline.failing.length !== 1 ? "s" : ""} already red —
                  a task is judged on what it <em>newly</em> breaks.
                </div>
              ) : (
                <div className="small bad">
                  <strong>Baseline unavailable.</strong> Verification cannot establish new
                  failures against a baseline. Run <code>pegasus baseline capture</code>.
                </div>
              )}
            </div>
          </div>
        </div>
      </div>
    </>
  );
}

