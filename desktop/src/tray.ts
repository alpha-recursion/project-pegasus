/**
 * The tray icon and its menu (docs/DESKTOP-PLAN.md, phase 4).
 *
 * The menu is a view of `Watcher.status` and nothing else: every row is a task
 * the engine reported, and every action posts to the same endpoints the
 * dashboard uses. The tray owns no lifecycle decision.
 */

import { Menu, MenuItemConstructorOptions, nativeImage, Tray } from "electron";
import path from "node:path";
import type { Status, StatusRow } from "./watcher";

export const ICON_PATH = path.join(__dirname, "..", "static", "icon.jpg");

/** Rows per section; the rest are counted, never silently dropped. */
const MAX_ROWS = 6;

export interface TrayActions {
  open: () => void;
  openTask: (row: StatusRow) => void;
  pauseAll: () => void;
  quit: () => void;
}

function plural(n: number, one: string, many = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** One line for the tooltip and the menu's header. */
export function summary(status: Status): string {
  const parts = [plural(status.active.length, "active task")];
  if (status.attention.length) parts.push(`${status.attention.length} need${status.attention.length === 1 ? "s" : ""} you`);
  return parts.join(" · ");
}

function label(row: StatusRow): string {
  const title = row.title.length > 48 ? `${row.title.slice(0, 47)}…` : row.title;
  return `${row.ref}  ${title}`;
}

export class PegasusTray {
  private tray: Tray;
  /** The current menu as text, for diagnostics; Electron cannot read a tray menu back. */
  labels: string[] = [];

  constructor(private readonly actions: TrayActions) {
    const image = nativeImage.createFromPath(ICON_PATH).resize({ width: 32, height: 32, quality: "best" });
    this.tray = new Tray(image);
    this.tray.setToolTip("Pegasus");
    // A single click on a Windows tray icon is "show me the app".
    this.tray.on("click", () => this.actions.open());
    this.update(null);
  }

  update(status: Status | null): void {
    const items: MenuItemConstructorOptions[] = [];
    if (status) {
      items.push({ label: summary(status), enabled: false });
      this.tray.setToolTip(`Pegasus — ${summary(status)}`);
      section(items, "Needs you", status.attention, this.actions.openTask);
      section(items, "Active", status.active, this.actions.openTask);
      if (status.unreadable.length) {
        items.push({ type: "separator" });
        items.push({ label: `${plural(status.unreadable.length, "project")} could not be read`, enabled: false });
      }
    } else {
      items.push({ label: "Starting…", enabled: false });
    }
    items.push({ type: "separator" });
    items.push({ label: "Open Pegasus", click: () => this.actions.open() });
    items.push({
      label: "Pause all active tasks…",
      enabled: Boolean(status && status.active.length),
      click: () => this.actions.pauseAll(),
    });
    items.push({ type: "separator" });
    items.push({ label: "Quit Pegasus", click: () => this.actions.quit() });
    this.labels = items.map((i) =>
      i.type === "separator" ? "---" : `${i.enabled === false ? "(disabled) " : ""}${i.label}${i.sublabel ? ` [${i.sublabel}]` : ""}`);
    this.tray.setContextMenu(Menu.buildFromTemplate(items));
  }

  destroy(): void {
    this.tray.destroy();
  }
}

function section(
  items: MenuItemConstructorOptions[],
  heading: string,
  rows: StatusRow[],
  open: (row: StatusRow) => void,
): void {
  if (!rows.length) return;
  items.push({ type: "separator" });
  items.push({ label: heading, enabled: false });
  for (const row of rows.slice(0, MAX_ROWS)) {
    items.push({ label: label(row), sublabel: row.project, click: () => open(row) });
  }
  if (rows.length > MAX_ROWS) items.push({ label: `and ${rows.length - MAX_ROWS} more…`, enabled: false });
}
