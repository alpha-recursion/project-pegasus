import { useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { ListChecks, ListPlus, SearchX } from "lucide-react";
import { Page } from "../../components/ui/Page";
import { PageHeader } from "../../components/ui/Layout";
import { Button } from "../../components/ui/Button";
import { Checkbox, SearchInput } from "../../components/ui/Form";
import { DataTable, FilterGroup, FilterPanel } from "../../components/ui/DataTable";
import { EmptyState, ErrorState, SkeletonRows } from "../../components/ui/Feedback";
import { RiskBadge, StateBadge } from "../../components/ui/Badge";
import { taskHref } from "../../components/domain/TaskBits";
import { CreateTaskDrawer } from "./CreateTaskDrawer";
import { useProject } from "../../shell/ProjectContext";
import { api } from "../../api/client";
import { useResource } from "../../api/resource";
import { STATE_GROUPS } from "../../lib/states";
import { absoluteTime, relativeTime } from "../../lib/format";
import type { RiskTier, Task } from "../../api/types";

const RISKS: RiskTier[] = ["LOW", "MEDIUM", "HIGH"];

export default function TasksScreen() {
  const { project } = useProject();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const tasks = useResource(`p:${project}:tasks:all`, () => api.tasks(project));
  const [q, setQ] = useState("");

  const groups = (params.get("group") ?? "").split(",").filter(Boolean);
  const risks = (params.get("risk") ?? "").split(",").filter(Boolean) as RiskTier[];
  const creating = params.get("new") === "1";

  const setList = (key: string, values: string[]) => {
    const next = new URLSearchParams(params);
    if (values.length) next.set(key, values.join(","));
    else next.delete(key);
    setParams(next, { replace: true });
  };

  const counts = useMemo(() => {
    const out: Record<string, number> = {};
    for (const g of STATE_GROUPS) out[g.key] = (tasks.data ?? []).filter((t) => g.states.includes(t.state)).length;
    for (const r of RISKS) out[r] = (tasks.data ?? []).filter((t) => t.risk_tier === r).length;
    return out;
  }, [tasks.data]);

  const rows = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const allowed = groups.length ? STATE_GROUPS.filter((g) => groups.includes(g.key)).flatMap((g) => g.states) : null;
    return (tasks.data ?? [])
      .filter((t) => !allowed || allowed.includes(t.state))
      .filter((t) => !risks.length || risks.includes(t.risk_tier))
      .filter((t) => !needle || `${t.ref} ${t.title} ${t.objective}`.toLowerCase().includes(needle))
      .sort((a, b) => b.updated_at.localeCompare(a.updated_at));
  }, [tasks.data, q, groups, risks]);

  const filtered = groups.length > 0 || risks.length > 0 || q.trim() !== "";

  return (
    <Page>
      <PageHeader
        icon={ListChecks}
        title="Tasks"
        description="Scoped work items. Each run happens in its own worktree and completes only when the checks pass."
        actions={
          <Button variant="primary" icon={ListPlus} onClick={() => setList("new", ["1"])}>
            New task
          </Button>
        }
      />

      <div className="split-filters">
        <FilterPanel active={groups.length + risks.length}>
          <FilterGroup
            title="Status"
            action={
              groups.length ? (
                <button type="button" className="link-btn" onClick={() => setList("group", [])}>
                  Clear
                </button>
              ) : null
            }
          >
            {STATE_GROUPS.map((g) => (
              <Checkbox
                key={g.key}
                checked={groups.includes(g.key)}
                onChange={(v) => setList("group", v ? [...groups, g.key] : groups.filter((x) => x !== g.key))}
                label={g.label}
                count={counts[g.key]}
              />
            ))}
          </FilterGroup>
          <FilterGroup title="Risk">
            {RISKS.map((r) => (
              <Checkbox
                key={r}
                checked={risks.includes(r)}
                onChange={(v) => setList("risk", v ? [...risks, r] : risks.filter((x) => x !== r))}
                label={<RiskBadge risk={r} />}
                count={counts[r]}
              />
            ))}
          </FilterGroup>
        </FilterPanel>

        <div className="grow">
          <div className="toolbar">
            <SearchInput value={q} onChange={setQ} placeholder="Search tasks by title, ref or objective" />
            <span className="muted">{tasks.data ? `${rows.length} of ${tasks.data.length}` : ""}</span>
          </div>
          {tasks.error ? (
            <div className="card">
              <ErrorState error={tasks.error} onRetry={tasks.reload} />
            </div>
          ) : !tasks.data ? (
            <div className="table-wrap">
              <SkeletonRows rows={8} cols={4} />
            </div>
          ) : tasks.data.length === 0 ? (
            <div className="card">
              <EmptyState
                icon={ListChecks}
                title="No tasks yet"
                action={
                  <Button variant="primary" icon={ListPlus} onClick={() => setList("new", ["1"])}>
                    Create the first task
                  </Button>
                }
              >
                Tasks also arrive from chat, when a model delegates work with spawn_task.
              </EmptyState>
            </div>
          ) : (
            <DataTable<Task>
              rows={rows}
              rowKey={(t) => t.id}
              onRowClick={(t) => navigate(taskHref(project, t.ref))}
              empty={
                <div className="card">
                  <EmptyState
                    icon={SearchX}
                    title="No tasks match"
                    action={
                      filtered ? (
                        <Button
                          onClick={() => {
                            setQ("");
                            setParams(new URLSearchParams(), { replace: true });
                          }}
                        >
                          Clear filters
                        </Button>
                      ) : null
                    }
                  />
                </div>
              }
              columns={[
                {
                  key: "task",
                  header: "Task",
                  primary: true,
                  render: (t) => (
                    <div className="task-cell">
                      <div className="cell-title">{t.title}</div>
                      <div className="cell-sub row">
                        <span className="cell-ref">{t.ref}</span>
                        {t.attempt_count > 0 && <span>· {t.attempt_count} {t.attempt_count === 1 ? "attempt" : "attempts"}</span>}
                      </div>
                    </div>
                  ),
                },
                { key: "state", header: "Status", width: 170, render: (t) => <StateBadge state={t.state} stop={t.stop_requested} /> },
                { key: "risk", header: "Risk", width: 140, hideBelow: "md", render: (t) => <RiskBadge risk={t.risk_tier} /> },
                {
                  key: "updated",
                  header: "Updated",
                  width: 130,
                  hideBelow: "lg",
                  render: (t) => (
                    <span className="muted nowrap" title={absoluteTime(t.updated_at)}>
                      {relativeTime(t.updated_at)}
                    </span>
                  ),
                },
              ]}
            />
          )}
        </div>
      </div>
      <CreateTaskDrawer project={project} open={creating} onClose={() => setList("new", [])} />
    </Page>
  );
}
