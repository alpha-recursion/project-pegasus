/**
 * What the chat surface shows before a conversation is open.
 *
 * It used to be a blank column. This is the same screen with the one thing a
 * local-first workspace can honestly put there: what this project has actually
 * done. Every figure below is computed from the thread rows the shell already
 * holds - turns, tokens and cost the store recorded when each turn ended - so
 * nothing here is an estimate and nothing needs a second endpoint.
 *
 * Two rules it keeps:
 *
 * **A stat says what it measured.** "Conversations started" is not "sessions",
 * and the model breakdown counts a thread under the model it is *set to now*,
 * because that is what a thread row carries. Where a number would be easy to
 * misread, the label carries the qualifier rather than the tooltip.
 *
 * **Nothing is shown for an empty project.** A grid of zeroes reads as a broken
 * screen; a first-run project gets the invitation instead.
 */

import { useMemo, useState } from "react";
import type { ModelOption, ThreadRow } from "../api";
import { Icon } from "./Icon";
import { useCurrency } from "../context/CurrencyContext";
import { compact } from "../usage";

type Range = "all" | "30d" | "7d";
type Tab = "overview" | "models";

const RANGES: { key: Range; label: string; days: number | null }[] = [
  { key: "all", label: "All", days: null },
  { key: "30d", label: "30d", days: 30 },
  { key: "7d", label: "7d", days: 7 },
];

/** Twelve weeks of days, which is what fits a panel at this width without the
 *  cells dropping below a readable size. */
const HEATMAP_WEEKS = 12;

export function ChatWelcome({
  threads,
  models,
  name,
  onStart,
}: {
  threads: ThreadRow[];
  models: ModelOption[];
  /** Whoever this installation is signed in as, when an agent probe found a
   *  name. Absent is normal and the greeting simply drops the address. */
  name: string | null;
  onStart: () => void;
}) {
  const { formatCost } = useCurrency();
  const [range, setRange] = useState<Range>("all");
  const [tab, setTab] = useState<Tab>("overview");

  const rows = useMemo(() => {
    const days = RANGES.find((r) => r.key === range)?.days ?? null;
    if (days == null) return threads;
    const floor = Date.now() - days * 86_400_000;
    return threads.filter((t) => new Date(t.updated_at).getTime() >= floor);
  }, [threads, range]);

  const stats = useMemo(() => {
    let turns = 0;
    let tokens = 0;
    let cost = 0;
    const days = new Set<string>();
    const hours = new Array<number>(24).fill(0);
    const byModel = new Map<string, { threads: number; turns: number; cost: number }>();

    for (const t of rows) {
      turns += t.usage.turns;
      tokens += t.usage.input_tokens + t.usage.output_tokens;
      cost += t.usage.cost;
      const at = new Date(t.updated_at);
      if (!Number.isNaN(at.getTime())) {
        days.add(at.toDateString());
        hours[at.getHours()] += 1;
      }
      const key = t.model_key ?? "unset";
      const row = byModel.get(key) ?? { threads: 0, turns: 0, cost: 0 };
      row.threads += 1;
      row.turns += t.usage.turns;
      row.cost += t.usage.cost;
      byModel.set(key, row);
    }

    const peak = hours.reduce((best, count, hour) => (count > hours[best] ? hour : best), 0);
    const top = [...byModel.entries()].sort((a, b) => b[1].turns - a[1].turns);

    return {
      conversations: rows.length,
      turns,
      tokens,
      cost,
      activeDays: days.size,
      peakHour: hours[peak] > 0 ? peak : null,
      models: top,
    };
  }, [rows]);

  /** One cell per day, newest last - the count of conversations that were last
   *  touched that day. Built from the same rows as the stats above, so the two
   *  can never tell different stories. */
  const heatmap = useMemo(() => {
    const counts = new Map<string, number>();
    for (const t of rows) {
      const at = new Date(t.updated_at);
      if (Number.isNaN(at.getTime())) continue;
      const key = at.toDateString();
      counts.set(key, (counts.get(key) ?? 0) + 1);
    }
    const cells: { key: string; label: string; count: number }[] = [];
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    for (let i = HEATMAP_WEEKS * 7 - 1; i >= 0; i -= 1) {
      const day = new Date(today.getTime() - i * 86_400_000);
      const key = day.toDateString();
      cells.push({ key, label: day.toLocaleDateString(), count: counts.get(key) ?? 0 });
    }
    const peak = cells.reduce((max, cell) => Math.max(max, cell.count), 0);
    return { cells, peak };
  }, [rows]);

  const label = (key: string) =>
    models.find((m) => m.key === key)?.display_name ?? (key === "unset" ? "No model set" : key);

  return (
    <div className="welcome">
      <h1 className="welcome-title">
        <Icon name="sparkle" size="xl" className="welcome-mark" />
        {name ? `What's up next, ${name}?` : "What's up next?"}
      </h1>

      {threads.length === 0 ? (
        <div className="welcome-first">
          <p>
            This project has no conversations yet. Start one and Pegasus keeps the
            transcript, so the thread outlives whichever model answers it.
          </p>
          <button type="button" className="act act-primary" onClick={onStart}>
            <Icon name="plus" size="sm" />
            New conversation
          </button>
        </div>
      ) : (
        <section className="welcome-card" aria-label="This project's conversation history">
          <header className="welcome-card-head">
            <div className="welcome-tabs" role="tablist" aria-label="Summary">
              {(["overview", "models"] as Tab[]).map((key) => (
                <button
                  key={key}
                  type="button"
                  role="tab"
                  aria-selected={tab === key}
                  className={`welcome-tab ${tab === key ? "is-on" : ""}`}
                  onClick={() => setTab(key)}
                >
                  {key === "overview" ? "Overview" : "Models"}
                </button>
              ))}
            </div>
            <div className="welcome-ranges" role="group" aria-label="Time range">
              {RANGES.map((r) => (
                <button
                  key={r.key}
                  type="button"
                  className={`welcome-range ${range === r.key ? "is-on" : ""}`}
                  aria-pressed={range === r.key}
                  onClick={() => setRange(r.key)}
                >
                  {r.label}
                </button>
              ))}
            </div>
          </header>

          {tab === "overview" ? (
            <>
              <div className="welcome-tiles">
                <Tile label="Conversations" value={stats.conversations.toLocaleString()} />
                <Tile label="Turns" value={stats.turns.toLocaleString()} />
                <Tile label="Tokens" value={compact(stats.tokens)} />
                <Tile label="Spend" value={formatCost(stats.cost)} />
                <Tile label="Active days" value={String(stats.activeDays)} />
                <Tile
                  label="Busiest hour"
                  value={
                    stats.peakHour == null
                      ? "—"
                      : new Date(2000, 0, 1, stats.peakHour).toLocaleTimeString([], {
                          hour: "numeric",
                        })
                  }
                />
              </div>

              <div className="welcome-heat" aria-hidden="true">
                {heatmap.cells.map((cell) => (
                  <span
                    key={cell.key}
                    className="welcome-heat-cell"
                    data-level={level(cell.count, heatmap.peak)}
                    title={`${cell.label}: ${cell.count} conversation${cell.count === 1 ? "" : "s"}`}
                  />
                ))}
              </div>
              <p className="welcome-foot">
                Conversations last active each day, over the past {HEATMAP_WEEKS} weeks.
              </p>
            </>
          ) : (
            <div className="welcome-models">
              {stats.models.length === 0 && <p className="welcome-foot">Nothing in this range.</p>}
              {stats.models.map(([key, row]) => (
                <div className="welcome-model" key={key}>
                  <span className="welcome-model-name">{label(key)}</span>
                  <span className="welcome-model-bar">
                    <span
                      style={{
                        width: `${Math.max(
                          2,
                          (row.turns / Math.max(1, stats.models[0][1].turns)) * 100,
                        )}%`,
                      }}
                    />
                  </span>
                  <span className="welcome-model-meta">
                    {row.threads} thread{row.threads === 1 ? "" : "s"} · {row.turns} turns ·{" "}
                    {formatCost(row.cost)}
                  </span>
                </div>
              ))}
              <p className="welcome-foot">
                Counted against the model each thread is set to now, which is what a
                thread row carries. A past turn keeps the model that answered it.
              </p>
            </div>
          )}
        </section>
      )}
    </div>
  );
}

function Tile({ label, value }: { label: string; value: string }) {
  return (
    <div className="welcome-tile">
      <span className="welcome-tile-label">{label}</span>
      <span className="welcome-tile-value">{value}</span>
    </div>
  );
}

/** Four steps plus empty. More than that and the difference between two cells
 *  stops being visible, which is the only thing a heatmap is for. */
function level(count: number, peak: number): number {
  if (count === 0 || peak === 0) return 0;
  return Math.min(4, Math.ceil((count / peak) * 4));
}

