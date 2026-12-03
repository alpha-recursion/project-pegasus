/**
 * The engine: `python -m pegasus dashboard`, started, watched and stopped.
 *
 * The shell never decides anything the engine decides (docs/DESKTOP-PLAN.md,
 * rule 1). This file only owns the process: which Python, which port, which
 * token, whether it is healthy, and how it stops.
 *
 * Two rules here are load-bearing:
 *
 * - **Stop the engine, never its tree.** Detached `pegasus run` agents are
 *   children of the engine by parent id. `taskkill /T` follows parent ids, so
 *   killing the tree would kill work the person expects to continue after the
 *   app quits. The graceful path is closing stdin and `POST /api/shutdown`;
 *   the last resort kills one pid.
 * - **The engine dies with us.** It is told our pid (`PEGASUS_SUPERVISOR_PID`)
 *   and shuts itself down when we exit, however we exit, rather than running
 *   forever on a port nobody knows. Not "watch your parent": on Windows the
 *   venv's `python.exe` is a launcher whose child is the real engine, so the
 *   engine's parent is the launcher. For the same reason the last-resort kill
 *   targets the pid the engine reports from /api/health, not the one we spawned.
 */

import { ChildProcess, spawn } from "node:child_process";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import crypto from "node:crypto";

export type EngineState = "stopped" | "starting" | "ready" | "failed";

export interface EngineStatus {
  state: EngineState;
  message: string;
  /** The most recent output lines, for the error screen. */
  log: string[];
}

const HEALTH_TIMEOUT_MS = 45_000;
const HEALTH_POLL_MS = 300;
const STOP_GRACE_MS = 8_000;
const LOG_LINES = 200;

/** Where the engine's Python lives. Development: the repository's own `.venv`. */
export function engineRoot(): string {
  return process.env.PEGASUS_ENGINE_DIR ?? path.resolve(__dirname, "..", "..");
}

interface Launch {
  command: string;
  args: string[];
  describe: string;
  cwd: string;
  env?: Record<string, string>;
}

/**
 * The engine an installed app ships (scripts/bundle-engine.mjs): a standalone
 * Python with Pegasus installed into it, and the dashboard beside it. Also
 * usable from a source checkout with PEGASUS_DESKTOP_ENGINE=bundled, to test
 * exactly what the installer will run.
 */
function bundledEngine(): string | null {
  const resources = (process as NodeJS.Process & { resourcesPath?: string }).resourcesPath;
  const candidates = [
    resources && path.join(resources, "engine"),
    process.env.PEGASUS_DESKTOP_ENGINE === "bundled" ? path.resolve(__dirname, "..", "build", "engine") : null,
  ].filter((c): c is string => !!c);
  return candidates.find((c) => fs.existsSync(path.join(c, "python"))) ?? null;
}

function resolveLaunch(root: string, port: number, workDir: string): Launch {
  const dashboard = [
    "-m", "pegasus", "dashboard",
    "--host", "127.0.0.1",
    "--port", String(port),
  ];
  const bundled = bundledEngine();
  if (bundled) {
    const python = process.platform === "win32"
      ? path.join(bundled, "python", "python.exe")
      : path.join(bundled, "python", "bin", "python3");
    return {
      command: python,
      args: dashboard,
      describe: `bundled engine ${python}`,
      // Not the install folder: nothing the engine runs should treat Program
      // Files as its working directory.
      cwd: workDir,
      env: { PEGASUS_UI_DIST: path.join(bundled, "web-dist") },
    };
  }
  // The venv's own interpreter, not `uv run`: `sys.executable` must be a real
  // Python for the scope hook and every detached run, which start themselves as
  // `sys.executable -m pegasus` (plan, finding 2). It also leaves one process to
  // stop instead of a uv wrapper in front of it.
  const venvPython = process.platform === "win32"
    ? path.join(root, ".venv", "Scripts", "python.exe")
    : path.join(root, ".venv", "bin", "python");
  if (fs.existsSync(venvPython)) {
    return { command: venvPython, args: dashboard, describe: venvPython, cwd: root };
  }
  return {
    command: "uv",
    args: ["run", "--project", root, "--extra", "ui", "--extra", "chat", "python", ...dashboard],
    describe: "uv run (no .venv found)",
    cwd: root,
  };
}

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      const port = typeof address === "object" && address ? address.port : 0;
      server.close(() => (port ? resolve(port) : reject(new Error("no free port"))));
    });
  });
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

export class Engine extends EventEmitter {
  readonly token = crypto.randomBytes(32).toString("base64url");
  port = 0;
  private child: ChildProcess | null = null;
  /** The interpreter actually serving, as reported by /api/health. */
  private enginePid: number | null = null;
  private stopping = false;
  private lines: string[] = [];
  private logFile: string;
  status: EngineStatus = { state: "stopped", message: "", log: [] };

  constructor(logDir: string, private readonly workDir: string) {
    super();
    fs.mkdirSync(logDir, { recursive: true });
    this.logFile = path.join(logDir, "engine.log");
  }

  get origin(): string {
    return `http://127.0.0.1:${this.port}`;
  }

  /** The one-time link the window opens; the engine swaps it for a cookie. */
  get loginUrl(): string {
    return `${this.origin}/?token=${encodeURIComponent(this.token)}`;
  }

  private setStatus(state: EngineState, message: string): void {
    this.status = { state, message, log: this.lines.slice(-40) };
    this.emit("status", this.status);
  }

  private record(chunk: Buffer | string): void {
    // The dashboard prints its login link, which carries the token. Redacted
    // before it reaches the log file, the error screen or a pasted log - a
    // token on disk is a login anybody who can read the file can use.
    const text = chunk.toString().split(this.token).join("<token>");
    fs.appendFile(this.logFile, text, () => undefined);
    for (const line of text.split(/\r?\n/)) {
      if (line.trim()) this.lines.push(line);
    }
    if (this.lines.length > LOG_LINES) this.lines.splice(0, this.lines.length - LOG_LINES);
  }

  async start(): Promise<void> {
    if (this.child) return;
    this.stopping = false;
    this.lines = [];
    this.port = await freePort();
    const root = engineRoot();
    const launch = resolveLaunch(root, this.port, this.workDir);
    this.setStatus("starting", "Starting the engine…");
    this.record(`\n--- ${new Date().toISOString()} starting ${launch.describe} on port ${this.port}\n`);

    const inherited = { ...process.env };
    if (launch.env) {
      // The bundled interpreter must import only what was installed into it. A
      // PYTHONPATH or PYTHONHOME the person set for their own work would point
      // it at other packages - including, possibly, another copy of pegasus
      // that the scope hook would then run instead.
      for (const name of ["PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTHONSTARTUP"]) delete inherited[name];
    }
    const child = spawn(launch.command, launch.args, {
      cwd: launch.cwd,
      windowsHide: true,
      stdio: ["ignore", "pipe", "pipe"],
      env: {
        ...inherited,
        ...launch.env,
        // Through the environment, never argv: every process on the machine can
        // read another's command line.
        PEGASUS_DASHBOARD_TOKEN: this.token,
        PEGASUS_SUPERVISOR_PID: String(process.pid),
        PYTHONUNBUFFERED: "1",
        PYTHONIOENCODING: "utf-8",
      },
    });
    this.child = child;
    child.stdout?.on("data", (d) => this.record(d));
    child.stderr?.on("data", (d) => this.record(d));
    child.on("error", (err) => {
      this.record(`failed to start: ${err.message}\n`);
    });
    child.on("exit", (code, signal) => {
      this.child = null;
      this.record(`--- engine exited (code ${code ?? "none"}${signal ? `, ${signal}` : ""})\n`);
      if (this.stopping) {
        this.setStatus("stopped", "The engine stopped.");
      } else {
        this.setStatus("failed", `The engine stopped unexpectedly (exit code ${code ?? "none"}).`);
        this.emit("crashed");
      }
    });

    await this.waitHealthy(child);
  }

  private async waitHealthy(child: ChildProcess): Promise<void> {
    const deadline = Date.now() + HEALTH_TIMEOUT_MS;
    while (Date.now() < deadline) {
      if (this.child !== child) return; // exited; the exit handler reported it
      try {
        const response = await fetch(`${this.origin}/api/health`, {
          headers: { authorization: `Bearer ${this.token}` },
          signal: AbortSignal.timeout(2_000),
        });
        if (response.ok) {
          const body = (await response.json()) as { pid?: number };
          this.enginePid = typeof body.pid === "number" ? body.pid : null;
          this.setStatus("ready", "Ready");
          return;
        }
      } catch {
        // not listening yet
      }
      await sleep(HEALTH_POLL_MS);
    }
    await this.stop();
    // After stop(), whose exit handler reports a plain "stopped".
    this.setStatus("failed", "The engine did not become ready within 45 seconds.");
  }

  /** Graceful first (/api/shutdown runs the engine's own shutdown); then single pids. */
  async stop(): Promise<void> {
    const child = this.child;
    if (!child) return;
    this.stopping = true;
    const exited = new Promise<void>((resolve) => child.once("exit", () => resolve()));
    try {
      await fetch(`${this.origin}/api/shutdown`, {
        method: "POST",
        headers: { authorization: `Bearer ${this.token}` },
        signal: AbortSignal.timeout(2_000),
      });
    } catch {
      // not answering; fall through to the deadline
    }
    const timedOut = await Promise.race([exited.then(() => false), sleep(STOP_GRACE_MS).then(() => true)]);
    if (timedOut && this.child === child) {
      this.record("--- engine did not stop in time; killing it (its agents are left running)\n");
      // Single pids, never the tree (see the header): the interpreter that is
      // serving, then the launcher we spawned in front of it.
      for (const pid of [this.enginePid, child.pid]) {
        if (!pid) continue;
        try {
          process.kill(pid);
        } catch {
          // already gone
        }
      }
      await Promise.race([exited, sleep(2_000)]);
    }
    this.enginePid = null;
  }
}
