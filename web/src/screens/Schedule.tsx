import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { CalendarClock, Play, ShieldAlert, RotateCcw, Hourglass, GitMerge, Bot, Info, CheckCircle2 } from "lucide-react";
import { Page } from "../components/ui/Page";
import { PageHeader, Card, Section } from "../components/ui/Layout";
import { Button } from "../components/ui/Button";
import { Chip, StateBadge } from "../components/ui/Badge";
import { Banner, EmptyState, ErrorState, Meter, SkeletonRows } from "../components/ui/Feedback";
import { ConfirmDialog } from "../components/ui/Dialog";
import { DataTable } from "../components/ui/DataTable";
import { TaskLink, taskHref } from "../components/domain/TaskBits";
import { useToast } from "../components/ui/Toast";
import { useProject } from "../shell/ProjectContext";
import { api } from "../api/client";
import { invalidate, useResource } from "../api/resource";
import { compact, money, relativeTime, pluralize } from "../lib/format";
import type { Task } from "../api/types";

export default function Schedule() {
  const { project, overview } = useProject();
  const schedule = useResource(`p:${project}:schedule`, () => api.schedule(project), { interval: 15000 });
  const blocked = useResource(`p:${project}:blocked`, () => api.blocked(project));
  const tasks = useResource(`p:${project}:tasks:all`, () => api.tasks(project));
  const [running, setRunning] = useState(false);
  const [resetting, setResetting] = useState(false);
  const toast = useToast();
  const byRef = useMemo(() => new Map((tasks.data ?? []).map((t) => [t.ref, t])), [tasks.data]);
  const budget = overview?.budget;
  const s = schedule.data;

  const runFrontier = async () => {
    setRunning(true);
    try {
      const r = await api.runSchedule(project);
      if (!r.slots.length && !r.refused?.length) toast.info("Nothing to start", r.message ?? "No task is ready on the frontier.");
      else {
        toast.success(`Started ${pluralize(r.slots.length, "task")}`, r.slots.map((x) => `${x.task} on ${x.agent}`).join(", ") || undefined);
        if (r.refused?.length) toast.error(`${pluralize(r.refused.length, "task")} refused to start`, r.refused.map((x) => `${x.task}: ${x.reason}`).join("; "));
      }
      invalidate(`p:${project}:`);
    } catch (e) {
      toast.error("Couldn't run the schedule", e);
    } finally {
      setRunning(false);
    }
  };

  const nameTask = (ref: string) => {
    const t = byRef.get(ref);
    return t ? <TaskLink project={project} task={t} /> : <Link to={taskHref(project, ref)} className="mono">{ref}</Link>;
  };

  return (
    <Page>
      <PageHeader
        icon={CalendarClock}
        title="Schedule"
        description="What can safely run right now, and why everything else is waiting. Only ready tasks ever start."
        actions={
          <Button
            variant="primary"
            icon={Play}
            loading={running}
            disabled={!s || s.halted || s.slots.length === 0}
            title={s?.halted ? "Scheduling is halted" : s && !s.slots.length ? "Nothing is ready on the frontier" : undefined}
            onClick={runFrontier}
          >
            {s && s.slots.length ? `Start ${pluralize(s.slots.length, "task")}` : "Start frontier"}
          </Button>
        }
      />

      <div className="schedule-top">
        <Card title="Failure breaker" icon={ShieldAlert}>
          {!budget ? (
            <SkeletonRows rows={2} cols={2} />
          ) : (
            <div className="stack">
              <div className="breaker-row">
                <div>
                  <div className="stat-value tabular">
                    {budget.consecutive_failures}
                    <span className="stat-of"> / {budget.threshold}</span>
                  </div>
                  <div className="stat-sub">consecutive systemic failures</div>
                </div>
                {budget.scheduling_halted ? <Chip tone="danger">Halted</Chip> : <Chip tone="success" icon={CheckCircle2}>Scheduling live</Chip>}
              </div>
              <Meter value={budget.consecutive_failures} max={budget.threshold} label="Failure streak" />
              {budget.halt_reason && <p className="danger-text">{budget.halt_reason}</p>}
              <p className="field-help">
                Quota exhaustion and deliberate stops don't count. {budget.breaker_reset_at ? `Last reset ${relativeTime(budget.breaker_reset_at)}.` : ""}
              </p>
              {(budget.scheduling_halted || budget.consecutive_failures > 0) && (
                <Button icon={RotateCcw} onClick={() => setResetting(true)}>
                  Reset breaker
                </Button>
              )}
            </div>
          )}
        </Card>

        <Card title="Provider capacity" icon={Bot}>
          {!budget ? (
            <SkeletonRows rows={2} cols={3} />
          ) : budget.providers.length === 0 ? (
            <p className="muted">No provider accounts yet. They're created when you register an agent.</p>
          ) : (
            <ul className="capacity-list">
              {budget.providers.map((p) => (
                <li key={p.name}>
                  <div className="row">
                    <span className="mono grow truncate">{p.name}</span>
                    {p.exhausted ? <Chip tone="warn">Budget reached</Chip> : <Chip tone="plain">{p.max_concurrent} at a time</Chip>}
                  </div>
                  <Meter value={p.tokens_today} max={p.daily_token_budget} label={`${p.name} tokens today`} />
                  <div className="cell-sub">
                    {compact(p.tokens_today)}
                    {p.daily_token_budget ? ` of ${compact(p.daily_token_budget)}` : ""} tokens · {money(p.cost_today)}
                    {p.daily_cost_budget ? ` of ${money(p.daily_cost_budget)}` : ""} today
                  </div>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>

      {s?.halted && (
        <Banner tone="danger">
          <strong>Nothing will start until the breaker is reset.</strong> {s.halt_reason}
        </Banner>
      )}

      <Section icon={Play} title="Frontier" description="Ready tasks that can start together without sharing files or an overloaded account.">
        {schedule.error ? (
          <div className="card"><ErrorState error={schedule.error} onRetry={schedule.reload} /></div>
        ) : !s ? (
          <div className="table-wrap"><SkeletonRows rows={3} cols={3} /></div>
        ) : s.slots.length === 0 ? (
          <div className="card">
            <EmptyState icon={Hourglass} title="Nothing can start right now" compact>
              {s.skipped.length ? "Every ready task is waiting for a reason listed below." : "No task is ready. Create one, or promote proposed ones from the CLI."}
            </EmptyState>
          </div>
        ) : (
          <DataTable
            rows={s.slots}
            rowKey={(x) => x.task}
            columns={[
              { key: "task", header: "Task", primary: true, render: (x) => nameTask(x.task) },
              { key: "agent", header: "Agent", width: 160, render: (x) => <Chip icon={Bot}>{x.agent}</Chip> },
              { key: "why", header: "Why this agent", hideBelow: "md", render: (x) => <span className="muted">{x.reason}</span> },
            ]}
          />
        )}
        {s?.notes && s.notes.length > 0 && (
          <ul className="notes">
            {s.notes.map((n, i) => (
              <li key={i}><Info size={14} aria-hidden /> {n}</li>
            ))}
          </ul>
        )}
      </Section>

      <Section icon={Hourglass} title="Deferred" description="Tasks the scheduler considered and did not start, each with its reason.">
        {!s ? (
          <div className="table-wrap"><SkeletonRows rows={3} cols={2} /></div>
        ) : s.skipped.length === 0 ? (
          <p className="muted">Nothing was deferred.</p>
        ) : (
          <DataTable
            rows={s.skipped}
            rowKey={(x) => x.task}
            columns={[
              { key: "task", header: "Task", primary: true, render: (x) => nameTask(x.task) },
              { key: "why", header: "Reason", render: (x) => <span className="muted">{x.reason}</span> },
            ]}
          />
        )}
      </Section>

      <Section icon={GitMerge} title="Blocked" description="Waiting on dependencies or colliding with another task's files.">
        {blocked.error ? (
          <div className="card"><ErrorState error={blocked.error} onRetry={blocked.reload} /></div>
        ) : !blocked.data ? (
          <div className="table-wrap"><SkeletonRows rows={3} cols={3} /></div>
        ) : blocked.data.tasks.length === 0 ? (
          <p className="muted">Nothing is blocked.</p>
        ) : (
          <DataTable
            rows={blocked.data.tasks}
            rowKey={(x) => x.task.id}
            columns={[
              { key: "task", header: "Task", primary: true, render: (x) => <TaskLink project={project} task={x.task} /> },
              { key: "wait", header: "Waiting for", render: (x) => <TaskList project={project} tasks={x.waiting_for} /> },
              { key: "conf", header: "Conflicts with", hideBelow: "md", render: (x) => <TaskList project={project} tasks={x.conflicts_with} /> },
            ]}
          />
        )}
      </Section>

      <ConfirmDialog
        open={resetting}
        onClose={() => setResetting(false)}
        title="Reset the failure breaker?"
        confirmLabel="Reset breaker"
        onConfirm={async () => {
          try {
            await api.resetBreaker(project);
            toast.success("Breaker reset", "The streak restarts from zero; the threshold is unchanged.");
            invalidate(`p:${project}:`);
          } catch (e) {
            toast.error("Couldn't reset the breaker", e);
          }
        }}
      >
        This acknowledges the failures and lets scheduling resume. No run is deleted or relabelled, and the threshold stays the same, so the breaker will trip again
        if the underlying fault is still there.
      </ConfirmDialog>
    </Page>
  );
}

function TaskList({ project, tasks }: { project: string; tasks: Task[] }) {
  if (!tasks.length) return <span className="faint">—</span>;
  return (
    <div className="row-wrap">
      {tasks.map((t) => (
        <Link key={t.id} to={taskHref(project, t.ref)} title={t.title}>
          <span className="dep-chip">
            <span className="mono">{t.ref}</span>
            <StateBadge state={t.state} />
          </span>
        </Link>
      ))}
    </div>
  );
}
