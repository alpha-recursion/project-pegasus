/**
 * Open a project, a task's worktree, or a file in either, with another app on
 * this machine: VS Code, Explorer, or a terminal (docs/DESKTOP-PLAN.md, phase 5).
 *
 * The page is untrusted (plan, finding 9), so it never names a location on
 * disk. It names a *project*, optionally a *task*, and optionally a path
 * *relative* to that root. The root itself is read from the engine - the
 * repository a project was registered with, or the worktree PEGASUS recorded
 * for the task - and the joined path must stay inside it and exist. A page
 * that asks for `../../Windows/System32` gets a refusal, not a window.
 */

import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { shell } from "electron";

export type OpenApp = "editor" | "folder" | "terminal";

export interface OpenRequest {
  project: string;
  /** A task ref: open inside its worktree rather than the repository. */
  ref?: string;
  /** Relative to the root; omitted means the root itself. */
  path?: string;
}

export interface OpenResult {
  ok: boolean;
  /** Which app actually opened it, so the UI can say "opened in Explorer". */
  opened?: string;
  error?: string;
}

/** VS Code's own executable, found once. `code.cmd` is not spawned: a .cmd needs a shell. */
let codeExe: string | null | undefined;

export function findVSCode(): string | null {
  if (codeExe !== undefined) return codeExe;
  const candidates: string[] = [];
  if (process.platform === "win32") {
    const local = process.env.LOCALAPPDATA;
    if (local) candidates.push(path.join(local, "Programs", "Microsoft VS Code", "Code.exe"));
    for (const base of [process.env.ProgramFiles, process.env["ProgramFiles(x86)"]]) {
      if (base) candidates.push(path.join(base, "Microsoft VS Code", "Code.exe"));
    }
    // A custom install: `code.cmd` on PATH lives in <install>\bin.
    for (const dir of (process.env.PATH ?? "").split(path.delimiter)) {
      if (dir && fs.existsSync(path.join(dir, "code.cmd"))) candidates.push(path.join(dir, "..", "Code.exe"));
    }
  } else {
    for (const dir of (process.env.PATH ?? "").split(path.delimiter)) {
      if (dir) candidates.push(path.join(dir, "code"));
    }
  }
  codeExe = candidates.map((c) => path.resolve(c)).find((c) => fs.existsSync(c)) ?? null;
  return codeExe;
}

async function getJson<T>(origin: string, token: string, route: string): Promise<T> {
  const response = await fetch(origin + route, {
    headers: { authorization: `Bearer ${token}` },
    signal: AbortSignal.timeout(5_000),
  });
  if (!response.ok) throw new Error(`${route} answered ${response.status}`);
  return (await response.json()) as T;
}

/** The root a request is relative to, as the engine records it. */
export async function rootFor(origin: string, token: string, req: OpenRequest): Promise<string> {
  const p = encodeURIComponent(req.project);
  if (req.ref) {
    const detail = await getJson<{ workspace: { path: string } | null }>(
      origin, token, `/api/projects/${p}/tasks/${encodeURIComponent(req.ref)}`);
    if (!detail.workspace?.path) throw new Error(`${req.ref} has no worktree`);
    return detail.workspace.path;
  }
  const projects = await getJson<{ name: string; repo_path: string }[]>(origin, token, "/api/projects");
  const project = projects.find((x) => x.name === req.project);
  if (!project) throw new Error(`no project named ${req.project}`);
  return project.repo_path;
}

/** Join, then prove the result is still inside the root and exists. */
export function confine(root: string, relative?: string): string {
  const base = fs.realpathSync.native(path.resolve(root));
  if (!relative) return base;
  if (path.isAbsolute(relative)) throw new Error("a path must be relative to the project");
  const target = path.resolve(base, relative);
  if (!fs.existsSync(target)) throw new Error(`${relative} does not exist`);
  const real = fs.realpathSync.native(target);
  const inside = path.relative(base, real);
  if (inside.startsWith("..") || path.isAbsolute(inside)) throw new Error(`${relative} is outside the project`);
  return real;
}

function launch(command: string, args: string[], cwd?: string): void {
  const child = spawn(command, args, { cwd, detached: true, stdio: "ignore", windowsHide: false });
  child.on("error", () => undefined);
  child.unref();
}

function openTerminal(dir: string): string {
  if (process.platform === "win32") {
    const wt = process.env.LOCALAPPDATA && path.join(process.env.LOCALAPPDATA, "Microsoft", "WindowsApps", "wt.exe");
    if (wt && fs.existsSync(wt)) {
      launch(wt, ["-d", dir]);
      return "Windows Terminal";
    }
    // `start` gives the console its own window; the path is an argument, never shell text.
    launch("cmd.exe", ["/c", "start", "", "/d", dir, "cmd.exe"], dir);
    return "Command Prompt";
  }
  if (process.platform === "darwin") {
    launch("open", ["-a", "Terminal", dir]);
    return "Terminal";
  }
  launch("x-terminal-emulator", [], dir);
  return "terminal";
}

export async function openLocation(origin: string, token: string, req: OpenRequest, app: OpenApp): Promise<OpenResult> {
  try {
    if (typeof req?.project !== "string" || !req.project) throw new Error("no project given");
    if (req.ref !== undefined && typeof req.ref !== "string") throw new Error("bad task ref");
    if (req.path !== undefined && typeof req.path !== "string") throw new Error("bad path");
    const target = confine(await rootFor(origin, token, req), req.path);
    const isDir = fs.statSync(target).isDirectory();

    if (app === "editor") {
      const code = findVSCode();
      if (code) {
        launch(code, [target]);
        return { ok: true, opened: "VS Code" };
      }
      const error = await shell.openPath(target); // the default app for that file type
      return error ? { ok: false, error } : { ok: true, opened: "the default app" };
    }
    if (app === "folder") {
      if (isDir) {
        const error = await shell.openPath(target);
        return error ? { ok: false, error } : { ok: true, opened: "Explorer" };
      }
      shell.showItemInFolder(target);
      return { ok: true, opened: "Explorer" };
    }
    if (app === "terminal") {
      return { ok: true, opened: openTerminal(isDir ? target : path.dirname(target)) };
    }
    throw new Error(`unknown app ${String(app)}`);
  } catch (exc) {
    return { ok: false, error: exc instanceof Error ? exc.message : String(exc) };
  }
}
