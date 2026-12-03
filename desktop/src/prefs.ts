/**
 * Per-machine preferences of the desktop app itself (docs/DESKTOP-PLAN.md,
 * phases 4 and 6): the global shortcut, start with Windows, notifications,
 * and one-time hints.
 *
 * Kept in the app's own userData folder, not in the engine's database: none of
 * it is orchestration state, and a person running the dashboard in a browser
 * has none of these things to configure.
 */

import { app } from "electron";
import fs from "node:fs";
import path from "node:path";

export interface DesktopSettings {
  /** An Electron accelerator, or "" for none. */
  shortcut: string;
  openAtLogin: boolean;
  notifications: boolean;
}

/**
 * Ctrl+Alt+P, not Ctrl+Shift+P: the latter is VS Code's command palette, and a
 * global shortcut would take it over even while VS Code has focus.
 */
export const DEFAULTS: DesktopSettings = {
  shortcut: "CommandOrControl+Alt+P",
  // Off by default: starting with Windows is a decision about the person's
  // machine, never one an app makes for them.
  openAtLogin: false,
  notifications: true,
};

function file(): string {
  return path.join(app.getPath("userData"), "desktop-state.json");
}

export function readState(): Record<string, unknown> {
  try {
    return JSON.parse(fs.readFileSync(file(), "utf8")) as Record<string, unknown>;
  } catch {
    return {};
  }
}

export function writeState(patch: Record<string, unknown>): void {
  try {
    fs.writeFileSync(file(), JSON.stringify({ ...readState(), ...patch }, null, 2));
  } catch {
    // a lost preference is not worth failing over
  }
}

export function loadSettings(): DesktopSettings {
  const saved = (readState().settings ?? {}) as Partial<DesktopSettings>;
  return {
    shortcut: typeof saved.shortcut === "string" ? saved.shortcut : DEFAULTS.shortcut,
    openAtLogin: typeof saved.openAtLogin === "boolean" ? saved.openAtLogin : DEFAULTS.openAtLogin,
    notifications: typeof saved.notifications === "boolean" ? saved.notifications : DEFAULTS.notifications,
  };
}

/** Accept only known keys of the right type; the page sending them is untrusted. */
export function mergeSettings(current: DesktopSettings, patch: unknown): DesktopSettings {
  const next = { ...current };
  if (!patch || typeof patch !== "object") return next;
  const p = patch as Record<string, unknown>;
  if (typeof p.shortcut === "string" && p.shortcut.length <= 60) next.shortcut = p.shortcut.trim();
  if (typeof p.openAtLogin === "boolean") next.openAtLogin = p.openAtLogin;
  if (typeof p.notifications === "boolean") next.notifications = p.notifications;
  return next;
}

export function saveSettings(settings: DesktopSettings): void {
  writeState({ settings });
}
