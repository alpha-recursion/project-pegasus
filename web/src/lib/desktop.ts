/**
 * The desktop shell, when there is one (docs/DESKTOP-PLAN.md).
 *
 * The same bundle runs in a browser and in the Electron window. Everything here
 * is an enhancement detected at runtime: in a browser `desktop` is undefined and
 * every call is a no-op, so no screen can come to *require* the shell.
 *
 * The shape mirrors desktop/src/preload.ts, which is the whole surface the
 * shell exposes - named functions only, never a generic channel.
 */

export type OpenApp = "editor" | "folder" | "terminal";
/** Never a location on disk: a project, maybe a task, maybe a path relative to it. */
export interface OpenRequest {
  project: string;
  ref?: string;
  path?: string;
}
export interface OpenResult {
  ok: boolean;
  opened?: string;
  error?: string;
}

export interface DesktopSettings {
  shortcut: string;
  openAtLogin: boolean;
  notifications: boolean;
  defaults: { shortcut: string; openAtLogin: boolean; notifications: boolean };
  /** Why the shortcut is not registered, if it is not. */
  shortcutError: string | null;
  shortcutActive: boolean;
  /** What Windows says, which can differ if it was turned off in Task Manager. */
  openAtLoginActual: boolean;
  linksRegistered: boolean;
}

interface DesktopBridge {
  settings?: () => Promise<DesktopSettings>;
  updateSettings?: (patch: Partial<Pick<DesktopSettings, "shortcut" | "openAtLogin" | "notifications">>) => Promise<DesktopSettings>;
  platform: string;
  setTitleBarColors?: (color: string, symbolColor: string) => Promise<void>;
  pickFolder?: (title?: string) => Promise<string | null>;
  pathForFile?: (file: File) => string;
  open?: (request: OpenRequest, app: OpenApp) => Promise<OpenResult>;
  editorName?: () => Promise<string | null>;
  /** A shell in a project's folder; the shell decides folder and program (desktop/src/terminal.ts). */
  terminal?: TerminalBridge;
}

export interface TerminalBridge {
  open: (project: string, cols: number, rows: number) => Promise<{ ok: boolean; id?: number; error?: string; shell?: string }>;
  write: (id: number, data: string) => void;
  resize: (id: number, cols: number, rows: number) => void;
  close: (id: number) => void;
  onData: (listener: (id: number, data: string) => void) => void;
  onExit: (listener: (id: number, code: number) => void) => void;
}

declare global {
  interface Window {
    pegasusDesktop?: DesktopBridge;
  }
}

export const desktop: DesktopBridge | undefined = typeof window !== "undefined" ? window.pegasusDesktop : undefined;

export const isDesktop = desktop !== undefined;

/** Real paths of dropped files, where the shell can tell us; [] in a browser. */
export function droppedPaths(files: Iterable<File>): string[] {
  const pathFor = desktop?.pathForFile;
  if (!pathFor) return [];
  const out: string[] = [];
  for (const file of files) {
    try {
      const p = pathFor(file);
      if (p) out.push(p);
    } catch {
      // not a file from disk
    }
  }
  return out;
}

/** Marks <html> so CSS can turn the top bar into the window's title bar. */
export function markDesktop(): void {
  if (isDesktop) document.documentElement.classList.add("is-desktop");
}

function hex(value: string): string | null {
  const v = value.trim();
  if (/^#[0-9a-f]{6}$/i.test(v)) return v.toLowerCase();
  if (/^#[0-9a-f]{3}$/i.test(v)) return `#${[...v.slice(1)].map((c) => c + c).join("")}`.toLowerCase();
  const rgb = v.match(/^rgba?\((\d+)[,\s]+(\d+)[,\s]+(\d+)/i);
  if (rgb) return `#${rgb.slice(1, 4).map((n) => Number(n).toString(16).padStart(2, "0")).join("")}`;
  return null;
}

/**
 * Paint the native window buttons with the page's own `--bg` and `--text`.
 *
 * Read from the computed tokens rather than hard-coded, so a token change in
 * tokens.css reaches the buttons too - the frontend never keeps a second copy
 * of a value the stylesheet already owns.
 */
export function syncTitleBar(): void {
  if (!desktop?.setTitleBarColors) return;
  const style = getComputedStyle(document.documentElement);
  const color = hex(style.getPropertyValue("--bg"));
  const symbol = hex(style.getPropertyValue("--text"));
  if (color && symbol) void desktop.setTitleBarColors(color, symbol);
}
