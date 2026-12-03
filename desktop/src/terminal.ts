/**
 * The chat's Terminal pane (docs/PLAN-CHAT-FIRST.md §9, plan phase 6): a real
 * shell in a pseudo-terminal, owned by this process, drawn by xterm.js in the page.
 *
 * The page is untrusted (plan, finding 9), so the rules of `open.ts` hold here:
 * the page names a *project*, never a location. The shell's folder is the
 * project's repository as the engine records it, read here. The page can then
 * type into the shell it opened - which is what a terminal is - but cannot
 * choose the program, its arguments or its folder, and only the window that
 * opened a terminal receives its output or may write to it.
 *
 * A terminal is a person's tool, not an agent's: nothing here is decided by a
 * model, and nothing here goes through Pegasus's write boundary, exactly as a
 * terminal opened from the Start menu would not.
 */

import path from "node:path";
import type { WebContents } from "electron";
import { rootFor, confine } from "./open";

// Loaded lazily: a native module that failed to load must cost the Terminal
// pane, never the whole app.
type Pty = {
  pid: number;
  onData(listener: (data: string) => void): void;
  onExit(listener: (e: { exitCode: number; signal?: number }) => void): void;
  write(data: string): void;
  resize(cols: number, rows: number): void;
  kill(): void;
};
type PtyModule = { spawn(file: string, args: string[], options: Record<string, unknown>): Pty };
let ptyModule: PtyModule | null | undefined;
let loadError = "";

function loadPty(): PtyModule | null {
  if (ptyModule !== undefined) return ptyModule;
  try {
    // eslint-disable-next-line @typescript-eslint/no-require-imports
    ptyModule = require("node-pty") as PtyModule;
  } catch (e) {
    loadError = e instanceof Error ? e.message : String(e);
    ptyModule = null;
  }
  return ptyModule;
}

interface Session {
  pty: Pty;
  owner: WebContents;
  project: string;
}

const sessions = new Map<number, Session>();
let nextId = 1;
const MAX_SESSIONS = 8;

/** The person's shell. Fixed here, never chosen by the page. */
function shellCommand(): { file: string; args: string[] } {
  if (process.platform === "win32") return { file: "powershell.exe", args: ["-NoLogo"] };
  return { file: process.env.SHELL || "/bin/bash", args: ["-l"] };
}

/**
 * The shell's environment: the person's own, minus what belongs to Pegasus.
 * The engine's token is never in this process's environment (it goes to the
 * engine's), but anything Pegasus- or Claude-session-shaped is dropped anyway,
 * so `claude` typed here is the person's own CLI, not a nested session.
 */
function shellEnv(): Record<string, string> {
  const env: Record<string, string> = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (v === undefined) continue;
    if (/^(PEGASUS_|CLAUDE_CODE_|ELECTRON_)/i.test(k) || k === "CLAUDECODE") continue;
    env[k] = v;
  }
  env.TERM = env.TERM || "xterm-256color";
  return env;
}

function clamp(n: unknown, lo: number, hi: number, fallback: number): number {
  return typeof n === "number" && Number.isFinite(n) ? Math.max(lo, Math.min(hi, Math.round(n))) : fallback;
}

export interface OpenTerminal {
  ok: boolean;
  id?: number;
  error?: string;
  shell?: string;
}

export async function openTerminal(
  origin: string,
  token: string,
  owner: WebContents,
  project: unknown,
  cols: unknown,
  rows: unknown,
): Promise<OpenTerminal> {
  if (typeof project !== "string" || !project || project.length > 200) return { ok: false, error: "no project" };
  const pty = loadPty();
  if (!pty) return { ok: false, error: `The terminal could not start: ${loadError || "node-pty is not available"}` };
  if (sessions.size >= MAX_SESSIONS) return { ok: false, error: "Too many terminals are open. Close one first." };
  let cwd: string;
  try {
    cwd = confine(await rootFor(origin, token, { project }));
  } catch (e) {
    return { ok: false, error: e instanceof Error ? e.message : String(e) };
  }
  const { file, args } = shellCommand();
  let proc: Pty;
  try {
    proc = pty.spawn(file, args, {
      name: "xterm-256color",
      cols: clamp(cols, 20, 500, 100),
      rows: clamp(rows, 5, 200, 24),
      cwd,
      env: shellEnv(),
      useConpty: true,
    });
  } catch (e) {
    return { ok: false, error: `The shell could not start: ${e instanceof Error ? e.message : String(e)}` };
  }
  const id = nextId++;
  sessions.set(id, { pty: proc, owner, project });
  proc.onData((data) => {
    if (!owner.isDestroyed()) owner.send("terminal:data", id, data);
  });
  proc.onExit(({ exitCode }) => {
    sessions.delete(id);
    if (!owner.isDestroyed()) owner.send("terminal:exit", id, exitCode);
  });
  // A window that goes away takes its shells with it.
  owner.once("destroyed", () => closeTerminal(owner, id));
  return { ok: true, id, shell: path.basename(file) };
}

function own(owner: WebContents, id: unknown): Session | null {
  if (typeof id !== "number") return null;
  const s = sessions.get(id);
  return s && s.owner === owner ? s : null;
}

export function writeTerminal(owner: WebContents, id: unknown, data: unknown): void {
  const s = own(owner, id);
  if (!s || typeof data !== "string" || data.length > 1_000_000) return;
  s.pty.write(data);
}

export function resizeTerminal(owner: WebContents, id: unknown, cols: unknown, rows: unknown): void {
  const s = own(owner, id);
  if (!s) return;
  try {
    s.pty.resize(clamp(cols, 20, 500, 100), clamp(rows, 5, 200, 24));
  } catch {
    /* the shell just exited */
  }
}

export function closeTerminal(owner: WebContents, id: unknown): void {
  const s = own(owner, id);
  if (!s) return;
  sessions.delete(id as number);
  try {
    s.pty.kill();
  } catch {
    /* already gone */
  }
}

/** On quit: every shell this app started. */
export function closeAllTerminals(): void {
  for (const [id, s] of sessions) {
    sessions.delete(id);
    try {
      s.pty.kill();
    } catch {
      /* already gone */
    }
  }
}
