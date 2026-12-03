/**
 * Work — the default screen, and the answer to "what am I working on?".
 *
 * This is where a person lands. It used to be Overview, which led with provider
 * capacity, the integration branch, the baseline and a full-width breaker
 * banner - orchestration infrastructure, which is what an operator debugging
 * Pegasus needs and not what somebody with work to do needs. Those panels still
 * exist, in Settings. What leads here is the composer and the work itself.
 *
 * A filterable list with the filter kept in the URL, so a view is shareable and
 * the back button behaves. Readable at four tasks, usable at four hundred.
 *
 * Filters are grouped by *tone*, not by state. There are twenty-three states and
 * a person asks five questions, so the chips answer the questions and the row
 * still carries the exact state. `?state=` deep links from elsewhere keep
 * working and take precedence, because they were already shareable and breaking
 * them to tidy the URL scheme would be a regression nobody asked for.
 *
 * Two things this screen is careful about:
 *
 * Paused work reads as *deliberate*. It is grouped and coloured apart from
 * failure, and it carries its own action inline, because a paused task is the one
 * kind of stopped work where the user already knows what they want to do next.
 *
 * The row action comes from the shared lifecycle registry, not from anything this
 * file knows about the lifecycle. A row can start, resume or continue a task; it
 * cannot decide what happens next, and it re-reads like every other surface.
 */

import { useMemo, useState } from "react";
import { useSearchParams, Link } from "react-router-dom";
import type { NavigateFunction } from "react-router-dom";
import { api, type Overview, type Task,
  errorText,
} from "../api";
import { StateChip } from "./StateChip";
import { TaskRef } from "./TaskRef";
import { StatusBanner } from "./StatusBanner";
import { StatusStrip } from "./StatusStrip";
import { ScreenHeader } from "./ScreenHeader";
import { WorkComposer } from "./WorkComposer";
import { TaskActions } from "./TaskActions";
import { EmptyState } from "./EmptyState";
import { presentation, type StateTone } from "../lifecycle";
import { ago } from "../utils/format";
import { Icon } from "./Icon";

/** The five questions people actually ask, in the order they ask them. */
const TONE_FILTERS: { id: string; label: string; tones: StateTone[] }[] = [
  { id: "running", label: "Running", tones: ["active"] },
  { id: "attention", label: "Needs attention", tones: ["attention"] },
  // Settled badly and stopped-by-circumstance both read as "went wrong" to
  // somebody scanning a filter, though the lifecycle keeps them apart because
  // only one is resumable. That distinction survives in the row's own chip.
  { id: "failed", label: "Failed", tones: ["failed", "resumable"] },
  { id: "paused", label: "Paused", tones: ["paused"] },
  { id: "completed", label: "Completed", tones: ["done"] },
];

interface TasksScreenProps {
  tasks: Task[];
  navigate: NavigateFunction;
  project?: string | null;
  overview?: Overview | null;
  onReconcile: () => void | Promise<void>;
}

export function TasksScreen({
  tasks,
  navigate,
  project,
  overview,
  onReconcile,
}: TasksScreenProps) {
  const [searchParams, setSearchParams] = useSearchParams();
  const stateFilter = searchParams.get("state");
  const toneFilter = searchParams.get("filter");
  const query = searchParams.get("q") ?? "";

  const setQuery = (next: string) => {
    const params = new URLSearchParams(searchParams);
    if (next) params.set("q", next);
    else params.delete("q");
    setSearchParams(params, { replace: true });
  };
  const [schedulingBusy, setSchedulingBusy] = useState(false);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const activeTones = useMemo(
    () => TONE_FILTERS.find((f) => f.id === toneFilter)?.tones ?? null,
    [toneFilter],
  );

  /**
   * The list, narrowed.
   *
   * Search is in the URL beside the filters rather than in local state, for the
   * reason the filters are: a view somebody wants to show a colleague should
   * survive being copied out of the address bar, and the back button should
   * undo a search the way it undoes a filter.
   *
   * It matches the reference and the title, which is what people actually type.
   * Matching the objective as well sounds more helpful and is not: an objective
   * is a paragraph, so nearly every task matches nearly every word, and a
   * filter that matches everything is the same as no filter.
   */
  const filtered = useMemo(() => {
    let rows = tasks;
    // An exact state deep link wins: it is more specific than a tone group, and
    // it is the link Overview and the graph have always handed out.
    if (stateFilter) {
      rows = rows.filter((t) => t.state === stateFilter);
    } else if (activeTones) {
      rows = rows.filter((t) => activeTones.includes(presentation(t.state).tone));
    }
    const needle = query.trim().toLowerCase();
    if (needle) {
      rows = rows.filter(
        (t) =>
          t.ref.toLowerCase().includes(needle) ||
          t.title.toLowerCase().includes(needle),
      );
    }
    return rows;
  }, [tasks, stateFilter, activeTones, query]);

  const toneCounts = useMemo(() => {
    const counts = new Map<StateTone, number>();
    for (const task of tasks) {
      const tone = presentation(task.state).tone;
      counts.set(tone, (counts.get(tone) ?? 0) + 1);
    }
    return counts;
  }, [tasks]);

  const readyCount = useMemo(() => tasks.filter((t) => t.state === "READY").length, [tasks]);
  const pausedTasks = useMemo(() => tasks.filter((t) => t.state === "PAUSED"), [tasks]);

  const handleRunSchedule = async () => {
    if (!project) return;
    setSchedulingBusy(true);
    setStatusMessage(null);
    try {
      const res = await api.runSchedule(project);
      setStatusMessage(
        res.slots?.length
          ? `Started ${res.slots.length} task${res.slots.length === 1 ? "" : "s"}: ${res.slots
              .map((s) => s.task)
              .join(", ")}`
          : res.message ?? "Nothing was ready to start.",
      );
    } catch (exc) {
      setStatusMessage(errorText(exc));
    } finally {
      setSchedulingBusy(false);
      await onReconcile();
    }
  };

  return (
    <>
      <ScreenHeader
        title="Tasks"
        subtitle="Work the orchestrator runs on its own, in its own branch"
      />
      <StatusStrip overview={overview ?? null} />
      <WorkComposer project={project ?? null} />

      {statusMessage && <StatusBanner variant="info">{statusMessage}</StatusBanner>}

      {/* ── Paused work, surfaced before the table ─────────────────────── */}
      {pausedTasks.length > 0 && !stateFilter && (
        <section className="paused-strip" aria-label="Paused work">
          <div className="paused-strip-head">
            <h2 className="section-label">Paused by you</h2>
            <span className="section-subtitle">
              stopped on purpose · the work is saved and ready to pick up
            </span>
          </div>
          <div className="paused-strip-items">
            {pausedTasks.map((task) => (
              <article key={task.id} className="paused-card">
                <button
                  type="button"
                  className="paused-card-open"
                  onClick={() => navigate(`/tasks/${task.ref}`)}
                >
                  <span className="mono faint">{task.ref}</span>
                  <span className="paused-card-title">{task.title}</span>
                </button>
                <div className="paused-card-meta">
                  <StateChip state={task.state} />
                  <span className="small muted">
                    attempt {task.attempt_count} · paused {ago(task.updated_at)}
                  </span>
                </div>
                <TaskActions
                  project={project ?? null}
                  taskRef={task.ref}
                  state={task.state}
                  onReconcile={onReconcile}
                  compact
                />
              </article>
            ))}
          </div>
        </section>
      )}

      {/* ── Filters and the actions that create or start work ──────────── */}
      <div className="work-toolbar">
        <div className="work-search">
          <Icon name="search" size="sm" />
          <input
            type="search"
            value={query}
            placeholder="Find by reference or title"
            aria-label="Search tasks"
            onChange={(event) => setQuery(event.target.value)}
          />
          {query && (
            <button
              type="button"
              className="work-search-clear"
              aria-label="Clear search"
              onClick={() => setQuery("")}
            >
              <Icon name="close" size="xs" />
            </button>
          )}
        </div>
        <div className="work-filters" role="group" aria-label="Filter work">
          <button
            type="button"
            className={`filter-chip ${!stateFilter && !toneFilter ? "on" : ""}`}
            aria-pressed={!stateFilter && !toneFilter}
            onClick={() => setSearchParams({})}
          >
            All <span className="filter-count">{tasks.length}</span>
          </button>

          {TONE_FILTERS.map((option) => {
            const count = option.tones.reduce(
              (sum, tone) => sum + (toneCounts.get(tone) ?? 0),
              0,
            );
            if (count === 0) return null;
            const on = !stateFilter && toneFilter === option.id;
            return (
              <button
                key={option.id}
                type="button"
                className={`filter-chip tone-${option.tones[0]} ${on ? "on" : ""}`}
                aria-pressed={on}
                onClick={() => setSearchParams({ filter: option.id })}
              >
                {option.label} <span className="filter-count">{count}</span>
              </button>
            );
          })}

          {/* An exact-state deep link is shown as its own chip so the view names
              what it is filtered to, and offers the way back out. */}
          {stateFilter && (
            <button
              type="button"
              className={`filter-chip tone-${presentation(stateFilter).tone} on`}
              aria-pressed="true"
              onClick={() => setSearchParams({})}
              title={`${stateFilter} — click to clear`}
            >
              {presentation(stateFilter).label}
              <span className="filter-count">{filtered.length}</span>
              <span aria-hidden="true" className="filter-chip-clear">
                <Icon name="close" size="xs" />
              </span>
            </button>
          )}
        </div>

        <div className="work-actions">
          {readyCount > 0 && (
            <button
              type="button"
              className="act act-positive"
              onClick={handleRunSchedule}
              disabled={schedulingBusy}
              aria-busy={schedulingBusy}
            >
              {schedulingBusy && <span className="act-spinner" aria-hidden="true" />}
              {schedulingBusy ? "Starting…" : `Start queued work (${readyCount})`}
            </button>
          )}
          <Link to="/tasks/new" className="act act-primary">
            New task
          </Link>
        </div>
      </div>

      {/* ── The list ──────────────────────────────────────────────────── */}
      {/* Column headings above nothing are chrome describing data that is not
          there - the empty state says it better on its own. */}
      <div className="panel">
        {filtered.length === 0 ? (
          /* "No work yet" is only true when there is no work. A project with
             nine tasks and a search that matches none of them is a different
             statement, and telling somebody their project is empty because
             they typed a typo is the same class of error as drawing a load as
             an empty list. */
          query.trim() ? (
            <EmptyState
              title={`Nothing matches “${query.trim()}”`}
              description={`${tasks.length} task${tasks.length === 1 ? "" : "s"} in this project, none with that reference or title.`}
              linkText="Clear the search"
              linkTo="/tasks"
            />
          ) : (
            <EmptyState
              title={
                stateFilter
                  ? `Nothing is ${presentation(stateFilter).label.toLowerCase()}`
                  : "No work yet"
              }
              description={
                stateFilter
                  ? undefined
                  : "Describe what you want done and let the planner break it into tasks."
              }
              linkText={stateFilter ? "Show everything" : "New task"}
              linkTo={stateFilter ? "/tasks" : "/tasks/new"}
            />
          )
        ) : (
        <table className="work-table">
          <thead>
            <tr>
              <th>ref</th>
              <th>state</th>
              <th>title</th>
              <th>attempts</th>
              <th>updated</th>
              <th aria-label="action" />
            </tr>
          </thead>
          <tbody>
            {filtered.map((task) => (
              <tr
                key={task.id}
                className={`clickable tone-row-${presentation(task.state).tone}`}
                onClick={() => navigate(`/tasks/${task.ref}`)}
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === "Enter") navigate(`/tasks/${task.ref}`);
                }}
                role="link"
              >
                <td>
                  <TaskRef taskRef={task.ref} />
                </td>
                <td>
                  <StateChip state={task.state} />
                </td>
                <td title={task.title}>{task.title}</td>
                <td className="small mono">{task.attempt_count}</td>
                <td className="small muted">{ago(task.updated_at)}</td>
                <td onClick={(e) => e.stopPropagation()}>
                  <TaskActions
                    project={project ?? null}
                    taskRef={task.ref}
                    state={task.state}
                    onReconcile={onReconcile}
                    compact
                  />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        )}
      </div>
    </>
  );
}

