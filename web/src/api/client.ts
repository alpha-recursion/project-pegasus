import type {
  AccountStatus, ActionResult, ActivityView, Adapter, AdoptPreview, AdoptResult, AgentRow, AttentionItem, BlockedView, BrowseView, ConversationInsights, DoctorReport, LoginView,
  ChecksRun, ContextItem, DetectedConfig, DiffView, GraphView, Handoff, LogFacets, LogPage,
  Memory, MemoryView, ModelInfo, Overview, PlanUsage, Project, ProjectConfig, ScheduleView,
  SettingsView, Task, TaskDetail, TaskFeed, TaskFile, TaskPrompt, TaskState, Thread,
  ThreadContext, ThreadDetail, ThreadFile, ThreadScope, Budget, Checkpoint, WorkingTreeSummary, FileListing, FileContent,
  CoachAnswer, CoachResult, CoachReview, CoachStatus, VoiceStatus, FallbackView,
} from "./types";
import type { PermissionMode, PermissionRequest, ProjectBackup, ProjectRemoval } from "./types";
import { activeTier } from "../lib/tier";

/** An error the backend chose to explain. `detail` is written for people;
 *  `extra` carries whatever else a structured refusal named (e.g. `task_ref`). */
export class ApiError extends Error {
  constructor(public status: number, public detail: string, public extra: Record<string, unknown> = {}) {
    super(detail);
  }
}

/**
 * Every request says which tier the window is in. The backend ignores it for
 * any route that names a project - a project's own tier always wins - and uses
 * it for the rest (the project list, models, accounts, usage, settings).
 */
function withTier(path: string): string {
  if (!path.startsWith("/api/") || /[?&]tier=/.test(path)) return path;
  return `${path}${path.includes("?") ? "&" : "?"}tier=${activeTier()}`;
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(withTier(path), {
      method,
      headers: body === undefined ? undefined : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, "Can't reach the Pegasus backend. Is `pegasus dashboard` running?");
  }
  const text = await response.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }
  if (!response.ok) {
    const detail = describeDetail(data);
    if (!detail && response.status >= 500) {
      // No explanation from the backend: usually it isn't running and a proxy answered for it.
      throw new ApiError(0, `The Pegasus backend didn't answer (HTTP ${response.status}). Is \`pegasus dashboard\` running?`);
    }
    throw new ApiError(response.status, detail ?? `${response.status} ${response.statusText}`, structuredDetail(data));
  }
  return data as T;
}

/** A refusal that names more than a sentence: `{detail: {message, ...}}`. */
function structuredDetail(data: unknown): Record<string, unknown> {
  const detail = data && typeof data === "object" ? (data as { detail?: unknown }).detail : null;
  return detail && typeof detail === "object" && !Array.isArray(detail) ? (detail as Record<string, unknown>) : {};
}

function describeDetail(data: unknown): string | null {
  if (!data || typeof data !== "object") return typeof data === "string" && data ? data : null;
  const detail = (data as { detail?: unknown }).detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object" && !Array.isArray(detail) && typeof (detail as { message?: unknown }).message === "string") {
    return (detail as { message: string }).message;
  }
  if (Array.isArray(detail)) {
    // FastAPI validation errors: [{loc, msg}]
    return detail
      .map((d) => (d && typeof d === "object" && "msg" in d ? String((d as { msg: unknown }).msg) : String(d)))
      .join("; ");
  }
  return null;
}

const get = <T>(path: string) => request<T>("GET", path);
const post = <T>(path: string, body: unknown = {}) => request<T>("POST", path, body);
const del = <T>(path: string) => request<T>("DELETE", path);
const patch = <T>(path: string, body: unknown = {}) => request<T>("PATCH", path, body);

const enc = encodeURIComponent;
const p = (project: string) => `/api/projects/${enc(project)}`;

function qs(params: Record<string, string | number | boolean | null | undefined>): string {
  const parts = Object.entries(params)
    .filter(([, v]) => v !== undefined && v !== null && v !== "")
    .map(([k, v]) => `${enc(k)}=${enc(String(v))}`);
  return parts.length ? `?${parts.join("&")}` : "";
}

export interface CreateTaskBody {
  title: string;
  objective?: string;
  scope?: string[];
  read_scope?: string[];
  depends_on?: string[];
  risk?: "LOW" | "MEDIUM" | "HIGH";
  max_runtime?: number;
  max_retries?: number;
  max_tokens?: number;
  max_cost?: number;
  context?: string[];
}

export interface RegisterAgentBody {
  name: string;
  adapter: string;
  provider?: string;
  account?: string;
  max_concurrent?: number;
  daily_tokens?: number;
  config_dir?: string;
}

export const api = {
  health: () => get<{ ok: boolean; db: string; exists: boolean }>("/api/health"),
  doctor: () => get<DoctorReport>("/api/doctor"),

  // Projects
  projects: () => get<Project[]>("/api/projects"),
  /** One tier's projects, whichever tier the window is in. */
  projectsIn: (tier: "personal" | "work") => get<Project[]>(`/api/projects?tier=${tier}`),
  hideProject: (name: string) => post<Project>(`/api/projects/${enc(name)}/hide`),
  unhideProject: (name: string) => post<Project>(`/api/projects/${enc(name)}/unhide`),
  relocateProject: (name: string, repo_path: string) => post<Project>(`/api/projects/${enc(name)}/relocate`, { repo_path }),
  // Remove (backup first) and restore (pegasus/projects_admin.py). Backups are the window's tier's.
  removeProject: (name: string) => post<ProjectRemoval>(`/api/projects/${enc(name)}/remove`, { confirm: name }),
  removeMissingProjects: (names: string[]) =>
    post<{ removed: ProjectRemoval[]; failed: { project: string; detail: string }[] }>("/api/project-removals/missing", { names }),
  projectBackups: () => get<{ tier: "personal" | "work"; dir: string; backups: ProjectBackup[] }>("/api/project-backups"),
  restoreProjectBackup: (file: string) => post<{ ok: boolean; project: Project }>(`/api/project-backups/${enc(file)}/restore`),
  deleteProjectBackup: (file: string) => post<{ ok: boolean }>(`/api/project-backups/${enc(file)}/delete`, { confirm: file }),

  // AI accounts the CLIs hold (pegasus/accounts.py). `ref` is an account key,
  // or a provider name meaning that provider's default account.
  accounts: (refresh = false) => get<AccountStatus[]>(`/api/accounts${refresh ? "?refresh=true" : ""}`),
  addAccount: (name: string) => post<AccountStatus>("/api/accounts", { provider: "claude_code", name }),
  renameAccount: (ref: string, name: string) => patch<AccountStatus>(`/api/accounts/${enc(ref)}`, { name }),
  removeAccount: (ref: string) => del<{ removed: string }>(`/api/accounts/${enc(ref)}`),
  startSignIn: (ref: string, method?: "claudeai" | "console") =>
    post<LoginView>(`/api/accounts/${enc(ref)}/login`, method ? { method } : {}),
  signInState: (ref: string) => get<LoginView>(`/api/accounts/${enc(ref)}/login`),
  submitSignInCode: (ref: string, code: string) => post<LoginView>(`/api/accounts/${enc(ref)}/login/code`, { code }),
  cancelSignIn: (ref: string) => del<LoginView>(`/api/accounts/${enc(ref)}/login`),
  signOut: (ref: string) => post<AccountStatus>(`/api/accounts/${enc(ref)}/logout`),
  /** Registered in the window's active tier, for good: there is no "change tier". */
  /** Delete all Work data (pegasus/wipe.py). `confirm` is the phrase the person typed. */
  wipeWorkData: (confirm: string) =>
    post<{ folders: string[]; removed: string[]; signed_out: string[]; leftover: string[]; complete: boolean }>("/api/tiers/work/wipe", { confirm }),
  registerProject: (body: { repo_path: string; name?: string; init_if_missing?: boolean; tier?: "personal" | "work" }) =>
    post<{ ok: boolean; project: Project }>("/api/projects", body),
  browseDirectory: () => get<{ path: string | null; cancelled: boolean }>("/api/browse-directory"),
  config: (project: string) => get<ProjectConfig>(`${p(project)}/config`),
  detected: (project: string) => get<DetectedConfig>(`${p(project)}/config/detected`),
  addCommand: (project: string, body: { kind: string; command: string; working_dir?: string; timeout_seconds?: number }) =>
    post<ProjectConfig>(`${p(project)}/verification-commands`, body),
  deleteCommand: (project: string, id: number) =>
    del<ProjectConfig>(`${p(project)}/verification-commands/${id}`),
  captureBaseline: (project: string) => post<{ ok: boolean; baseline: unknown }>(`${p(project)}/baseline`),

  // Dashboard questions
  overview: (project: string) => get<Overview>(`${p(project)}/overview`),
  insights: (project: string, allProjects = false, days = 30) =>
    get<ConversationInsights>(`${p(project)}/insights${qs({ all_projects: allProjects || undefined, days })}`),
  agents: (project: string) => get<AgentRow[]>(`${p(project)}/agents`),
  blocked: (project: string) => get<BlockedView>(`${p(project)}/blocked`),
  activity: (project: string, limit = 50) => get<ActivityView>(`${p(project)}/activity${qs({ limit })}`),
  attention: (project: string) => get<AttentionItem[]>(`${p(project)}/attention`),
  graph: (project: string) => get<GraphView>(`${p(project)}/graph`),
  schedule: (project: string) => get<ScheduleView>(`${p(project)}/schedule`),
  runSchedule: (project: string) =>
    post<{ ok: boolean; slots: { task: string; agent: string; pid: number }[]; refused?: { task: string; reason: string }[]; message?: string }>(
      `${p(project)}/schedule/run`,
    ),
  resetBreaker: (project: string) => post<{ ok: boolean; cleared: unknown; budget: Budget }>(`${p(project)}/breaker/reset`, { by: "dashboard" }),

  // Tasks
  tasks: (project: string, state?: TaskState) => get<Task[]>(`${p(project)}/tasks${qs({ state })}`),
  task: (project: string, ref: string) => get<TaskDetail>(`${p(project)}/tasks/${enc(ref)}`),
  createTask: (project: string, body: CreateTaskBody) => post<TaskDetail>(`${p(project)}/tasks`, body),
  runTask: (project: string, ref: string, agent?: string) =>
    post<ActionResult>(`${p(project)}/tasks/${enc(ref)}/run`, agent ? { agent } : {}),
  continueTask: (project: string, ref: string, agent?: string) =>
    post<ActionResult>(`${p(project)}/tasks/${enc(ref)}/continue`, agent ? { agent } : {}),
  pauseTask: (project: string, ref: string) =>
    post<ActionResult>(`${p(project)}/tasks/${enc(ref)}/pause`, { by: "dashboard" }),
  cancelTask: (project: string, ref: string) =>
    post<ActionResult>(`${p(project)}/tasks/${enc(ref)}/cancel`, { by: "dashboard" }),
  reopenTask: (project: string, ref: string, reason?: string) =>
    post<ActionResult>(`${p(project)}/tasks/${enc(ref)}/reopen`, reason ? { reason } : {}),
  requeueTask: (project: string, ref: string) =>
    post<ActionResult>(`${p(project)}/tasks/${enc(ref)}/requeue`, {}),
  approveTask: (project: string, ref: string, notes?: string) =>
    post<TaskDetail>(`${p(project)}/tasks/${enc(ref)}/approve`, { by: "dashboard", notes }),
  checkpointTask: (project: string, ref: string) =>
    post<{ ok: boolean; checkpoint: Checkpoint; closed_abandoned_run: boolean }>(`${p(project)}/tasks/${enc(ref)}/checkpoint`),
  /** Builds a handoff package on the server: call on an explicit click only. */
  handoff: (project: string, ref: string) => get<Handoff>(`${p(project)}/tasks/${enc(ref)}/handoff`),
  feed: (project: string, ref: string) => get<TaskFeed>(`${p(project)}/tasks/${enc(ref)}/feed`),
  prompt: (project: string, ref: string) => get<TaskPrompt>(`${p(project)}/tasks/${enc(ref)}/prompt`),
  taskDiff: (project: string, ref: string, path?: string) =>
    get<DiffView>(`${p(project)}/tasks/${enc(ref)}/diff${qs({ path })}`),
  addTaskContext: (project: string, ref: string, paths: string[]) =>
    post<TaskDetail>(`${p(project)}/tasks/${enc(ref)}/context`, { paths }),
  removeTaskContext: (project: string, ref: string, path: string) =>
    del<TaskDetail>(`${p(project)}/tasks/${enc(ref)}/context${qs({ path })}`),
  addTaskScope: (project: string, ref: string, glob: string) =>
    post<{ ok: boolean; scope: TaskFile }>(`${p(project)}/tasks/${enc(ref)}/scope`, { glob }),

  // Repository browsing
  browse: (project: string, path?: string) => get<BrowseView>(`${p(project)}/browse${qs({ path })}`),
  resolveContext: (project: string, paths: string[]) =>
    post<{ items: ContextItem[] }>(`${p(project)}/context/resolve`, { paths }),

  // Agents & providers (installation-wide)
  adapters: () => get<Adapter[]>("/api/adapters"),
  registerAgent: (body: RegisterAgentBody) => post<{ ok: boolean }>("/api/agents/register", body),
  updateAgent: (name: string, body: Record<string, unknown>) => post<{ ok: boolean }>(`/api/agents/${enc(name)}`, body),
  discoverAgent: (name: string) => post<{ ok: boolean; capabilities: Record<string, unknown> }>(`/api/agents/${enc(name)}/discover`),
  setAgentEnabled: (name: string, enabled: boolean) => post<{ ok: boolean }>(`/api/agents/${enc(name)}/enabled`, { enabled }),
  deleteAgent: (name: string) => del<{ ok: boolean; deleted: boolean }>(`/api/agents/${enc(name)}`),
  updateProvider: (body: Record<string, unknown>) => post<{ ok: boolean }>("/api/providers", body),

  // Settings
  settings: () => get<SettingsView>("/api/settings"),
  saveSettings: (values: Record<string, unknown>) =>
    post<{ ok: boolean; applied: unknown; settings: SettingsView }>("/api/settings", { values }),

  // Logs
  logs: (params: Record<string, string | number | undefined>) => get<LogPage>(`/api/logs${qs(params)}`),
  logFacets: (project?: string) => get<LogFacets>(`/api/logs/facets${qs({ project })}`),

  // Models & usage
  models: () => get<ModelInfo[]>("/api/models"),
  planUsage: (provider: string, refresh = false, tier?: "personal" | "work") =>
    get<PlanUsage>(`/api/usage/plan${qs({ provider, refresh: refresh || undefined, tier })}`),

  // Memory
  memory: (project: string, q?: string) => get<MemoryView>(`${p(project)}/memory${qs({ q, limit: 200 })}`),
  confirmMemory: (project: string, id: number) => post<Memory>(`${p(project)}/memory/${id}/confirm`, { by: "dashboard" }),
  discardMemory: (project: string, id: number) => del<{ discarded: boolean }>(`${p(project)}/memory/${id}`),

  /** Branch and uncommitted-file count, read live (Home). */
  workingTree: (project: string) => get<WorkingTreeSummary>(`${p(project)}/working-tree`),
  files: (project: string) => get<FileListing>(`${p(project)}/files`),
  file: (project: string, path: string) => get<FileContent>(`${p(project)}/file${qs({ path })}`),

  // Threads
  threads: (project: string, archived = false) => get<Thread[]>(`${p(project)}/threads${qs({ archived })}`),
  createThread: (project: string, body: { title?: string; model_key?: string } = {}) =>
    post<Thread>(`${p(project)}/threads`, body),
  thread: (project: string, ref: string) => get<ThreadDetail>(`${p(project)}/threads/${enc(ref)}`),
  forkThread: (project: string, ref: string, beforeSeq: number) =>
    post<Thread>(`${p(project)}/threads/${enc(ref)}/fork`, { before_seq: beforeSeq }),
  projectCommands: (project: string) =>
    get<{ name: string; description: string; argument_hint: string; body: string }[]>(`${p(project)}/commands`),
  voiceStatus: () => get<VoiceStatus>("/api/voice"),
  downloadVoiceModel: () => post<VoiceStatus>("/api/voice/download"),
  /** Audio bytes to the engine, which transcribes them on this machine. */
  transcribe: async (audio: Blob): Promise<{ text: string; language: string; duration: number }> => {
    let response: Response;
    try {
      response = await fetch(withTier("/api/transcribe"), { method: "POST", headers: { "Content-Type": audio.type || "application/octet-stream" }, body: audio });
    } catch {
      throw new ApiError(0, "Can't reach the Pegasus backend.");
    }
    const data = await response.json().catch(() => null);
    if (!response.ok) throw new ApiError(response.status, describeDetail(data) ?? `${response.status} ${response.statusText}`);
    return data;
  },
  emptyChats: () => get<{ count: number; chats: { id: number; ref: string; title: string; project: string; created_at: string }[] }>("/api/chats/empty"),
  removeEmptyChats: () => post<{ removed: number }>("/api/chats/empty/remove"),
  coachStatus: (project: string, ref: string) => get<CoachStatus>(`${p(project)}/threads/${enc(ref)}/coach`),
  coachReview: (project: string, ref: string, draft: string, trigger: "auto" | "manual") =>
    post<CoachResult>(`${p(project)}/threads/${enc(ref)}/coach`, { draft, trigger }),
  coachFinalize: (project: string, ref: string, id: number, answers: Record<string, CoachAnswer>) =>
    post<{ final: string; review: CoachReview }>(`${p(project)}/threads/${enc(ref)}/coach/${id}/finalize`, { answers }),
  updateThread: (project: string, ref: string, body: { title?: string; archived?: boolean; pinned?: boolean; coach?: "" | "off" }) =>
    post<Thread>(`${p(project)}/threads/${enc(ref)}`, body),
  deleteThread: (project: string, ref: string) => del<{ deleted: boolean }>(`${p(project)}/threads/${enc(ref)}`),
  /** Choose which Claude account answers this chat; null for the tier's default. */
  selectAccount: (project: string, ref: string, account_key: string | null) =>
    post<Thread>(`${p(project)}/threads/${enc(ref)}/account`, { account_key }),
  fallback: (project: string, ref: string) => get<FallbackView>(`${p(project)}/threads/${enc(ref)}/fallback`),
  /** Turn automatic fallback on or off here, and/or choose this chat's own fallback model (null: the setting's). */
  setFallback: (project: string, ref: string, body: { on?: boolean; fallback_model?: string | null }) =>
    post<FallbackView>(`${p(project)}/threads/${enc(ref)}/fallback`, body),
  switchModel: (project: string, ref: string, model_key: string) =>
    post<Thread>(`${p(project)}/threads/${enc(ref)}/model`, { model_key }),
  attachThreadContext: (project: string, ref: string, path: string) =>
    post<ThreadContext>(`${p(project)}/threads/${enc(ref)}/context`, { path }),
  detachThreadContext: (project: string, ref: string, path: string) =>
    del<{ detached: boolean }>(`${p(project)}/threads/${enc(ref)}/context${qs({ path })}`),
  threadScope: (project: string, ref: string) => get<ThreadScope>(`${p(project)}/threads/${enc(ref)}/scope`),
  /** Ask / Auto-accept edits / Plan (plan phase 6). */
  setPermissionMode: (project: string, ref: string, mode: PermissionMode) =>
    post<Thread>(`${p(project)}/threads/${enc(ref)}/mode`, { mode }),
  /** Calls the Claude Code hook is holding for an answer. */
  pendingPermissions: (project: string, ref: string) =>
    get<{ pending: PermissionRequest[] }>(`${p(project)}/threads/${enc(ref)}/permissions`),
  answerPermission: (project: string, ref: string, id: number, decision: "once" | "path" | "deny") =>
    post<PermissionRequest>(`${p(project)}/threads/${enc(ref)}/permissions/${id}`, { decision }),
  grantThreadScope: (project: string, ref: string, path_glob: string) =>
    post<ThreadFile>(`${p(project)}/threads/${enc(ref)}/scope`, { path_glob, granted_by: "dashboard" }),
  revokeThreadScope: (project: string, ref: string, path_glob: string) =>
    del<{ revoked: boolean }>(`${p(project)}/threads/${enc(ref)}/scope${qs({ path_glob })}`),
  threadDiff: (project: string, ref: string, path?: string) =>
    get<DiffView>(`${p(project)}/threads/${enc(ref)}/diff${qs({ path })}`),
  threadChecks: (project: string, ref: string) => post<ChecksRun>(`${p(project)}/threads/${enc(ref)}/checks`),
  /** What adopting would do. With `paths`, for that selection; the backend
   *  decides whether it needs approval, never the browser. */
  adoptPreview: (project: string, ref: string, paths?: string[]) =>
    paths === undefined
      ? get<AdoptPreview>(`${p(project)}/threads/${enc(ref)}/adopt`)
      : post<AdoptPreview>(`${p(project)}/threads/${enc(ref)}/adopt/preview`, { paths }),
  adopt: (
    project: string,
    ref: string,
    body: { title: string; objective?: string; head: string | null; paths: { path: string; fingerprint: string | null }[] },
  ) => post<AdoptResult>(`${p(project)}/threads/${enc(ref)}/adopt`, { ...body, by: "dashboard" }),
  settleTask: (project: string, ref: string) =>
    post<ActionResult>(`${p(project)}/tasks/${enc(ref)}/settle`),
};

export function wsUrl(path: string): string {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${location.host}${path}`;
}
