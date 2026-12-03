/**
 * What is running and what needs a person, asked of the engine every few
 * seconds (docs/DESKTOP-PLAN.md, phase 4).
 *
 * Polled from the main process, not the page: a window hidden in the tray is
 * throttled, and a notification decided in page JavaScript would arrive late
 * exactly when the person is not looking (plan, finding 8).
 *
 * The watcher decides nothing about tasks. `/api/status` is composed of the same
 * `attention` the Review queue shows, so a notification can only ever name
 * something the dashboard would show too. What the watcher owns is "new to
 * this person since we last looked".
 */

import { EventEmitter } from "node:events";

export interface StatusRow {
  project: string;
  ref: string;
  title: string;
  state: string;
  reason?: string;
}

export interface Status {
  active: StatusRow[];
  attention: StatusRow[];
  unreadable: { project: string; error: string }[];
}

const POLL_MS = 4_000;

/** One key per (task, state): the same task failing again after a fix is news. */
const key = (row: StatusRow) => `${row.project}\u0000${row.ref}\u0000${row.state}`;

export class Watcher extends EventEmitter {
  status: Status = { active: [], attention: [], unreadable: [] };
  private seen: Set<string> | null = null;
  private timer: NodeJS.Timeout | null = null;

  constructor(private readonly origin: () => string, private readonly token: string) {
    super();
  }

  start(): void {
    if (this.timer) return;
    void this.poll();
    this.timer = setInterval(() => void this.poll(), POLL_MS);
  }

  stop(): void {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  }

  /**
   * Forget what was seen. Called when the engine restarts: the next poll seeds
   * again rather than announcing everything that was already waiting.
   */
  reset(): void {
    this.seen = null;
  }

  async poll(): Promise<void> {
    let status: Status;
    try {
      const response = await fetch(`${this.origin()}/api/status`, {
        headers: { authorization: `Bearer ${this.token}` },
        signal: AbortSignal.timeout(3_000),
      });
      if (!response.ok) return;
      status = (await response.json()) as Status;
    } catch {
      return; // engine restarting; the next tick tries again
    }
    this.status = status;

    const now = new Set(status.attention.map(key));
    if (this.seen === null) {
      // First look after a (re)start: what is already waiting was waiting
      // before we arrived and is on the dashboard. Announcing it would make
      // every launch a burst of stale notifications.
      this.seen = now;
    } else {
      const fresh = status.attention.filter((row) => !this.seen!.has(key(row)));
      this.seen = now; // a resolved item that comes back later is news again
      if (fresh.length) this.emit("attention", fresh);
    }
    this.emit("status", status);
  }

  /** Ask every active task to pause, through the same endpoint the dashboard uses. */
  async pauseAll(): Promise<{ asked: number; accepted: number; failed: string[] }> {
    const rows = [...this.status.active];
    let accepted = 0;
    const failed: string[] = [];
    for (const row of rows) {
      const url = `${this.origin()}/api/projects/${encodeURIComponent(row.project)}/tasks/${encodeURIComponent(row.ref)}/pause`;
      try {
        const response = await fetch(url, {
          method: "POST",
          headers: { authorization: `Bearer ${this.token}`, "content-type": "application/json" },
          body: JSON.stringify({ by: "desktop tray" }),
          signal: AbortSignal.timeout(5_000),
        });
        const body = (await response.json().catch(() => ({}))) as { ok?: boolean };
        if (response.ok && body.ok !== false) accepted += 1;
        else failed.push(row.ref);
      } catch {
        failed.push(row.ref);
      }
    }
    void this.poll();
    return { asked: rows.length, accepted, failed };
  }
}
