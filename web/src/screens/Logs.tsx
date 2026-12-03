import { Fragment, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { ScrollText, ChevronDown, ChevronRight, RotateCw, SearchX } from "lucide-react";
import { Page } from "../components/ui/Page";
import { PageHeader } from "../components/ui/Layout";
import { Button } from "../components/ui/Button";
import { Chip } from "../components/ui/Badge";
import { EmptyState, ErrorState, SkeletonRows, errorText } from "../components/ui/Feedback";
import { Input, SearchInput, Select, Toggle } from "../components/ui/Form";
import { CodeBlock } from "../components/ui/CodeBlock";
import { taskHref } from "../components/domain/TaskBits";
import { useProject } from "../shell/ProjectContext";
import { api } from "../api/client";
import { useResource } from "../api/resource";
import { absoluteTime, clockTime, dayLabel, duration } from "../lib/format";
import type { LogRow } from "../api/types";

const LEVEL_TONE: Record<string, "neutral" | "info" | "warn" | "danger"> = {
  DEBUG: "neutral",
  INFO: "info",
  WARNING: "warn",
  WARN: "warn",
  ERROR: "danger",
  CRITICAL: "danger",
};

/** Read-only: why the system behaved as it did. Paged by row id, newest first. */
export default function Logs() {
  const { project } = useProject();
  const [thisProject, setThisProject] = useState(true);
  const [level, setLevel] = useState("");
  const [component, setComponent] = useState("");
  const [event, setEvent] = useState("");
  const [agent, setAgent] = useState("");
  const [task, setTask] = useState("");
  const [search, setSearch] = useState("");
  const [rows, setRows] = useState<LogRow[] | null>(null);
  const [cursor, setCursor] = useState<number | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(false);
  const [open, setOpen] = useState<Record<number, boolean>>({});
  const facets = useResource(`logfacets:${thisProject ? project : ""}`, () => api.logFacets(thisProject ? project : undefined), { staleMs: 30000 });

  const params = {
    project: thisProject ? project : undefined,
    level: level || undefined,
    component: component || undefined,
    event: event || undefined,
    agent: agent || undefined,
    task: task.trim() || undefined,
    search: search.trim() || undefined,
    limit: 100,
  };
  const paramKey = JSON.stringify(params);

  const load = async (append: boolean) => {
    setLoading(true);
    setError(null);
    try {
      const page = await api.logs({ ...params, cursor: append && cursor ? cursor : undefined });
      setRows((prev) => (append && prev ? [...prev, ...page.logs] : page.logs));
      setCursor(page.next_cursor);
    } catch (e) {
      setError(e);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    const t = window.setTimeout(() => void load(false), 250);
    return () => window.clearTimeout(t);
  }, [paramKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const f = facets.data;
  let lastDay = "";

  return (
    <Page wide>
      <PageHeader
        icon={ScrollText}
        title="Logs"
        description="The system's own diagnostics: retries, refusals, timings. A task's story lives in its Activity tab instead."
        actions={<Button icon={RotateCw} loading={loading} onClick={() => load(false)}>Refresh</Button>}
      />
      <div className="log-filters card">
        <SearchInput value={search} onChange={setSearch} placeholder="Search messages" className="log-search" />
        <Select value={level} onChange={(e) => setLevel(e.target.value)} aria-label="Level">
          <option value="">All levels</option>
          {(f?.levels ?? ["DEBUG", "INFO", "WARNING", "ERROR"]).map((l) => <option key={l} value={l}>{l}</option>)}
        </Select>
        <Select value={component} onChange={(e) => setComponent(e.target.value)} aria-label="Component">
          <option value="">All components</option>
          {(f?.components ?? []).map((c) => <option key={c} value={c}>{c}</option>)}
        </Select>
        <Select value={event} onChange={(e) => setEvent(e.target.value)} aria-label="Event">
          <option value="">All events</option>
          {(f?.events ?? []).map((c) => <option key={c} value={c}>{c}</option>)}
        </Select>
        <Select value={agent} onChange={(e) => setAgent(e.target.value)} aria-label="Agent">
          <option value="">All agents</option>
          {(f?.agents ?? []).map((c) => <option key={c} value={c}>{c}</option>)}
        </Select>
        <Input value={task} onChange={(e) => setTask(e.target.value)} placeholder="Task, e.g. T-004" aria-label="Task" mono />
        <Toggle checked={thisProject} onChange={setThisProject} label="This project only" />
      </div>

      {error && !rows ? (
        <div className="card"><ErrorState error={error} onRetry={() => load(false)} /></div>
      ) : !rows ? (
        <div className="table-wrap"><SkeletonRows rows={10} cols={5} /></div>
      ) : rows.length === 0 ? (
        <div className="card">
          <EmptyState icon={SearchX} title="No log records" compact>
            Nothing matches these filters. Logs are written as runs, turns and hooks happen, and are pruned over time.
          </EmptyState>
        </div>
      ) : (
        <div className="table-wrap log-table-wrap">
          <table className="table table-dense log-table">
            <thead>
              <tr>
                <th style={{ width: 28 }} />
                <th style={{ width: 110 }}>Time</th>
                <th style={{ width: 96 }}>Level</th>
                <th style={{ width: 150 }} className="hide-below-md">Component</th>
                <th style={{ width: 220 }}>Event</th>
                <th>Message</th>
                <th style={{ width: 150 }} className="hide-below-lg">Context</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const day = dayLabel(r.ts);
                const showDay = day !== lastDay;
                lastDay = day;
                const hasFields = r.fields && (typeof r.fields === "string" ? r.fields.length > 2 : Object.keys(r.fields).length > 0);
                return (
                  <Fragment key={r.id}>
                    {showDay && (
                      <tr className="log-day"><td colSpan={7}>{day}</td></tr>
                    )}
                    <tr className={`log-row log-${(r.level || "").toLowerCase()}`} onClick={() => hasFields && setOpen((o) => ({ ...o, [r.id]: !o[r.id] }))}>
                      <td>{hasFields ? open[r.id] ? <ChevronDown size={14} /> : <ChevronRight size={14} /> : null}</td>
                      <td className="mono nowrap" title={absoluteTime(r.ts)}>{clockTime(r.ts)}</td>
                      <td><Chip tone={LEVEL_TONE[r.level?.toUpperCase()] ?? "neutral"}>{r.level}</Chip></td>
                      <td className="hide-below-md muted">{r.component}</td>
                      <td className="mono log-event">{r.event}</td>
                      <td className="log-msg">
                        {r.message}
                        {r.duration_ms !== null && <span className="faint"> · {duration(r.duration_ms / 1000)}</span>}
                      </td>
                      <td className="hide-below-lg">
                        <div className="row-wrap">
                          {r.task_ref && <Link className="mono link-mono" to={taskHref(project, r.task_ref)} onClick={(e) => e.stopPropagation()}>{r.task_ref}</Link>}
                          {r.thread_ref && <span className="mono muted">{r.thread_ref}</span>}
                          {r.agent && <span className="muted">{r.agent}</span>}
                        </div>
                      </td>
                    </tr>
                    {open[r.id] && hasFields && (
                      <tr className="log-fields">
                        <td />
                        <td colSpan={6}>
                          <CodeBlock
                            code={typeof r.fields === "string" ? r.fields : JSON.stringify(r.fields, null, 2)}
                            language="json"
                            compact
                            maxHeight={320}
                          />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
          <div className="log-more">
            {error ? <span className="danger-text">{errorText(error)}</span> : null}
            {cursor ? (
              <Button loading={loading} onClick={() => load(true)}>Load older</Button>
            ) : (
              <span className="muted">That's everything that matches.</span>
            )}
          </div>
        </div>
      )}
    </Page>
  );
}
