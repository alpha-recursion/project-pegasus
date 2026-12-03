import { useMemo, useState } from "react";
import { Activity, GitCommitHorizontal, GitBranch } from "lucide-react";
import { Page } from "../components/ui/Page";
import { PageHeader, Card } from "../components/ui/Layout";
import { EmptyState, ErrorState, SkeletonRows } from "../components/ui/Feedback";
import { SearchInput, Select } from "../components/ui/Form";
import { Code } from "../components/ui/CodeBlock";
import { Timeline, TimelineEvent } from "../components/domain/Timeline";
import { taskHref } from "../components/domain/TaskBits";
import { useProject } from "../shell/ProjectContext";
import { api } from "../api/client";
import { useResource } from "../api/resource";
import { absoluteTime, dayLabel, relativeTime } from "../lib/format";

const KINDS: { value: string; label: string; kinds: string[] | null }[] = [
  { value: "", label: "All events", kinds: null },
  { value: "files", label: "File edits", kinds: ["FILE_EDITED", "FILE_READ"] },
  { value: "commands", label: "Commands and checks", kinds: ["COMMAND_RUN", "TEST_RUN"] },
  { value: "decisions", label: "Decisions", kinds: ["DECISION"] },
  { value: "problems", label: "Denials and blockers", kinds: ["SCOPE_DENIED", "BLOCKER", "BUDGET_WARNING", "BUDGET_EXCEEDED"] },
  { value: "runs", label: "Runs and checkpoints", kinds: ["RUN_STARTED", "RUN_ENDED", "CHECKPOINT_WRITTEN", "TASK_PAUSED", "TASK_RESUMED"] },
  { value: "commits", label: "Commits", kinds: ["COMMIT"] },
];

const NOISE = new Set(["HEARTBEAT", "TOKEN_USAGE"]);

export default function ActivityScreen() {
  const { project } = useProject();
  const activity = useResource(`p:${project}:activity`, () => api.activity(project, 200));
  const [kind, setKind] = useState("");
  const [q, setQ] = useState("");

  const groups = useMemo(() => {
    const filter = KINDS.find((k) => k.value === kind)?.kinds;
    const needle = q.trim().toLowerCase();
    const rows = (activity.data?.events ?? [])
      .filter((e) => !NOISE.has(e.event.kind))
      .filter((e) => !filter || filter.includes(e.event.kind))
      .filter((e) => !needle || `${e.task_ref} ${JSON.stringify(e.event.payload)}`.toLowerCase().includes(needle))
      .sort((a, b) => b.event.id - a.event.id);
    const out: { day: string; items: typeof rows }[] = [];
    for (const r of rows) {
      const day = dayLabel(r.event.ts);
      if (!out.length || out[out.length - 1].day !== day) out.push({ day, items: [] });
      out[out.length - 1].items.push(r);
    }
    return out;
  }, [activity.data, kind, q]);

  return (
    <Page>
      <PageHeader icon={Activity} title="Activity" description="What agents tried and decided, next to what actually landed in Git." />
      <div className="two-col activity-cols">
        <div>
          <div className="toolbar">
            <SearchInput value={q} onChange={setQ} placeholder="Filter by task, path or command" />
            <div className="toolbar-select">
              <Select value={kind} onChange={(e) => setKind(e.target.value)} aria-label="Event type">
                {KINDS.map((k) => <option key={k.value} value={k.value}>{k.label}</option>)}
              </Select>
            </div>
          </div>
          {activity.error ? (
            <div className="card"><ErrorState error={activity.error} onRetry={activity.reload} /></div>
          ) : !activity.data ? (
            <div className="card"><SkeletonRows rows={8} cols={2} /></div>
          ) : groups.length === 0 ? (
            <div className="card">
              <EmptyState icon={Activity} title={q || kind ? "No events match" : "No activity yet"}>
                Run events appear here as agents work: edits, commands, checks, decisions and denials.
              </EmptyState>
            </div>
          ) : (
            <div className="stack-lg">
              {groups.map((g) => (
                <Card key={g.day} padded={false} title={g.day}>
                  <Timeline>
                    {g.items.map((e) => (
                      <TimelineEvent
                        key={e.event.id}
                        kind={e.event.kind}
                        payload={e.event.payload}
                        ts={e.event.ts}
                        taskRef={e.task_ref}
                        taskHref={taskHref(project, e.task_ref)}
                        meta={<span className="faint">attempt {e.attempt}</span>}
                      />
                    ))}
                  </Timeline>
                </Card>
              ))}
            </div>
          )}
        </div>
        <Card
          padded={false}
          title="Recent commits"
          icon={GitCommitHorizontal}
          actions={activity.data?.branch ? <span className="row muted"><GitBranch size={14} aria-hidden /> <Code>{activity.data.branch}</Code></span> : null}
        >
          {!activity.data ? (
            <SkeletonRows rows={5} cols={2} />
          ) : activity.data.commits.length === 0 ? (
            <EmptyState icon={GitCommitHorizontal} title="No commits found" compact />
          ) : (
            <ul className="commit-list">
              {activity.data.commits.map((c) => (
                <li key={c.sha}>
                  <div className="cell-title">{c.subject}</div>
                  <div className="cell-sub row-wrap">
                    <Code title={c.sha}>{c.short_sha}</Code>
                    <span>{c.author_name}</span>
                    <span title={absoluteTime(c.committed_at)}>· {relativeTime(c.committed_at)}</span>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>
    </Page>
  );
}
