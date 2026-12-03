/**
 * The only bridge between a page and the desktop shell.
 *
 * The window shows a page served over HTTP by a local process. If that page
 * could reach Node.js, a script injected into it could run anything on the
 * machine (plan, finding 9). So the page runs sandboxed with context isolation,
 * and gets exactly this small, fixed object - no ipcRenderer, no require.
 * Every feature is a named function here, never a generic channel, and the
 * main process validates every argument again.
 */

import { contextBridge, ipcRenderer, webUtils } from "electron";

type Status = { state: string; message: string; log: string[] };
type OpenApp = "editor" | "folder" | "terminal";
type OpenRequest = { project: string; ref?: string; path?: string };
type OpenResult = { ok: boolean; opened?: string; error?: string };

contextBridge.exposeInMainWorld("pegasusDesktop", {
  platform: process.platform,
  engineStatus: (): Promise<Status> => ipcRenderer.invoke("engine:status"),
  restartEngine: (): Promise<void> => ipcRenderer.invoke("engine:restart"),
  onEngineStatus: (listener: (status: Status) => void): void => {
    ipcRenderer.on("engine:status", (_event, status: Status) => listener(status));
  },
  /** Colours for the native window buttons, so they match the page's theme. */
  setTitleBarColors: (color: string, symbolColor: string): Promise<void> =>
    ipcRenderer.invoke("window:title-bar-colors", color, symbolColor),
  /** The native folder dialog. Resolves to the chosen path, or null if cancelled. */
  pickFolder: (title?: string): Promise<string | null> => ipcRenderer.invoke("dialog:pick-folder", title),
  /**
   * Where a dropped file lives on disk, or "" if it has no path (pasted, or made
   * in the page). Only a File the person dropped or picked can be asked about,
   * so a page cannot use this to name an arbitrary location.
   */
  pathForFile: (file: File): string => webUtils.getPathForFile(file),
  /** Open a project, a task's worktree, or a file inside either, with another app. */
  open: (request: OpenRequest, app: OpenApp): Promise<OpenResult> => ipcRenderer.invoke("open:location", request, app),
  /** "VS Code" when it is installed, else null (the default app is used). */
  editorName: (): Promise<string | null> => ipcRenderer.invoke("open:editor-name"),
  /** The app's own preferences: global shortcut, start with Windows, notifications. */
  settings: (): Promise<unknown> => ipcRenderer.invoke("desktop:settings"),
  /** Change some of them; resolves to the settings as now applied. */
  updateSettings: (patch: Record<string, unknown>): Promise<unknown> => ipcRenderer.invoke("desktop:settings:set", patch),
  /**
   * A shell in the project's folder (the chat's Terminal pane). The page names
   * the project; the shell decides the folder and the program. Output reaches
   * only the window that opened it.
   */
  terminal: {
    open: (project: string, cols: number, rows: number): Promise<{ ok: boolean; id?: number; error?: string; shell?: string }> =>
      ipcRenderer.invoke("terminal:open", project, cols, rows),
    write: (id: number, data: string): void => ipcRenderer.send("terminal:write", id, data),
    resize: (id: number, cols: number, rows: number): void => ipcRenderer.send("terminal:resize", id, cols, rows),
    close: (id: number): void => ipcRenderer.send("terminal:close", id),
    onData: (listener: (id: number, data: string) => void): void => {
      ipcRenderer.on("terminal:data", (_event, id: number, data: string) => listener(id, data));
    },
    onExit: (listener: (id: number, code: number) => void): void => {
      ipcRenderer.on("terminal:exit", (_event, id: number, code: number) => listener(id, code));
    },
  },
});
