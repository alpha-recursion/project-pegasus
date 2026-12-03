/**
 * Logs — "Why did the system behave that way, and where did it fail?"
 *
 * This is an observability surface and deliberately not a second control plane.
 * There is no Run, Pause, Approve or Retry anywhere in this file: every
 * lifecycle control lives on Task Detail, where the task's state is in front of
 * the person pressing it. A Logs view that could also act on a task would be a
 * second place lifecycle decisions get made, from a screen whose whole purpose
 * is looking at what already happened.
 *
 * Three rules it follows, all of which are really the same rule:
 *
 * **The backend is authoritative.** Every filter is a query parameter, not a
 * `.filter()` over what happens to be loaded. Filtering a page in the browser
 * means filtering a *page* - a confident subset of the wrong thing - and for a
 * cursor-paged log that is worse than not filtering at all.
 *
 * **React holds no log state that matters.** What is on screen is a cache of an
 * answer the server gave. A refresh, a reconnect or a new tab re-asks and gets
 * the authoritative history back; nothing is reconstructed from memory.
 *
 * **Live means re-asking, not accumulating.** When a run is active the view
 * re-queries the newest page rather than appending socket messages to an array.
 * Appending would drift from the server the moment one message was missed, and
 * the drift would be invisible.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, type LogFacets, type LogQuery, type LogRecord,
  errorText,
} from "../api";
import { EmptyState } from "./EmptyState";
import { TaskRef } from "./TaskRef";
import { when } from "../utils/format";

interface LogsScreenProps {
  project: string | null;
  /** Bumped by the durable event log; a live run refreshes the newest page. */
  revision: number;
}

const LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR"] as const;
const PAGE = 100;

/** Newest-first, and severity is the only thing that gets a colour. */
function toneFor(level: string): string {
  switch (level) {
    case "CRITICAL":
    case "ERROR":
      return "bad";
    case "WARNING":
      return "warn";
    case "DEBUG":
      return "quiet";
    default:
      return "ok";
  }
}

export function LogsScreen({ project, revision }: LogsScreenProps) {
  // The filters live in the URL, so a filtered view is a link. "View logs for
  // this run" on Task Detail is just a link to this route with `run` set -
  // there is no cross-screen state to keep in sync, and a person can share what
  // they are looking at.
  const [params, setParams] = useSearchParams();

  const [logs, setLogs] = useState<LogRecord[]>([]);
  const [cursor, setCursor] = useState<number | null>(null);
  const [facets, setFacets] = useState<LogFacets | null>(null);
  const [selected, setSelected] = useState<LogRecord | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [live, setLive] = useState(true);

  const query = useMemo<LogQuery>(() => {
    const q: LogQuery = { limit: PAGE };
    if (project) q.project = project;
    for (const key of ["task", "run", "level", "component", "event", "agent", "search"] as const) {
      const value = params.get(key);
      if (value) (q as Record<string, unknown>)[key] = key === "run" ? Number(value) : value;
    }
    return q;
  }, [project, params]);

  const setFilter = useCallback(
    (key: string, value: string) => {
      const next = new URLSearchParams(params);
      if (value) next.set(key, value);
      else next.delete(key);
      setParams(next, { replace: true });
    },
    [params, setParams],
  );

  // The newest page, re-asked. Not merged into what is already on screen: the
  // server's answer replaces the local one, which is what keeps a reconnect
  // from leaving a hole nobody can see.
  const load = useCallback(async () => {
    setLoading(true);
    try {
      const page = await api.logs(query);
      setLogs(page.logs);
      setCursor(page.next_cursor);
      setError(null);
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setLoading(false);
    }
  }, [query]);

  const loadMore = useCallback(async () => {
    if (cursor === null) return;
    setLoading(true);
    try {
      const page = await api.logs({ ...query, cursor });
      // Appending is correct *here* and only here: this is explicit paging
      // backwards through history, which cannot race with new records because
      // the cursor is a row id and ids below it never change.
      setLogs((rows) => [...rows, ...page.logs]);
      setCursor(page.next_cursor);
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setLoading(false);
    }
  }, [cursor, query]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    api.logFacets(project ?? undefined).then(setFacets).catch(() => setFacets(null));
  }, [project]);

  // Live updates ride the existing event socket: when the durable log says
  // something happened, this re-asks for the newest page. No second transport,
  // and no authoritative state in the browser.
  const firstRender = useRef(true);
  useEffect(() => {
    if (firstRender.current) {
      firstRender.current = false;
      return;
    }
    if (live) void load();
  }, [revision, live, load]);

  const active = ["task", "run", "level", "component", "event", "agent", "search"].filter((k) =>
    params.get(k),
  );

  return (
    <div className="logs-screen">
      <header className="logs-header">
        <div className="logs-title">
          <h2>Logs</h2>
          <p className="hint">
            Why the system behaved as it did. Task history lives in{" "}
            <strong>Activity</strong>; this is the operational half.
          </p>
        </div>
        <label className="live-toggle" title="Re-ask for the newest page when a run reports activity">
          <input type="checkbox" checked={live} onChange={(e) => setLive(e.target.checked)} />
          live
        </label>
      </header>

      <div className="logs-filters">
        <input
          type="search"
          placeholder="search messages and fields"
          value={params.get("search") ?? ""}
          onChange={(e) => setFilter("search", e.target.value)}
        />
        <select value={params.get("level") ?? ""} onChange={(e) => setFilter("level", e.target.value)}>
          <option value="">any level</option>
          {LEVELS.map((l) => (
            // "and worse", which is what an operator means by a level filter.
            <option key={l} value={l}>{l}+</option>
          ))}
        </select>
        <select
          value={params.get("component") ?? ""}
          onChange={(e) => setFilter("component", e.target.value)}
        >
          <option value="">any component</option>
          {(facets?.components ?? []).map((c) => (
            <option key={c} value={c}>{c}</option>
          ))}
        </select>
        <select value={params.get("event") ?? ""} onChange={(e) => setFilter("event", e.target.value)}>
          <option value="">any event</option>
          {(facets?.events ?? []).map((e) => (
            <option key={e} value={e}>{e}</option>
          ))}
        </select>
        <input
          type="text"
          placeholder="task (T-001)"
          value={params.get("task") ?? ""}
          onChange={(e) => setFilter("task", e.target.value)}
        />
        <input
          type="number"
          placeholder="run id"
          value={params.get("run") ?? ""}
          onChange={(e) => setFilter("run", e.target.value)}
        />
        {active.length > 0 && (
          <button className="ghost" onClick={() => setParams(new URLSearchParams(), { replace: true })}>
            clear {active.length} filter{active.length === 1 ? "" : "s"}
          </button>
        )}
      </div>

      {error && <div className="banner bad">{error}</div>}

      {logs.length === 0 && !loading ? (
        <EmptyState
          title="No matching diagnostics"
          description={
            active.length > 0
              ? "Nothing matched these filters. Clear them to see everything recorded."
              : "Nothing has been logged yet. Start a run and its diagnostics appear here."
          }
        />
      ) : (
        <table className="logs-table">
          <thead>
            <tr>
              <th>time</th>
              <th>level</th>
              <th>event</th>
              <th>task</th>
              <th>run</th>
              <th>component</th>
              <th>message</th>
            </tr>
          </thead>
          <tbody>
            {logs.map((row) => (
              <tr
                key={row.id}
                className={`log-row tone-${toneFor(row.level)} ${
                  selected?.id === row.id ? "selected" : ""
                }`}
                onClick={() => setSelected(selected?.id === row.id ? null : row)}
              >
                <td className="mono">{when(row.ts)}</td>
                <td><span className={`level-chip tone-${toneFor(row.level)}`}>{row.level}</span></td>
                <td className="mono">{row.event}</td>
                <td>{row.task_ref ? <TaskRef taskRef={row.task_ref} /> : <span className="dim">—</span>}</td>
                <td className="mono">{row.run_id ?? <span className="dim">—</span>}</td>
                <td className="dim">{row.component}</td>
                <td className="log-message">
                  {row.message}
                  {row.duration_ms != null && (
                    <span className="dim"> · {row.duration_ms}ms</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {cursor !== null && (
        <button className="ghost load-more" disabled={loading} onClick={() => void loadMore()}>
          {loading ? "loading…" : "load older"}
        </button>
      )}

      {selected && <LogDetail record={selected} onClose={() => setSelected(null)} onFilter={setFilter} />}
    </div>
  );
}

/**
 * One record, expanded.
 *
 * The structured fields are the point: an error whose only content is a sentence
 * is a log line, but one carrying `exit_class`, `returncode` and a bounded
 * `stderr_tail` is a diagnosis. The links back to the task and the run are what
 * make correlation two-way - an operator who arrives from Task Detail can get
 * back, and one who starts here can reach the task.
 */
function LogDetail({
  record,
  onClose,
  onFilter,
}: {
  record: LogRecord;
  onClose: () => void;
  onFilter: (key: string, value: string) => void;
}) {
  const fields = Object.entries(record.fields ?? {});
  return (
    <aside className="log-detail">
      <header>
        <span className={`level-chip tone-${toneFor(record.level)}`}>{record.level}</span>
        <strong className="mono">{record.event}</strong>
        <button className="ghost" onClick={onClose}>close</button>
      </header>

      <p className="log-detail-message">{record.message || <span className="dim">no message</span>}</p>

      <dl className="log-detail-meta">
        <dt>time</dt><dd className="mono">{record.ts}</dd>
        <dt>component</dt><dd>{record.component}</dd>
        {record.task_ref && (
          <>
            <dt>task</dt>
            <dd>
              <TaskRef taskRef={record.task_ref} />{" "}
              <button className="link" onClick={() => onFilter("task", record.task_ref!)}>
                filter
              </button>
            </dd>
          </>
        )}
        {record.run_id != null && (
          <>
            <dt>run</dt>
            <dd>
              <span className="mono">#{record.run_id}</span>{" "}
              <button className="link" onClick={() => onFilter("run", String(record.run_id))}>
                see this whole run
              </button>
            </dd>
          </>
        )}
        {record.agent && (<><dt>agent</dt><dd>{record.agent}</dd></>)}
        {record.duration_ms != null && (<><dt>duration</dt><dd>{record.duration_ms}ms</dd></>)}
      </dl>

      {fields.length > 0 && (
        <div className="log-detail-fields">
          <h4>details</h4>
          <table>
            <tbody>
              {fields.map(([key, value]) => (
                <tr key={key}>
                  <th className="mono">{key}</th>
                  <td className="mono wrap">
                    {typeof value === "object" ? JSON.stringify(value, null, 2) : String(value)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </aside>
  );
}
