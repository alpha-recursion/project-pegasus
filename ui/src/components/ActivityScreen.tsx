/**
 * Activity - "What changed recently?"
 *
 * Two columns, because neither answers the question alone: the event log knows
 * what was *tried* and decided, and only git knows what actually landed.
 *
 * Everything on this screen is now read from data. It previously carried three
 * constants dressed as state - a green "streaming" chip that was green whether
 * or not the socket was attached, a "main branch - clean commit history" label
 * nothing had asked git about, and a socket card describing reconnect behaviour
 * rather than reporting it. A screen that says the same thing regardless of what
 * is happening is not a view of the system.
 */

import { useMemo, useState } from "react";
import type { Activity, RunEvent } from "../api";
import { TaskRef } from "./TaskRef";
import { EmptyState } from "./EmptyState";
import { when, sha } from "../utils/format";
import { ScreenHeader } from "./ScreenHeader";

interface ActivityScreenProps {
  activity: Activity;
  /** Whether the event socket is attached right now. The "streaming" chip used
   *  to be painted green unconditionally, which told somebody their log was
   *  live at exactly the moment it had stopped being. */
  connected: boolean;
}

type FilterTier = "all" | "loud" | "normal" | "quiet";

function getEventTier(kind: string): "loud" | "normal" | "quiet" {
  switch (kind) {
    case "DECISION":
    case "BLOCKER":
    case "SCOPE_DENIED":
    case "BUDGET_EXCEEDED":
    case "RUN_ENDED":
    // Pause and resume are deliberate human acts, so they belong with the
    // things worth reading at a glance rather than with the tool traffic.
    case "TASK_PAUSED":
    case "TASK_RESUMED":
      return "loud";
    case "FILE_EDITED":
    case "COMMAND_RUN":
    case "TEST_RUN":
    case "COMMIT":
    case "CHECKPOINT_WRITTEN":
    case "RUN_STARTED":
      return "normal";
    default:
      return "quiet";
  }
}

/**
 * What an event kind means, as a tone name rather than a pair of colours.
 *
 * This returned `{ color, border }` and the row applied both inline, which put
 * eight of this product's palette decisions somewhere no stylesheet audit could
 * see them. The names are the ones the rest of the UI already uses, so an event
 * badge and a state chip of the same tone cannot drift apart.
 */
type EventTone = "ok" | "bad" | "accent" | "warn" | "paused" | "muted";

function kindTone(kind: string, payload: Record<string, unknown>): EventTone {
  switch (kind) {
    case "DECISION":
      return "ok";
    case "BLOCKER":
    case "SCOPE_DENIED":
    case "BUDGET_EXCEEDED":
      return "bad";
    case "TEST_RUN":
      return payload["passed"] ? "ok" : "bad";
    case "FILE_EDITED":
    case "COMMAND_RUN":
      return "accent";
    case "RUN_ENDED":
      return "warn";
    // Deliberate, not a fault: the paused palette, never the failure one.
    case "TASK_PAUSED":
    case "TASK_RESUMED":
      return "paused";
    case "CHECKPOINT_WRITTEN":
      return "muted";
    default:
      return "muted";
  }
}

function describeEvent(kind: string, payload: Record<string, unknown>): string {
  const get = (key: string) => (payload[key] as string | undefined) ?? "";
  switch (kind) {
    case "FILE_EDITED":
      return `Edited ${get("path")}`;
    case "FILE_READ":
      return `Read ${get("path")}`;
    case "COMMAND_RUN":
      return `${get("command")} → exit ${payload["exit_code"] ?? 0}`;
    case "TEST_RUN":
      return `${get("command")} — ${payload["passed"] ? "passed" : "failed"}`;
    case "DECISION":
      return get("statement") + (get("rationale") ? ` (${get("rationale")})` : "");
    case "BLOCKER":
      return get("description") || "Progress blocked";
    case "SCOPE_DENIED":
      return `${get("path")} — ${get("reason") || "outside task scope"}`;
    case "COMMIT":
      return `${sha(get("sha"))} ${get("subject")}`;
    case "TOKEN_USAGE":
      return `${payload["input_tokens"] ?? 0} in / ${payload["output_tokens"] ?? 0} out tokens`;
    case "BUDGET_EXCEEDED":
      return get("reason") || "Budget threshold reached";
    case "RUN_ENDED":
      return `${get("exit_class") || "Ended"} ${get("detail") || ""}`;
    case "RUN_STARTED":
      return payload["resumed_from"]
        ? `Attempt ${payload["attempt"] ?? "?"} started from a checkpoint`
        : `Attempt ${payload["attempt"] ?? "?"} started`;
    case "CHECKPOINT_WRITTEN":
      return get("summary") || "Checkpoint saved";
    case "TASK_PAUSED":
      return get("reason") || "Paused by you";
    case "TASK_RESUMED":
      return get("agent")
        ? `Resumed by you on ${get("agent")}`
        : "Resumed by you";
    default:
      return Object.keys(payload).length > 0 ? JSON.stringify(payload) : "";
  }
}

export function ActivityScreen({ activity, connected }: ActivityScreenProps) {
  const [filter, setFilter] = useState<FilterTier>("all");

  const filteredEvents = useMemo(() => {
    // Exclude noise like pure HEARTBEAT events
    const clean = activity.events.filter((e) => e.event.kind !== "HEARTBEAT");
    if (filter === "all") return clean;
    return clean.filter((e) => getEventTier(e.event.kind) === filter);
  }, [activity.events, filter]);

  if (activity.events.length === 0 && activity.commits.length === 0) {
    return (
      <>
        <ScreenHeader title="Activity" subtitle="What was tried, and what landed" />
        <EmptyState
          title="No activity recorded"
          description="No events or git commits have been logged for this project yet."
          linkText="view tasks"
          linkTo="/tasks"
        />
      </>
    );
  }

  return (
    <>
      <ScreenHeader title="Activity" subtitle="What was tried, and what landed" />

      <div className="activity-grid">
        {/* ── The event log: what was tried ─────────────────────────────── */}
        <section className="activity-col">
          <header className="activity-col-head">
            <h2 className="activity-col-title">Event log</h2>
            <span className={`activity-live ${connected ? "is-live" : ""}`}>
              <span className="activity-live-dot" aria-hidden="true" />
              {connected ? "streaming" : "reconnecting"}
            </span>
            <span className="activity-meta">
              {activity.events.length} events · newest first
            </span>

            <div className="activity-tiers" role="group" aria-label="Filter by loudness">
              {(["all", "loud", "normal", "quiet"] as FilterTier[]).map((tier) => (
                <button
                  key={tier}
                  type="button"
                  className={`activity-tier ${filter === tier ? "is-on" : ""}`}
                  aria-pressed={filter === tier}
                  onClick={() => setFilter(tier)}
                >
                  {tier}
                </button>
              ))}
            </div>
          </header>

          <div className="activity-events">
            {filteredEvents.map((row: RunEvent) => {
              const tone = kindTone(row.event.kind, row.event.payload);
              const desc = describeEvent(row.event.kind, row.event.payload);
              return (
                <div key={row.event.id} className="event-row">
                  <span className="event-time mono">{when(row.event.ts)}</span>
                  <TaskRef taskRef={row.task_ref} />
                  <span className={`event-kind tone-${tone}`}>
                    {row.event.kind}
                  </span>
                  {/* Capped: a PROMPT_SENT payload is a few thousand characters of
                      raw JSON, and one of them was pushing every other event off
                      the screen. It scrolls in place instead. */}
                  <span className="event-desc">{desc}</span>
                </div>
              );
            })}

            {filteredEvents.length === 0 && (
              <p className="activity-none">No events matching “{filter}”.</p>
            )}
          </div>

          <footer className="activity-col-foot">
            Heartbeats are hidden so actions stay legible. A run still in flight
            has no ending event yet.
          </footer>
        </section>

        {/* ── Git: what landed ──────────────────────────────────────────── */}
        <section className="activity-col is-side">
          <header className="activity-col-head is-stacked">
            <h2 className="activity-col-title">Git — what landed</h2>
            <span className="activity-meta">
              {activity.branch ?? "branch unknown"} ·{" "}
              {activity.commits.length === 1
                ? "last commit"
                : `last ${activity.commits.length} commits`}
            </span>
          </header>

          <div className="activity-commits">
            {activity.commits.map((c) => (
              <article key={c.sha} className="commit-row">
                <div className="commit-line">
                  <span className="commit-sha">{c.short_sha}</span>
                  <span className="commit-when">{when(c.committed_at)}</span>
                </div>
                <p className="commit-subject">{c.subject}</p>
                <span className="commit-author">{c.author_name}</span>
              </article>
            ))}

            {activity.commits.length === 0 && (
              <p className="activity-none">No commits found on this branch.</p>
            )}
          </div>

          <footer className="activity-col-foot">
            Agents work in task branches. The gap between events here and commits
            on this branch is work still in verification or waiting on approval.
          </footer>
        </section>
      </div>
    </>
  );
}
