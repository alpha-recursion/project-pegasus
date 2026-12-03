/**
 * Blocked — "Why isn't something running?"
 *
 * One screen for three causes: the global breaker, exhausted providers,
 * and per-task dependencies/conflicts.
 */

import type { BlockedView } from "../api";
import { StateChip } from "./StateChip";
import { TaskRef } from "./TaskRef";
import { StatusBanner } from "./StatusBanner";
import { EmptyState } from "./EmptyState";
import { ScreenHeader } from "./ScreenHeader";

export function BlockedScreen({ view }: { view: BlockedView }) {
  const hasAnything = view.scheduling_halted || view.exhausted_providers.length > 0 || view.tasks.length > 0;

  if (!hasAnything) {
    return (
      <>
        <ScreenHeader
          title="Blocked"
          subtitle="What cannot start, and what is standing in its way"
        />
        <EmptyState
          title="Nothing is blocked"
          description="The scheduler is running, no providers are exhausted, and no tasks are waiting on dependencies or file conflicts."
          linkText="View tasks"
          linkTo="/tasks"
        />
      </>
    );
  }

  return (
    <>
      <ScreenHeader
        title="Blocked"
        subtitle="What cannot start, and what is standing in its way"
      />

      {/* ── Global scheduling ────────────────────────────────────────── */}
      {view.scheduling_halted && (
        <StatusBanner>
          <strong>Scheduling halted</strong> — {view.halt_reason ?? "unknown reason"}.
          Nothing new starts until a run succeeds or an operator clears the breaker.
        </StatusBanner>
      )}

      {/* ── Exhausted providers ──────────────────────────────────────── */}
      {view.exhausted_providers.length > 0 && (
        <StatusBanner variant="warn">
          <strong>Exhausted accounts:</strong> {view.exhausted_providers.join(", ")} —
          capacity is reduced, but the graph is not halted: work moves to another provider rather than stopping.
        </StatusBanner>
      )}

      {/* ── Per-task blocking ────────────────────────────────────────── */}
      <div className="panel">
        <div className="panel-header">
          <h2 className="section-label">Blocked Tasks</h2>
          <span className="section-subtitle">{view.tasks.length} task{view.tasks.length !== 1 ? "s" : ""} cannot run</span>
        </div>
        <table>
          <thead>
            <tr>
              <th>task</th>
              <th>state</th>
              <th>waiting for</th>
              <th>conflicts with</th>
            </tr>
          </thead>
          <tbody>
            {view.tasks.map(({ task, waiting_for, conflicts_with }) => (
              <tr key={task.id}>
                <td>
                  <div className="stack-xs">
                    <TaskRef taskRef={task.ref} />
                    <span className="small muted">{task.title}</span>
                  </div>
                </td>
                <td><StateChip state={task.state} /></td>
                <td className="small">
                  {waiting_for.length > 0 ? (
                    <div className="stack-xs">
                      {waiting_for.map((t) => (
                        <div key={t.id}>
                          <TaskRef taskRef={t.ref} /> · <StateChip state={t.state} />
                        </div>
                      ))}
                    </div>
                  ) : "—"}
                </td>
                <td className="small">
                  {conflicts_with.length > 0 ? (
                    <div className="stack-xs">
                      {conflicts_with.map((t) => (
                        <div key={t.id} className="warn">
                          <TaskRef taskRef={t.ref} /> · <StateChip state={t.state} />
                          <div className="faint small spaced-xs">
                            overlapping file scope — pick which goes first
                          </div>
                        </div>
                      ))}
                    </div>
                  ) : "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
