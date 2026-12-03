/**
 * The PEGASUS desktop shell (docs/DESKTOP-PLAN.md, phases 2-6).
 *
 * A native window around the dashboard the engine already serves. The shell
 * owns the window, the engine process and OS integration - nothing else.
 * Every lifecycle decision stays in `pegasus/`.
 */

import { app, BrowserWindow, dialog, globalShortcut, ipcMain, nativeTheme, Notification, session, shell } from "electron";
import path from "node:path";
import { linkInArgv, pathForLink, SCHEME } from "./deeplink";
import { Engine } from "./engine";
import { DEFAULTS, DesktopSettings, loadSettings, mergeSettings, readState, saveSettings, writeState } from "./prefs";

const HIDDEN_FLAG = "--hidden";
import { findVSCode, OpenApp, openLocation, OpenRequest } from "./open";
import { closeAllTerminals, closeTerminal, openTerminal, resizeTerminal, writeTerminal } from "./terminal";
import { ICON_PATH, PegasusTray } from "./tray";
import { StatusRow, Watcher } from "./watcher";

const APP_ID = "dev.pegasus.desktop";
const STATUS_PAGE = path.join(__dirname, "..", "static", "status.html");
const PRELOAD = path.join(__dirname, "preload.js");

/** Automatic restarts allowed inside one minute before we stop and show the log. */
const MAX_RESTARTS_PER_MINUTE = 3;

let win: BrowserWindow | null = null;
let engine: Engine;
let watcher: Watcher;
let tray: PegasusTray | null = null;
let quitting = false;
const restarts: number[] = [];

/** Notifications raised at once before the rest are summarized in one. */
const MAX_NOTIFICATIONS = 3;

let settings: DesktopSettings = DEFAULTS;
let shortcutError: string | null = null;
/** Started by Windows at login: stay in the tray rather than open a window over the desktop. */
const startHidden = process.argv.includes(HIDDEN_FLAG);
/** A `pegasus://` link that arrived before the engine was ready to show it. */
let pendingLink: string | null = linkInArgv(process.argv);
let shownOnce = false;

// One app, one engine. A second launch focuses the first instead of starting a
// second engine against the same database - and on Windows a clicked
// `pegasus://` link *is* a second launch, carrying the link in its argv.
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", (_event, argv) => {
    const link = linkInArgv(argv);
    if (link) handleLink(link);
    else openWindow();
  });
  // macOS delivers links as an event rather than an argument.
  app.on("open-url", (event, url) => {
    event.preventDefault();
    handleLink(url);
  });
  app.whenReady().then(boot);
}

// Windows notifications are attributed by this id, not by the exe name (plan, finding 7).
app.setAppUserModelId(APP_ID);

function redact(url: string): string {
  return url.replace(/token=[^&]+/, "token=<token>");
}

/** Shell diagnostics, to stdout. Never a URL with the token in it. */
function log(message: string): void {
  console.log(`[pegasus-desktop] ${new Date().toISOString()} ${message}`);
}

function isEngineUrl(url: string): boolean {
  try {
    return new URL(url).origin === engine.origin;
  } catch {
    return false;
  }
}

function isStatusPage(url: string): boolean {
  try {
    const u = new URL(url);
    return u.protocol === "file:" && path.normalize(decodeURIComponent(u.pathname).replace(/^\/(\w:)/, "$1")) === path.normalize(STATUS_PAGE);
  } catch {
    return false;
  }
}

function lockDown(): void {
  // Every permission is refused except one, added by name for one feature: the
  // microphone (audio only, never the camera) for the engine's own page, so the
  // composer's mic can record. Speech is transcribed by the engine on this
  // machine (pegasus/voice.py). Anything else is added the same way, never by default.
  const microphoneOnly = (permission: string, origin: string, mediaTypes: readonly string[] | undefined) =>
    permission === "media" && isEngineUrl(origin) && (mediaTypes ?? []).length > 0 && (mediaTypes ?? []).every((t) => t === "audio");
  session.defaultSession.setPermissionRequestHandler((_wc, permission, callback, details) => {
    const media = (details as { mediaTypes?: string[]; requestingUrl?: string }) ?? {};
    callback(microphoneOnly(permission, media.requestingUrl ?? "", media.mediaTypes));
  });
  session.defaultSession.setPermissionCheckHandler((_wc, permission, requestingOrigin, details) => {
    const mediaType = (details as { mediaType?: string })?.mediaType;
    return microphoneOnly(permission, requestingOrigin, mediaType ? [mediaType] : undefined);
  });

  app.on("web-contents-created", (_event, contents) => {
    // The window may show our status page and the engine's origin. Anything else
    // a link points at opens in the person's own browser, where it belongs.
    contents.on("will-navigate", (event, url) => {
      if (isEngineUrl(url) || isStatusPage(url)) return;
      log(`navigation to another origin sent to the browser: ${redact(url)}`);
      event.preventDefault();
      openExternally(url);
    });
    contents.setWindowOpenHandler(({ url }) => {
      openExternally(url);
      return { action: "deny" };
    });
    contents.on("will-attach-webview", (event) => event.preventDefault());
  });
}

function openExternally(url: string): void {
  try {
    const { protocol } = new URL(url);
    if (protocol === "https:" || protocol === "http:" || protocol === "mailto:") {
      void shell.openExternal(url);
    }
  } catch {
    // not a URL; ignore
  }
}

/**
 * The title bar is the web app's own top bar (phase 3). The native frame is
 * hidden, but the window buttons stay Windows' own through `titleBarOverlay`:
 * drawing them in HTML would lose the Windows 11 snap-layout flyout on the
 * maximize button, and every native hover/press nuance with it.
 *
 * The height matches `--topbar-h` in web/src/styles/tokens.css, and the colours
 * match the page's `--bg` and `--text` - the page sends its real values when
 * its theme is known or changes (`setTitleBarColors`), so these are only the
 * first paint before it does.
 */
const TITLE_BAR_HEIGHT = 52;
const FIRST_PAINT = nativeTheme.shouldUseDarkColors
  ? { color: "#0d0d10", symbolColor: "#ececf0" }
  : { color: "#f6f6f8", symbolColor: "#18181c" };

const HEX = /^#[0-9a-f]{6}$/i;

function createWindow(): BrowserWindow {
  const window = new BrowserWindow({
    width: 1400,
    height: 900,
    minWidth: 900,
    minHeight: 600,
    title: "Pegasus",
    icon: ICON_PATH,
    show: false,
    autoHideMenuBar: true,
    titleBarStyle: "hidden",
    titleBarOverlay: { ...FIRST_PAINT, height: TITLE_BAR_HEIGHT },
    backgroundColor: FIRST_PAINT.color,
    webPreferences: {
      preload: PRELOAD,
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      webSecurity: true,
      spellcheck: true,
    },
  });
  // The first window of a login launch stays in the tray; every later one shows.
  const stayHidden = startHidden && !shownOnce;
  shownOnce = true;
  window.once("ready-to-show", () => {
    if (!stayHidden) window.show();
  });
  // Closing the window hides it to the tray (phase 4): PEGASUS supervises work
  // that runs for hours, and closing a window is not a decision to stop
  // watching it. Quitting is the tray's "Quit Pegasus", which asks first.
  window.on("close", (event) => {
    if (quitting) return;
    event.preventDefault();
    window.hide();
    if (!readState().trayHintShown) {
      writeState({ trayHintShown: true });
      notify("Pegasus is still running", "It's in the tray by the clock. Use Quit Pegasus there to close it.");
    }
  });
  window.on("closed", () => {
    log("window closed");
    win = null;
  });
  window.webContents.on("did-fail-load", (_e, code, description, url) =>
    log(`load failed (${code} ${description}) ${redact(url)}`));
  window.webContents.on("render-process-gone", (_e, details) =>
    log(`renderer gone: ${details.reason} (exit ${details.exitCode})`));
  return window;
}

function showStatus(): void {
  if (win && !isStatusPage(win.webContents.getURL())) void win.loadFile(STATUS_PAGE);
}

async function startEngine(): Promise<void> {
  showStatus();
  watcher?.reset();
  await engine.start();
  if (engine.status.state === "ready" && win) {
    // The one-time login link: the engine answers with a cookie and a redirect
    // that takes the token back out of the URL.
    await win.loadURL(engine.loginUrl);
  }
}

/** Bring the window back from the tray, optionally on one dashboard path. */
function openWindow(pathname?: string): void {
  if (!win) {
    win = createWindow();
    void (engine.status.state === "ready" ? win.loadURL(engine.origin + (pathname ?? "/")) : win.loadFile(STATUS_PAGE));
  } else if (pathname && engine.status.state === "ready") {
    void win.loadURL(engine.origin + pathname);
  }
  if (win.isMinimized()) win.restore();
  win.show();
  // Windows refuses a plain focus() to a window coming back from hidden: it
  // shows, but keyboard focus stays where it was, so the shortcut's second
  // press found it "not focused" and brought it forward again instead of
  // putting it away. Briefly topmost is the accepted way to take the foreground
  // after a user action (a hotkey, a tray click, a notification click).
  win.setAlwaysOnTop(true);
  win.moveTop();
  win.focus();
  win.setAlwaysOnTop(false);
}

function taskPath(row: StatusRow): string {
  return `/p/${encodeURIComponent(row.project)}/tasks/${encodeURIComponent(row.ref)}`;
}

function notify(title: string, body: string, onClick?: () => void): void {
  if (!Notification.isSupported()) return;
  const notification = new Notification({ title, body, icon: ICON_PATH });
  if (onClick) notification.on("click", onClick);
  // Whether Windows accepted it. Do Not Disturb still accepts (it files the toast
  // in the notification centre without showing it); `failed` is a real refusal.
  notification.on("show", () => log(`notification shown: ${title}`));
  notification.on("failed", (_e, error) => log(`notification failed: ${title}: ${error}`));
  notification.show();
}

/** Open what a `pegasus://` link names, or queue it until the engine can serve it. */
function handleLink(raw: string): void {
  const target = pathForLink(raw);
  if (target === null) return;
  log(`link: ${target}`);
  if (!engine || engine.status.state !== "ready") {
    pendingLink = raw;
    openWindow();
    return;
  }
  openWindow(target);
}

/** The global shortcut: bring PEGASUS forward on the chat, or put it away again. */
function toggleFromShortcut(): void {
  if (win && win.isVisible() && win.isFocused()) {
    win.hide();
    return;
  }
  let target: string | undefined;
  try {
    const { pathname } = new URL(win?.webContents.getURL() ?? "");
    const match = pathname.match(/^\/p\/([^/]+)\/(chat)?/);
    // Already in a chat: just come forward, without reloading the page under it.
    if (match && !match[2]) target = `/p/${match[1]}/chat`;
  } catch {
    // no page yet
  }
  openWindow(target);
}

/** Electron runs from the repository in development, so the app's path is an argument. */
function launchArgs(extra: string[]): string[] {
  return app.isPackaged ? extra : [app.getAppPath(), ...extra];
}

function applyShortcut(): void {
  globalShortcut.unregisterAll();
  shortcutError = null;
  if (!settings.shortcut) return;
  try {
    if (!globalShortcut.register(settings.shortcut, toggleFromShortcut)) {
      // Windows gives no reason, but the usual one is that another app holds it.
      shortcutError = `${settings.shortcut} is already in use by another app`;
    }
  } catch {
    shortcutError = `${settings.shortcut} is not a shortcut this app understands`;
  }
  if (shortcutError) log(`shortcut: ${shortcutError}`);
}

function applyLoginItem(): void {
  app.setLoginItemSettings({ openAtLogin: settings.openAtLogin, path: process.execPath, args: launchArgs([HIDDEN_FLAG]) });
}

/**
 * Register `pegasus://` with the OS - only when asked, for testing a source
 * run. An installed build is registered by its installer (`protocols` in
 * package.json), which also removes the registration on uninstall; registering
 * again at runtime would leave a key behind that nothing cleans up. A
 * development run is never registered by default, or every link on this
 * machine would point at electron.exe in a source tree.
 */
function registerLinks(): void {
  if (process.env.PEGASUS_DESKTOP_REGISTER_PROTOCOL !== "1") return;
  app.setAsDefaultProtocolClient(SCHEME, process.execPath, launchArgs([]));
}

interface DoctorCheck { key: string; label: string; ok: boolean; required: boolean; detail: string; fix: string }

/**
 * Run the system check once per launch, in the background (plan, finding 11),
 * and speak up only when something *required* fails. The hook gets its own
 * words: if it cannot launch, Claude Code chats would write with no boundary
 * at all, and that is not a thing to leave in a settings page.
 */
async function checkMachine(): Promise<void> {
  if (engine.status.state !== "ready") return;
  let report: { checks: DoctorCheck[]; ready: boolean };
  try {
    const response = await fetch(`${engine.origin}/api/doctor`, {
      headers: { authorization: `Bearer ${engine.token}` },
      signal: AbortSignal.timeout(120_000),
    });
    if (!response.ok) return;
    report = (await response.json()) as { checks: DoctorCheck[]; ready: boolean };
  } catch {
    return;
  }
  const failed = report.checks.filter((c) => c.required && !c.ok);
  log(`system check: ${failed.length ? `failed ${failed.map((c) => c.key).join(", ")}` : "ready"}`);
  if (!failed.length) return;
  const hook = failed.some((c) => c.key === "hook");
  const { response } = await dialog.showMessageBox({
    type: hook ? "error" : "warning",
    title: "Pegasus system check",
    message: hook
      ? "The write-boundary hook could not start. Don't use Claude Code chats until this is fixed: their writes would not be checked."
      : "Something Pegasus needs is missing on this computer.",
    detail: failed.map((c) => `${c.label}: ${c.detail}${c.fix ? `\n  ${c.fix}` : ""}`).join("\n\n"),
    buttons: ["Open system check", "Later"],
    defaultId: 0,
    cancelId: 1,
  });
  if (response === 0) {
    let project = "";
    try {
      project = new URL(win?.webContents.getURL() ?? "").pathname.match(/^\/p\/([^/]+)/)?.[1] ?? "";
    } catch {
      // no page yet
    }
    openWindow(project ? `/p/${project}/settings/desktop` : undefined);
  }
}

function settingsView() {
  return {
    ...settings,
    defaults: DEFAULTS,
    shortcutError,
    shortcutActive: !!settings.shortcut && !shortcutError,
    openAtLoginActual: app.getLoginItemSettings({ path: process.execPath, args: launchArgs([HIDDEN_FLAG]) }).openAtLogin,
    linksRegistered: app.isDefaultProtocolClient(SCHEME, process.execPath, launchArgs([])),
  };
}

function announce(rows: StatusRow[]): void {
  if (!settings.notifications) {
    log(`attention: ${rows.map((r) => r.ref).join(", ")} (notifications turned off)`);
    return;
  }
  // Someone already looking at PEGASUS sees it on the dashboard; a toast on top
  // of the screen that shows the same thing is noise.
  if (win && win.isVisible() && win.isFocused()) {
    log(`attention: ${rows.map((r) => r.ref).join(", ")} (window focused; no notification)`);
    return;
  }
  log(`attention: notifying ${rows.map((r) => r.ref).join(", ")}`);
  for (const row of rows.slice(0, MAX_NOTIFICATIONS)) {
    notify(`${row.ref} needs you`, `${row.title}\n${row.reason ?? row.state}`, () => openWindow(taskPath(row)));
  }
  if (rows.length > MAX_NOTIFICATIONS) {
    const rest = rows.length - MAX_NOTIFICATIONS;
    notify(`${rest} more task${rest === 1 ? "" : "s"} need you`, "Open the Review queue to see them.", () => openWindow());
  }
}

async function pauseAll(): Promise<void> {
  const count = watcher.status.active.length;
  if (!count) return;
  const { response } = await dialog.showMessageBox({
    type: "question",
    title: "Pause all active tasks",
    message: `Pause ${count} active task${count === 1 ? "" : "s"}?`,
    detail: "Each agent stops at a safe point, its work is committed and checkpointed, and the task can be resumed later.",
    buttons: ["Pause all", "Cancel"],
    defaultId: 0,
    cancelId: 1,
  });
  if (response !== 0) return;
  const result = await watcher.pauseAll();
  log(`pause all: ${result.accepted}/${result.asked} accepted${result.failed.length ? `, refused: ${result.failed.join(", ")}` : ""}`);
  if (result.failed.length) {
    notify("Some tasks were not paused", `${result.failed.join(", ")} could not be paused. Open them to see why.`, () => openWindow());
  }
}

/**
 * Quit from the tray. Agents are detached and keep running after the app
 * quits (plan, rule 3) - which is right, but surprising unless it is said.
 */
async function requestQuit(): Promise<void> {
  const count = watcher?.status.active.length ?? 0;
  if (count > 0) {
    const them = count === 1 ? "it" : "them";
    const { response } = await dialog.showMessageBox({
      type: "warning",
      title: "Quit Pegasus",
      message: `${count} task${count === 1 ? " is" : "s are"} still running.`,
      detail: `Agents keep working after Pegasus quits, and you'll see the results next time you open it. Pause ${them} instead if you want ${them} to stop.`,
      buttons: [`Quit, keep ${them} running`, `Pause ${them}, then quit`, "Cancel"],
      defaultId: 0,
      cancelId: 2,
    });
    if (response === 2) return;
    if (response === 1) {
      const result = await watcher.pauseAll();
      log(`pause before quit: ${result.accepted}/${result.asked} accepted`);
    }
  }
  app.quit();
}

function onCrash(): void {
  if (quitting) return;
  const now = Date.now();
  while (restarts.length && now - restarts[0] > 60_000) restarts.shift();
  showStatus();
  if (restarts.length >= MAX_RESTARTS_PER_MINUTE) return; // the status page shows the log and a Restart button
  restarts.push(now);
  void startEngine();
}

async function boot(): Promise<void> {
  engine = new Engine(app.getPath("logs"), app.getPath("userData"));
  lockDown();

  engine.on("status", (status) => {
    log(`engine ${status.state}: ${status.message}`);
    win?.webContents.send("engine:status", status);
  });
  engine.on("crashed", onCrash);

  ipcMain.handle("engine:status", () => engine.status);
  ipcMain.handle("window:title-bar-colors", (event, color: unknown, symbolColor: unknown) => {
    // The page is untrusted (plan, finding 9): accept two plain hex colours and
    // nothing else, and only for the window that asked.
    if (typeof color !== "string" || typeof symbolColor !== "string") return;
    if (!HEX.test(color) || !HEX.test(symbolColor)) return;
    const window = BrowserWindow.fromWebContents(event.sender);
    window?.setTitleBarOverlay({ color, symbolColor, height: TITLE_BAR_HEIGHT });
    window?.setBackgroundColor(color);
  });
  ipcMain.handle("dialog:pick-folder", async (event, title: unknown) => {
    // A real folder dialog, in front of the window that asked - replacing the
    // engine's tkinter picker, which opened behind it (plan, finding 6).
    const window = BrowserWindow.fromWebContents(event.sender);
    const options = {
      title: typeof title === "string" && title.length < 120 ? title : "Choose a folder",
      properties: ["openDirectory" as const],
    };
    const result = window ? await dialog.showOpenDialog(window, options) : await dialog.showOpenDialog(options);
    return result.canceled ? null : result.filePaths[0] ?? null;
  });
  ipcMain.handle("open:location", (_event, request: OpenRequest, target: OpenApp) => {
    if (target !== "editor" && target !== "folder" && target !== "terminal") return { ok: false, error: "unknown app" };
    if (engine.status.state !== "ready") return { ok: false, error: "the engine is not running" };
    return openLocation(engine.origin, engine.token, request, target);
  });
  ipcMain.handle("open:editor-name", () => (findVSCode() ? "VS Code" : null));
  // The chat's Terminal pane (src/terminal.ts): the page names a project; the
  // folder, program and arguments are decided here.
  ipcMain.handle("terminal:open", (event, project: unknown, cols: unknown, rows: unknown) => {
    if (engine.status.state !== "ready") return { ok: false, error: "the engine is not running" };
    return openTerminal(engine.origin, engine.token, event.sender, project, cols, rows);
  });
  ipcMain.on("terminal:write", (event, id: unknown, data: unknown) => writeTerminal(event.sender, id, data));
  ipcMain.on("terminal:resize", (event, id: unknown, cols: unknown, rows: unknown) => resizeTerminal(event.sender, id, cols, rows));
  ipcMain.on("terminal:close", (event, id: unknown) => closeTerminal(event.sender, id));
  ipcMain.handle("desktop:settings", () => settingsView());
  ipcMain.handle("desktop:settings:set", (_event, patch: unknown) => {
    const next = mergeSettings(settings, patch);
    const loginChanged = next.openAtLogin !== settings.openAtLogin;
    settings = next;
    saveSettings(settings);
    applyShortcut();
    if (loginChanged) applyLoginItem();
    return settingsView();
  });
  ipcMain.handle("engine:restart", async () => {
    restarts.length = 0;
    await engine.stop();
    await startEngine();
  });

  watcher = new Watcher(() => engine.origin, engine.token);
  tray = new PegasusTray({
    open: () => openWindow(),
    openTask: (row) => openWindow(taskPath(row)),
    pauseAll: () => void pauseAll(),
    quit: () => void requestQuit(),
  });
  watcher.on("status", (status) => tray?.update(status));
  watcher.on("attention", announce);

  if (process.env.PEGASUS_DESKTOP_DEBUG === "1") {
    // Development only: lets a test drive the tray through the main-process
    // inspector, because a native tray menu cannot be read back from Electron.
    (globalThis as Record<string, unknown>).__pegasus = { watcher, tray: () => tray?.labels, openWindow, requestQuit };
  }

  settings = loadSettings();
  applyShortcut();
  registerLinks();

  win = createWindow();
  await startEngine();
  watcher.start();
  if (pendingLink) {
    const link = pendingLink;
    pendingLink = null;
    handleLink(link);
  }
  void checkMachine();

  app.on("activate", () => openWindow());
}

app.on("window-all-closed", () => {
  // Only reached while quitting: closing the window hides it to the tray.
});

app.on("will-quit", () => closeAllTerminals());

app.on("before-quit", (event) => {
  if (quitting || !engine) return;
  log("quitting: stopping the engine");
  quitting = true;
  event.preventDefault();
  watcher?.stop();
  tray?.destroy();
  globalShortcut.unregisterAll();
  engine.stop().finally(() => app.exit(0));
});
