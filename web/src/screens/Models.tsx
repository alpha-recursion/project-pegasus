import { useMemo, useState } from "react";
import { Boxes, CircleCheck, CircleSlash, Flame, Search as SearchIcon } from "lucide-react";
import { Page } from "../components/ui/Page";
import { PageHeader, Section } from "../components/ui/Layout";
import { Chip } from "../components/ui/Badge";
import { EmptyState, ErrorState, SkeletonCards, SkeletonRows } from "../components/ui/Feedback";
import { SearchInput, SegmentedTabs, Select } from "../components/ui/Form";
import { DataTable } from "../components/ui/DataTable";
import { ProviderMark, providerName } from "../components/domain/ProviderMark";
import { api } from "../api/client";
import { useResource } from "../api/resource";
import { compact, money, pluralize } from "../lib/format";
import type { ModelInfo } from "../api/types";

function capabilityChips(m: ModelInfo): string[] {
  const c = m.capabilities;
  const out: string[] = ["Chat"];
  if (c.tools) out.push("Tool calling");
  if (c.vision) out.push("Vision");
  if (c.reasoning || c.reasoning_style) out.push("Reasoning");
  if (c.streaming) out.push("Streaming");
  if (c.runtime) out.push("Runs in CLI");
  return out;
}

function price(m: ModelInfo): string {
  if (m.input_price === null && m.output_price === null) return m.capabilities.runtime ? "Priced by the runtime" : "—";
  return `${money(m.input_price ?? 0, 2)} / ${money(m.output_price ?? 0, 2)}`;
}

/** One card/row per provider, not per model — a provider's variants (Opus, Sonnet, Haiku…) are named inline rather than repeated as separate entries. */
interface ProviderGroup {
  provider: string;
  models: ModelInfo[];
}

function groupByProvider(models: ModelInfo[]): ProviderGroup[] {
  const order: string[] = [];
  const byProvider = new Map<string, ModelInfo[]>();
  for (const m of models) {
    if (!byProvider.has(m.provider)) {
      byProvider.set(m.provider, []);
      order.push(m.provider);
    }
    byProvider.get(m.provider)!.push(m);
  }
  return order.map((provider) => ({ provider, models: byProvider.get(provider)! }));
}

function contextRange(group: ModelInfo[]): string {
  const values = [...new Set(group.map((m) => m.context_window).filter((v): v is number => v !== null))];
  if (!values.length) return "—";
  if (values.length === 1) return compact(values[0]);
  return `${compact(Math.min(...values))}–${compact(Math.max(...values))}`;
}

function priceSummary(group: ModelInfo[]): string {
  const prices = [...new Set(group.map(price))];
  if (prices.length === 1) return prices[0];
  const priced = group.filter((m) => m.input_price !== null || m.output_price !== null);
  if (!priced.length) return "Varies by model";
  const inputs = priced.map((m) => m.input_price ?? 0);
  const outputs = priced.map((m) => m.output_price ?? 0);
  const range = (vals: number[]) => (Math.min(...vals) === Math.max(...vals) ? money(vals[0], 2) : `${money(Math.min(...vals), 2)}–${money(Math.max(...vals), 2)}`);
  return `${range(inputs)} / ${range(outputs)}`;
}

/** Strips the redundant provider label from each variant's name so "Claude Code · Opus" reads as "Opus" next to its own "Claude Code" heading. */
function variantNames(group: ModelInfo[], max = 3): string {
  const label = providerName(group[0]?.provider);
  const firstWord = label.split(" ")[0];
  const leadingWordRe = new RegExp(`^${firstWord}\\s+`, "i");
  const names = group.map((m) => {
    const withPrefix = `${label} · `;
    if (m.display_name.startsWith(withPrefix)) return m.display_name.slice(withPrefix.length);
    return m.display_name.replace(leadingWordRe, "");
  });
  if (names.length <= max) return names.join(" · ");
  return `${names.slice(0, max).join(" · ")} +${names.length - max} more`;
}

/** The /models route; the same content also lives under Settings → Models. */
export default function Models() {
  return (
    <Page>
      <PageHeader icon={Boxes} title="Models" description="Every model chat can use. Switching mid-conversation keeps the thread; only the prompt cache starts cold." />
      <ModelsBody />
    </Page>
  );
}

/** Listed vs available: every listed provider is shown; a fully unavailable one says why. */
export function ModelsBody() {
  const models = useResource("models", api.models, { staleMs: 30000 });
  const [tab, setTab] = useState<"all" | "available">("all");
  const [q, setQ] = useState("");
  const [providers, setProviders] = useState<string[]>([]);

  const all = models.data ?? [];
  const providerList = useMemo(() => [...new Set(all.map((m) => m.provider))], [all]);
  const available = all.filter((m) => m.available);
  const availableGroups = useMemo(() => groupByProvider(available), [available]);
  const filtered = all
    .filter((m) => tab === "all" || m.available)
    .filter((m) => !providers.length || providers.includes(m.provider))
    .filter((m) => !q.trim() || `${m.display_name} ${m.key} ${m.provider}`.toLowerCase().includes(q.trim().toLowerCase()));
  const rows = useMemo(() => groupByProvider(filtered), [filtered]);

  return (
    <>
      <Section icon={Flame} title="Ready to use" description="Available on this machine right now.">
        {models.error ? (
          <div className="card"><ErrorState error={models.error} onRetry={models.reload} /></div>
        ) : !models.data ? (
          <SkeletonCards count={4} height={170} />
        ) : available.length === 0 ? (
          <div className="card">
            <EmptyState icon={CircleSlash} title="No model is available yet" compact>
              Install Claude Code, or set an API key such as ANTHROPIC_API_KEY, then reload. The list below says what each model needs.
            </EmptyState>
          </div>
        ) : (
          <div className="card-grid model-cards">
            {availableGroups.slice(0, 6).map((g) => (
              <div className="card model-card" key={g.provider}>
                <div className="model-card-name">{providerName(g.provider)}</div>
                <div className="row model-card-provider">
                  <ProviderMark provider={g.provider} size={28} />
                  <span className="truncate">{variantNames(g.models)}</span>
                </div>
                <div className="row-wrap model-card-chips">
                  {[...new Set(g.models.flatMap(capabilityChips))].map((c) => <Chip key={c}>{c}</Chip>)}
                </div>
                <div className="model-card-foot">
                  <span className="row muted"><CircleCheck size={14} className="success-text" aria-hidden /> {contextRange(g.models) !== "—" ? `${contextRange(g.models)} context` : "Available"}</span>
                  <span className="model-card-price">{priceSummary(g.models)}</span>
                </div>
              </div>
            ))}
          </div>
        )}
      </Section>

      <Section icon={SearchIcon} title="Browse models" description="Prices are per million input / output tokens.">
        <div>
          <div>
            <div className="toolbar">
              <SegmentedTabs
                value={tab}
                onChange={setTab}
                options={[
                  { value: "all", label: "All models", count: all.length },
                  { value: "available", label: "Available", count: available.length },
                ]}
              />
              <SearchInput value={q} onChange={setQ} placeholder="Search models" />
              <div className="toolbar-select">
                <Select value={providers[0] ?? ""} onChange={(e) => setProviders(e.target.value ? [e.target.value] : [])} aria-label="Provider">
                  <option value="">All providers</option>
                  {providerList.map((p) => (
                    <option key={p} value={p}>
                      {providerName(p)} ({all.filter((m) => m.provider === p).length})
                    </option>
                  ))}
                </Select>
              </div>
            </div>
            {!models.data ? (
              <div className="table-wrap"><SkeletonRows rows={6} cols={4} /></div>
            ) : (
              <DataTable<ProviderGroup>
                rows={rows}
                rowKey={(g) => g.provider}
                empty={<div className="card"><EmptyState icon={SearchIcon} title="No models match" compact /></div>}
                columns={[
                  {
                    key: "name",
                    header: "Provider",
                    primary: true,
                    render: (g) => (
                      <div>
                        <div className="cell-title row nowrap"><ProviderMark provider={g.provider} size={20} /> {providerName(g.provider)}</div>
                        <div className="cell-sub truncate">{pluralize(g.models.length, "model")} · {variantNames(g.models)}</div>
                      </div>
                    ),
                  },
                  { key: "ctx", header: "Context", hideBelow: "lg", render: (g) => contextRange(g.models) },
                  { key: "price", header: "Price / 1M", hideBelow: "md", render: (g) => <span className="tabular nowrap">{priceSummary(g.models)}</span> },
                  {
                    key: "status",
                    header: "Status",
                    render: (g) => {
                      const availableCount = g.models.filter((m) => m.available).length;
                      if (availableCount === g.models.length) return <Chip tone="success" icon={CircleCheck}>Available</Chip>;
                      if (availableCount === 0) {
                        const reasons = [...new Set(g.models.map((m) => m.reason).filter(Boolean))];
                        return (
                          <span className="model-reason" title={reasons.join("; ") || undefined}>
                            <Chip icon={CircleSlash}>Unavailable</Chip>
                            <span className="cell-sub truncate">{reasons.join("; ")}</span>
                          </span>
                        );
                      }
                      return <Chip tone="success" icon={CircleCheck}>{availableCount}/{g.models.length} available</Chip>;
                    },
                  },
                ]}
              />
            )}
          </div>
        </div>
      </Section>
    </>
  );
}
