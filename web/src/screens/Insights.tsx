import { useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import {
  ArrowLeftRight, CalendarDays, ChartNoAxesColumnIncreasing, Coins, Gauge,
  MessageSquareText, RefreshCw, Sparkles, Timer,
} from "lucide-react";
import { Page } from "../components/ui/Page";
import { Card, PageHeader, Section, StatCard } from "../components/ui/Layout";
import { Button } from "../components/ui/Button";
import { Chip } from "../components/ui/Badge";
import { EmptyState, ErrorState, Meter, SkeletonCards } from "../components/ui/Feedback";
import { DataTable } from "../components/ui/DataTable";
import { Select, SegmentedTabs } from "../components/ui/Form";
import { ProviderMark, providerName } from "../components/domain/ProviderMark";
import { useProject } from "../shell/ProjectContext";
import { api } from "../api/client";
import { invalidate, useResource } from "../api/resource";
import { compact, money, num, relativeTime } from "../lib/format";
import type { ConversationInsights, PlanUsage, PlanWindow } from "../api/types";

const PLAN_PROVIDERS = ["claude_code", "gemini_cli"];
type InsightScope = "project" | "tier";

export default function Insights() {
  const { project, current, projects } = useProject();
  const [scope, setScope] = useState<InsightScope>("project");
  const [days, setDays] = useState(30);
  const allProjects = scope === "tier";
  const key = `p:${project}:insights:${scope}:${days}`;
  const resource = useResource<ConversationInsights>(
    key,
    () => api.insights(project, allProjects, days),
    { interval: 60000 },
  );
  const data = resource.data;
  const tierName = current?.tier === "work" ? "Work" : "Personal";

  return (
    <Page>
      <PageHeader
        icon={ChartNoAxesColumnIncreasing}
        title="Insights"
        description={`Your chat and prompt-coach activity, stored locally in the ${tierName} tier.`}
        actions={
          <label className="insights-period">
            <span>Period</span>
            <Select value={days} onChange={(event) => setDays(Number(event.target.value))} aria-label="Insights period">
              <option value={7}>7 days</option>
              <option value={30}>30 days</option>
              <option value={90}>90 days</option>
            </Select>
          </label>
        }
      />

      <div className="insights-scope">
        <SegmentedTabs
          value={scope}
          onChange={setScope}
          ariaLabel="Insights project scope"
          options={[
            { value: "project", label: "This project" },
            { value: "tier", label: `All ${tierName} projects`, count: projects?.length },
          ]}
          size="sm"
        />
        {data && (
          <span className="field-help">
            {data.project_count === 1 ? data.project_names[0] : `${num(data.project_count)} projects`}
            {" · "}Last {data.days} days
          </span>
        )}
      </div>

      <Section icon={Gauge} title="Plan windows" description="Provider-reported usage for the accounts in this tier.">
        <div className="plan-grid">
          {current
            ? PLAN_PROVIDERS.map((provider) => <PlanCard key={`${current.tier}:${provider}`} provider={provider} tier={current.tier} />)
            : <SkeletonCards count={2} height={180} />}
        </div>
      </Section>

      <Section icon={MessageSquareText} title="Conversation overview">
        {resource.error ? (
          <ErrorState error={resource.error} onRetry={resource.reload} />
        ) : !data ? (
          <SkeletonCards count={4} height={110} />
        ) : (
          <>
            <div className="insights-summary">
              <StatCard
                label="Prompts"
                value={num(data.summary.prompts)}
                sub={`in the last ${data.days} days`}
                icon={MessageSquareText}
              />
              <StatCard
                label="Coach flagged"
                value={data.summary.flagged_share === null ? "—" : `${data.summary.flagged_share}%`}
                sub={`${num(data.summary.flagged_prompts)} of ${num(data.summary.reviewed_prompts)} reviewed prompts`}
                icon={Sparkles}
                tone={data.summary.flagged_prompts > 0 ? "accent" : undefined}
              />
              <StatCard
                label="Average prompt score"
                value={data.summary.average_score === null ? "—" : `${data.summary.average_score}/100`}
                sub={data.summary.reviewed_prompts ? "for sent, reviewed prompts" : "no scored prompts yet"}
                icon={ChartNoAxesColumnIncreasing}
              />
              <StatCard
                label="Chat cost"
                value={money(data.summary.cost)}
                sub={`${compact(data.summary.input_tokens + data.summary.output_tokens)} input + output tokens`}
                icon={Coins}
              />
            </div>
            {data.summary.prompts === 0 && data.summary.reviewed_prompts === 0 && (
              <div className="card insights-empty">
                <EmptyState icon={MessageSquareText} title="No chat activity in this period" compact>
                  Prompt and model trends will appear here as you use Pegasus. Coach questions and prompt text are never shown in Insights.
                </EmptyState>
              </div>
            )}
          </>
        )}
      </Section>

      {data && (
        <>
          <div className="insights-grid">
            <Card title="Prompts per day" icon={CalendarDays}>
              <DailyPrompts data={data} />
            </Card>
            <Card title="Coach outcomes" icon={Sparkles}>
              <CoachOutcomes data={data} />
            </Card>
          </div>

          <Section icon={Coins} title="Cost and tokens by model" description="Chat turns and prompt-coach calls, grouped by the model and provider that recorded them.">
            {data.models.length === 0 ? (
              <div className="card"><EmptyState icon={Coins} title="No model usage yet" compact>Completed and failed assistant turns with recorded usage will appear here.</EmptyState></div>
            ) : (
              <DataTable
                rows={data.models}
                rowKey={(row) => `${row.source}:${row.provider}:${row.model_key}`}
                columns={[
                  {
                    key: "model",
                    header: "Model",
                    primary: true,
                    render: (row) => (
                      <span className="row">
                        <ProviderMark provider={row.provider} size={18} />
                        <span>
                          <strong>{row.model_key}</strong>
                          <span className="cell-sub">{row.source === "coach" ? "Prompt coach · " : ""}{providerName(row.provider)}</span>
                        </span>
                      </span>
                    ),
                  },
                  { key: "turns", header: "Turns / reviews", align: "right", render: (row) => num(row.turns) },
                  { key: "input", header: "Input tokens", align: "right", render: (row) => compact(row.input_tokens) },
                  { key: "output", header: "Output tokens", align: "right", render: (row) => compact(row.output_tokens) },
                  {
                    key: "cost",
                    header: "Cost",
                    align: "right",
                    render: (row) => (
                      <span>
                        {money(row.cost)}
                        {row.cost_unknown_turns > 0 && <span className="cell-sub">{num(row.cost_unknown_turns)} unreported</span>}
                      </span>
                    ),
                  },
                ]}
              />
            )}
          </Section>

          <div className="insights-grid">
            <Card title="Common prompt gaps" icon={Sparkles}>
              <IssueList data={data} />
            </Card>
            <Card title="Model changes by chat" icon={ArrowLeftRight}>
              <ThreadChanges data={data} />
            </Card>
          </div>
        </>
      )}
    </Page>
  );
}

function DailyPrompts({ data }: { data: ConversationInsights }) {
  const maxPrompts = Math.max(1, ...data.daily.map((day) => day.prompts));
  const scoreDays = data.daily.filter((day) => day.average_score !== null);
  const scorePath = makeScorePath(data.daily);
  return (
    <div className="insight-daily">
      {data.summary.prompts === 0 ? (
        <EmptyState icon={CalendarDays} title="No prompts yet" compact>Prompts will appear as daily bars.</EmptyState>
      ) : (
        <>
          <div className="insight-bars" role="img" aria-label={`Daily prompts during the last ${data.days} days`}>
            {data.daily.map((day) => (
              <span
                className="insight-bar"
                key={day.date}
                title={`${day.date}: ${num(day.prompts)} prompts`}
                style={{ height: `${day.prompts ? Math.max(4, day.prompts / maxPrompts * 100) : 1}%` }}
                aria-hidden="true"
              />
            ))}
          </div>
          <div className="insight-chart-axis"><span>{data.start_date}</span><span>{data.end_date}</span></div>
          <div className="insight-score">
            <div className="insight-score-head">
              <span>Average coach score</span>
              <span className="tabular">{data.summary.average_score === null ? "—" : `${data.summary.average_score}/100`}</span>
            </div>
            {scoreDays.length ? (
              <svg className="insight-score-chart" viewBox="0 0 600 120" preserveAspectRatio="none" role="img" aria-label={`Average prompt score on ${scoreDays.length} days`}>
                <path d={scorePath} />
                {data.daily.map((day, index) => {
                  if (day.average_score === null) return null;
                  const x = data.daily.length <= 1 ? 300 : index / (data.daily.length - 1) * 600;
                  const y = 110 - day.average_score / 100 * 100;
                  return <circle key={day.date} cx={x} cy={y} r={3} />;
                })}
              </svg>
            ) : (
              <p className="field-help">Scores appear after the prompt coach reviews a prompt.</p>
            )}
          </div>
          <p className="field-help">Bars show user prompts. The line shows average coach score for sent, reviewed prompts.</p>
        </>
      )}
    </div>
  );
}

function makeScorePath(data: ConversationInsights["daily"]): string {
  const points: string[] = [];
  let path = "";
  data.forEach((day, index) => {
    if (day.average_score === null) {
      if (path) points.push(path);
      path = "";
      return;
    }
    const x = data.length <= 1 ? 300 : index / (data.length - 1) * 600;
    const y = 110 - day.average_score / 100 * 100;
    path += `${path ? " L" : "M"}${x.toFixed(1)} ${y.toFixed(1)}`;
  });
  if (path) points.push(path);
  return points.join(" ");
}

function CoachOutcomes({ data }: { data: ConversationInsights }) {
  const rows = [
    ["Improved and sent", data.outcomes.sent_improved],
    ["Sent as written", data.outcomes.sent_original],
    ["Skipped", data.outcomes.skipped],
    ["Timed out", data.outcomes.timed_out],
  ] as const;
  const total = rows.reduce((sum, [, count]) => sum + count, 0);
  return total ? (
    <div className="insight-outcomes">
      {rows.map(([label, count]) => (
        <div className="insight-outcome" key={label}>
          <span>{label}</span>
          <Chip tone={count ? "plain" : "neutral"}>{num(count)}</Chip>
        </div>
      ))}
      <p className="field-help">Only coach reviews recorded in this period are counted.</p>
    </div>
  ) : (
    <EmptyState icon={Sparkles} title="No coach outcomes yet" compact>
      Reviewed prompts will be grouped by what happened next.
    </EmptyState>
  );
}

function IssueList({ data }: { data: ConversationInsights }) {
  return data.issues.length ? (
    <ol className="insight-issues">
      {data.issues.map(({ issue, count }) => (
        <li key={issue}>
          <span>{issue}</span>
          <span className="tabular">{num(count)}</span>
        </li>
      ))}
    </ol>
  ) : (
    <EmptyState icon={Sparkles} title="No recurring gaps yet" compact>
      Common gaps are based on coach-flagged prompts that were sent.
    </EmptyState>
  );
}

function ThreadChanges({ data }: { data: ConversationInsights }) {
  return data.threads.length ? (
    <div className="insight-thread-list">
      {data.threads.map((thread) => (
        <Link
          className="insight-thread"
          key={`${thread.project}:${thread.ref}`}
          to={`/p/${encodeURIComponent(thread.project)}/chat/${encodeURIComponent(thread.ref)}`}
        >
          <span className="insight-thread-title">
            <strong>{thread.title || thread.ref}</strong>
            {data.scope === "tier" && <span className="cell-sub">{thread.project} · {thread.ref}</span>}
          </span>
          <span className="insight-thread-metrics">
            {thread.model_switches > 0 && <span>{num(thread.model_switches)} switches</span>}
            {thread.fallbacks > 0 && <span>{num(thread.fallbacks)} fallbacks</span>}
          </span>
        </Link>
      ))}
    </div>
  ) : (
    <EmptyState icon={ArrowLeftRight} title="No model changes yet" compact>
      Manual model switches and quota fallbacks appear here per chat.
    </EmptyState>
  );
}

function PlanCard({ provider, tier }: { provider: string; tier: "personal" | "work" }) {
  const title = (
    <>
      <ProviderMark provider={provider} size={22} /> {providerName(provider)}
    </>
  );
  if (tier === "work" && provider === "gemini_cli") {
    return (
      <Card title={title}>
        <EmptyState icon={Timer} title="Not available in Work" compact>
          Gemini and the prompt coach are disabled for Work projects.
        </EmptyState>
      </Card>
    );
  }
  return <AvailablePlanCard provider={provider} tier={tier} title={title} />;
}

function AvailablePlanCard({ provider, tier, title }: { provider: string; tier: "personal" | "work"; title: ReactNode }) {
  const key = `usage:${tier}:${provider}`;
  const usage = useResource<PlanUsage>(key, () => api.planUsage(provider, false, tier), { interval: 60000 });
  const [refreshing, setRefreshing] = useState(false);
  const refresh = async () => {
    setRefreshing(true);
    try {
      await api.planUsage(provider, true, tier);
      invalidate(key);
    } finally {
      setRefreshing(false);
    }
  };
  const value = usage.data;
  return (
    <Card
      title={
        <span className="row">{title}{value?.plan && <Chip tone="plain">{value.plan}</Chip>}</span>
      }
      actions={<Button size="sm" variant="ghost" icon={RefreshCw} loading={refreshing || value?.refreshing} onClick={refresh}>Refresh</Button>}
    >
      {usage.error ? (
        <ErrorState error={usage.error} onRetry={usage.reload} compact />
      ) : !value ? (
        <SkeletonCards count={1} height={80} />
      ) : !value.available ? (
        <EmptyState icon={Timer} title="Not available" compact>{value.reason ?? "This provider isn't set up on this machine."}</EmptyState>
      ) : (
        <div className="stack-lg">
          {value.windows.map((window) => <PlanWindowRow key={window.key} window={window} authoritative={value.authoritative} />)}
          <p className="field-help">
            {value.authoritative ? "Reported by the provider." : "Estimated from local session logs; the provider doesn't report a limit."}{" "}
            {value.measured_at ? `Measured ${relativeTime(value.measured_at)}.` : ""}
          </p>
        </div>
      )}
    </Card>
  );
}

function PlanWindowRow({ window, authoritative }: { window: PlanWindow; authoritative: boolean }) {
  const measured = window.percent_used !== null;
  return (
    <div className="plan-window">
      <div className="plan-window-head">
        <span>{window.label}</span>
        <span className="plan-pct tabular">{measured ? `${Math.round(window.percent_used!)}%` : <span className="muted">Not measured</span>}</span>
      </div>
      <Meter value={measured ? window.percent_used : null} max={measured ? 100 : null} label={`${window.label} used`} />
      <div className="cell-sub row-wrap">
        {(window.resets_text || window.resets_at) && <span>Resets {window.resets_text ?? relativeTime(window.resets_at)}</span>}
        {authoritative || window.used_tokens > 0 ? <span>· {compact(window.used_tokens)} tokens</span> : null}
        <span>· {num(window.messages)} messages · {num(window.sessions)} sessions</span>
      </div>
    </div>
  );
}
