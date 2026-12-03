/**
 * The typed edge of the backend.
 *
 * Everything the dashboard knows comes through here, and nothing here decides
 * anything. The reads are the shape of the API's answers; the writes state an
 * intent and return an acknowledgement, never a verdict.
 *
 * The rule that holds this together: **no mutation here returns the resulting
 * task state, and no caller may assume one.** A lifecycle transition is the
 * orchestrator's to make, and the UI learns what happened by re-reading. That is
 * what keeps "the checks decide completion" true of this surface as well as the
 * CLI, and it is what makes pause survive a refresh - the state was never in the
 * browser to begin with.
 */

export type TaskState =
  | "DISCOVERED" | "PLANNED" | "READY" | "ASSIGNED" | "RUNNING"
  | "CHECKPOINTED" | "VERIFYING" | "REVIEWING" | "COMPLETED"
  | "BLOCKED" | "FAILED" | "INTERRUPTED" | "QUOTA_EXHAUSTED" | "AUTH_ERROR"
  | "CONFLICT" | "TEST_FAILURE" | "INTEGRATION_FAILURE" | "BUDGET_EXCEEDED"
  | "NEEDS_HUMAN" | "PAUSED" | "CANCELLED" | "SUPERSEDED" | "REOPENED";

export interface Task {
  id: number;
  ref: string;
  title: string;
  objective: string;
  state: TaskState;
  risk_tier: "LOW" | "MEDIUM" | "HIGH";
  branch: string | null;
  base_commit: string | null;
  attempt_count: number;
  updated_at: string;
}

export interface Project {
  id: number;
  name: string;
  repo_path: string;
  default_branch: string;
}

export interface Overview {
  project: Project;
  tasks: {
    total: number;
    completed: number;
    active: number;
    settled: number;
    by_state: Record<string, number>;
  };
  budget: {
    scheduling_halted: boolean;
    halt_reason: string | null;
    consecutive_failures: number;
    threshold: number;
    providers: {
      name: string;
      max_concurrent: number;
      tokens_today: number;
      daily_token_budget: number | null;
      cost_today: number;
      daily_cost_budget: number | null;
      exhausted: boolean;
    }[];
  };
  integration: {
    branch: string;
    exists: boolean;
    head: string | null;
    workspace: string | null;
    integrated: string[];
  };
  baseline: { commit_sha: string; captured_at: string; failing: string[] } | null;
}

export interface AgentRow {
  agent: {
    id: number;
    name: string;
    adapter: string;
    version: string | null;
    enabled: boolean;
    /**
     * What the probe found on this machine, not what the adapter is called.
     * `permission_hook` false is an honest capability statement - the agent
     * cannot enforce file scope - and the UI must present it as one.
     */
    capabilities: {
      account_email?: string | null;
      organization?: string | null;
      config_dir?: string | null;
      /** Probed, not inferred from the adapter's name. */
      permission_hook?: boolean;
      executable?: string | null;
      notes?: string[];
      [key: string]: unknown;
    };
  };
  provider: {
    name: string;
    account_label: string;
    max_concurrent: number;
    daily_token_budget?: number | null;
  };
  run: { id: number; attempt: number; state: string; heartbeat_at: string | null;
         input_tokens: number; output_tokens: number; cost: number } | null;
  task: Task | null;
  busy: boolean;
  /**
   * Lifetime runs, which `run` cannot stand in for: `run` is only what this
   * agent holds *now*, so an agent that finished everything it was ever given
   * reads as idle with `run: null` - identical to one that has never run.
   * Zero here is what makes a registration deletable rather than only
   * disablable, so the two must be distinguishable.
   *
   * Optional because a backend older than this field simply omits it, and a
   * running dashboard is not restarted just because the code changed. Absent
   * means *unknown*, which is not the same as zero - treating it as zero would
   * offer to delete an agent whose history nobody has counted.
   */
  run_count?: number;
}

export interface BlockedView {
  tasks: { task: Task; waiting_for: Task[]; conflicts_with: Task[] }[];
  scheduling_halted: boolean;
  halt_reason: string | null;
  exhausted_providers: string[];
}

export interface RunEvent {
  event: { id: number; run_id: number; seq: number; ts: string; kind: string;
           payload: Record<string, unknown> };
  task_ref: string;
  attempt: number;
}

/** One line of a task's own story, as the backend recorded it. */
export interface FeedItem {
  run_id: number;
  attempt: number;
  agent: string | null;
  seq: number;
  ts: string;
  kind: string;
  payload: Record<string, unknown>;
}

export interface TaskFeed {
  objective: string;
  created_at: string;
  items: FeedItem[];
}

export interface Activity {
  events: RunEvent[];
  commits: { sha: string; short_sha: string; author_name: string;
             committed_at: string; subject: string }[];
  /** Which branch those commits are from. Null when git could not be read. */
  branch: string | null;
}

export interface AttentionRow {
  task: Task;
  reason: string;
  review: { id: number; risk_tier: string; notes: string; approved_at: string | null } | null;
  can_approve: boolean;
}

export interface GraphView {
  nodes: { ref: string; id: number; title: string; state: TaskState; risk: string }[];
  edges: { from: string; to: string; kind: string; reason: string | null }[];
  cycle: string[] | null;
}

/**
 * One thing the requester attached.
 *
 * `valid` is re-computed by the server on every read rather than stored, so a
 * file deleted since it was attached shows as missing instead of silently
 * pretending to still be there.
 */
export interface ContextItem {
  path: string;
  display: string;
  label: string;
  note: string;
  kind: "DIRECTORY" | "FILE" | "DOCUMENT";
  exists: boolean;
  valid: boolean;
  inside_repo: boolean;
  size_bytes: number | null;
  reason: string;
  attached_at?: string;
}

export interface BrowseEntry {
  name: string;
  path: string;
  kind: "DIRECTORY" | "FILE" | "DOCUMENT";
  size_bytes: number | null;
}

export interface BrowseView {
  path: string;
  parent: string | null;
  entries: BrowseEntry[];
  truncated: boolean;
}

/**
 * The execution instructions, rendered by the backend.
 *
 * There is no client-side version of this and there must not be: a preview
 * assembled in the browser is a second implementation of the context packet, and
 * the first time it drifts the screen answers "what did I send?" with something
 * nobody sent.
 */
export interface PromptView {
  objective: string;
  objective_is_title: boolean;
  instructions: string;
  provisioned: boolean;
  resumes_from_checkpoint: boolean;
  note: string;
}

export interface DiffFile {
  path: string;
  change: string;
  insertions: number;
  deletions: number;
  in_scope: boolean;
}

export interface DiffView {
  available: boolean;
  reason: string;
  base: string | null;
  head: string | null;
  files: DiffFile[];
  insertions?: number;
  deletions?: number;
  churn?: number;
  write_scope?: string[];
  text: string;
  path?: string | null;
  /** False for a thread: a chat edits the working tree, so git cannot tell the
   *  model's changes from the person's own uncommitted work. */
  attributable?: boolean;
}

export interface SettingField {
  key: string;
  label: string;
  help: string;
  type: "int" | "float" | "bool" | "choice" | "text";
  value: string | number | boolean | null;
  default: string | number | boolean | null;
  /** CONFIGURED means somebody chose it; DEFAULT means it is inherited. */
  source: "CONFIGURED" | "DEFAULT";
  choices: string[];
  minimum: number | null;
  maximum: number | null;
  nullable: boolean;
  developer_only: boolean;
  warning: string;
  /** The module and function that consumes the value. Shown, so it is checkable. */
  read_by: string;
}

export interface SettingsView {
  scope: string;
  note: string;
  groups: { key: string; label: string; settings: SettingField[] }[];
}

export interface VerificationCommandRow {
  id: number;
  project_id: number;
  kind: string;
  command: string;
  working_dir: string | null;
  timeout_seconds: number;
  source: "DETECTED" | "CONFIGURED";
  enabled: boolean;
}

export interface ProjectConfig {
  project: Project;
  repo: {
    path: string;
    exists: boolean;
    default_branch: string;
    current_branch: string | null;
    head: string | null;
    editable: boolean;
    why_read_only: string;
  };
  verification_commands: VerificationCommandRow[];
  check_kinds: string[];
  can_complete_tasks: boolean;
  why_not: string;
  baseline: { commit_sha: string; captured_at: string; failing: string[] } | null;
  stack: Record<string, unknown>;
}

export interface DetectedConfig {
  stack: Record<string, unknown>;
  commands: { kind: string; command: string; working_dir: string | null }[];
  install_commands: string[];
}

/**
 * One allowlisted check the verification engine ran.
 *
 * There is no "tests passed" count anywhere in this record and the UI must not
 * invent one: the engine records which checks ran, what they returned, and which
 * named things failed. `failing` is the real, countable failure list.
 */
export interface VerificationCheck {
  kind: string;
  command: string;
  returncode: number;
  seconds: number;
  failing: string[];
  timed_out: boolean;
  attempts: number;
  flaky: boolean;
  stderr_tail: string;
}

export interface Verification {
  id: number;
  kind: string;
  /** null when the checks never ran, which is different from failing. */
  passed: boolean | null;
  newly_failing: string[];
  still_failing: string[];
  newly_passing: string[];
  flaky: string[];
  duration_seconds: number;
  created_at: string;
  /** `reason` is populated when nothing ran and says why. */
  detail: { checks: VerificationCheck[]; seconds: number; reason?: string } | null;
}

export interface TaskDetail {
  task: Task;
  /** What the requester attached. The answer to "what did I give the agent?". */
  context: ContextItem[];
  scope: { path_glob: string; mode: string; predicted: boolean }[];
  depends_on: Task[];
  unblocks: Task[];
  conflicts_with: Task[];
  runs: { id: number; attempt: number; state: string; exit_class: string | null;
          exit_detail: string | null; input_tokens: number; output_tokens: number;
          cost: number; started_at: string; ended_at: string | null;
          /** Resolved server-side, so a finished run still names who ran it. */
          agent: string | null }[];
  workspace: { path: string; state: string } | null;
  checkpoint: { id: number; phase: string | null; summary: string; done: string[];
                undone: string[]; files_changed: string[]; blockers: string[] } | null;
  decisions: { statement: string; rationale: string; created_at: string }[];
  verifications: Verification[];
  review: { id: number; risk_tier: string; required_human: boolean;
            approved_by: string | null; notes: string } | null;
  denials: { path: string; intent: string; reason: string; ts: string }[];
}

/**
 * A failed request, carrying the status so callers can tell apart the cases that
 * need different words: a rejected transition (409) is not a missing endpoint
 * (404) and neither is a dropped connection (0).
 */
export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }

  /** The backend is reachable but does not implement this action yet. */
  get notImplemented(): boolean {
    return this.status === 404 || this.status === 405;
  }

  /** The server refused because the task is no longer in the expected state. */
  get conflict(): boolean {
    return this.status === 409;
  }

  /** The request never reached the server, so nothing can be assumed either way. */
  get offline(): boolean {
    return this.status === 0;
  }
}

/**
 * The sentence to show a person when a request failed.
 *
 * `String(exc)` renders an Error as "ApiError: no task 'T-001' in project 3" -
 * the "ApiError:" is this codebase's own class name, and a banner that leads
 * with it sends whoever reads it looking for a bug in the data layer instead of
 * at the sentence the server actually wrote. Every error surface goes through
 * here so that stripping it is not something each call site has to remember;
 * `usage.ts` and `InspectorPanel` had already open-coded this rule twice, which
 * is the usual sign it belongs in one place.
 *
 * A value that is not an Error at all still has to render as something, so it
 * falls through to `String` - losing the message would be worse than an ugly
 * one.
 */
export function errorText(exc: unknown): string {
  if (exc instanceof Error) return exc.message;
  return String(exc);
}

async function detail(response: Response): Promise<string> {
  try {
    const body = await response.json();
    return (body?.detail as string) ?? response.statusText;
  } catch {
    return response.statusText || `HTTP ${response.status}`;
  }
}

/**
 * Turn "the server sent HTML" into the one sentence that explains it.
 *
 * A dashboard left running while the UI is rebuilt serves the *new* bundle
 * (files are read from disk per request) from a process that still has the
 * *old* routes. The SPA catch-all then answers an unknown `/api/...` path with
 * `index.html` and a 200, so the caller gets `Unexpected token '<'` — a parser
 * complaint that says nothing about the actual cause and sends whoever reads it
 * to the data layer.
 *
 * The server now 404s those paths, but a *stale* server by definition does not
 * have that fix. So the client recognises the shape itself: HTML where JSON was
 * promised, on an API path, means the process is older than the page.
 */
async function parse<T>(response: Response, path: string): Promise<T> {
  const text = await response.text();
  try {
    return JSON.parse(text) as T;
  } catch {
    const looksLikeHtml = /^\s*<(!doctype|html)/i.test(text);
    if (looksLikeHtml && path.startsWith("/api/")) {
      throw new ApiError(
        502,
        "The dashboard is running an older build than this page. " +
          "Restart it to pick up the new endpoints.",
      );
    }
    throw new ApiError(502, `${path} did not return JSON.`);
  }
}

/**
 * What a failed `fetch` means, in words somebody can act on.
 *
 * The browser's own message for a refused connection is "Failed to fetch" -
 * accurate, and it names neither the cause nor the repair. The cause is almost
 * always the same one: the dashboard process is not running, or stopped while
 * this page stayed open. The original text is kept alongside, because a *less*
 * ordinary network fault (a TLS failure, a blocked mixed-content request)
 * arrives through the same path and its message is the only clue to it.
 */
function unreachable(exc: unknown): string {
  const raw = exc instanceof Error ? exc.message : String(exc);
  return `Could not reach the dashboard - it may have stopped. (${raw})`;
}

async function get<T>(path: string): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path);
  } catch (exc) {
    throw new ApiError(0, unreachable(exc));
  }
  if (!response.ok) {
    throw new ApiError(response.status, await detail(response));
  }
  return parse<T>(response, path);
}

/** Every mutation goes through here, so no caller invents its own error handling. */
async function post<T>(path: string, body?: unknown): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      method: "POST",
      headers: body === undefined ? undefined : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (exc) {
    throw new ApiError(0, unreachable(exc));
  }
  if (!response.ok) {
    throw new ApiError(response.status, await detail(response));
  }
  return parse<T>(response, path);
}


/** DELETE, sharing `post`'s error handling so no caller invents its own. */
async function del<T>(path: string): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, { method: "DELETE" });
  } catch (exc) {
    throw new ApiError(0, unreachable(exc));
  }
  if (!response.ok) {
    throw new ApiError(response.status, await detail(response));
  }
  return parse<T>(response, path);
}


/**
 * A diagnostic record.
 *
 * Not an Activity event. The event log is the *task's* story - what happened to
 * the work, folded into checkpoints and shown to a person. This is the
 * *system's*: why it behaved as it did, and where it failed. They correlate
 * through `run_id` and `task_ref`, which is what lets the Logs view walk a run
 * end to end, and they are kept apart because merging them would make a
 * checkpoint carry retry noise and leave a launch failure invisible.
 */
export interface LogRecord {
  id: number;
  ts: string;
  level: "DEBUG" | "INFO" | "WARNING" | "ERROR" | "CRITICAL";
  event: string;
  component: string;
  message: string;
  project_id: number | null;
  task_id: number | null;
  task_ref: string | null;
  run_id: number | null;
  agent: string | null;
  duration_ms: number | null;
  fields: Record<string, unknown>;
}

export interface LogPage {
  logs: LogRecord[];
  /** Null when this page is the last one, so the UI stops asking. */
  next_cursor: number | null;
  count: number;
}

export interface LogFacets {
  components: string[];
  events: string[];
  agents: string[];
  levels: string[];
}

/** Every filter the Logs view can apply. All optional, all server-side. */
export interface LogQuery {
  project?: string;
  task?: string;
  run?: number;
  level?: string;
  component?: string;
  event?: string;
  agent?: string;
  since?: string;
  until?: string;
  search?: string;
  limit?: number;
  cursor?: number;
}

export const api = {
  projects: () => get<Project[]>("/api/projects"),
  createProject: (repoPath: string, name?: string, initIfMissing = true) =>
    post<{ ok: boolean; project: Project }>("/api/projects", {
      repo_path: repoPath,
      name: name?.trim() || undefined,
      init_if_missing: initIfMissing,
    }),
  browseDirectory: () =>
    post<{ path: string | null; cancelled: boolean }>("/api/browse-directory", {}),
  overview: (p: string) => get<Overview>(`/api/projects/${p}/overview`),
  tasks: (p: string) => get<Task[]>(`/api/projects/${p}/tasks`),
  task: (p: string, ref: string) => get<TaskDetail>(`/api/projects/${p}/tasks/${ref}`),
  agents: (p: string) => get<AgentRow[]>(`/api/projects/${p}/agents`),
  blocked: (p: string) => get<BlockedView>(`/api/projects/${p}/blocked`),
  activity: (p: string) => get<Activity>(`/api/projects/${p}/activity`),
  attention: (p: string) => get<AttentionRow[]>(`/api/projects/${p}/attention`),
  graph: (p: string) => get<GraphView>(`/api/projects/${p}/graph`),

  /**
   * What was actually sent to the agent, and what came back.
   *
   * Every one of these is a server read. None is derived here - the prompt, the
   * validity of an attachment and the scope judgement on a changed file are all
   * decisions the backend already makes, and computing a second opinion in the
   * browser is how a UI ends up confidently contradicting the system it is a
   * view of.
   */
  taskContext: (p: string, ref: string) =>
    get<{ context: ContextItem[] }>(`/api/projects/${p}/tasks/${ref}/context`),

  addTaskScope: (p: string, ref: string, glob: string) =>
    post<{ ok: boolean; scope: any }>(`/api/projects/${p}/tasks/${ref}/scope`, { glob }),

  taskPrompt: (p: string, ref: string) =>
    get<PromptView>(`/api/projects/${p}/tasks/${ref}/prompt`),

  taskFeed: (p: string, ref: string) =>
    get<TaskFeed>(`/api/projects/${p}/tasks/${ref}/feed`),

  taskDiff: (p: string, ref: string, path?: string) =>
    get<DiffView>(
      `/api/projects/${p}/tasks/${ref}/diff` +
        (path ? `?path=${encodeURIComponent(path)}` : ""),
    ),

  browse: (p: string, path = "") =>
    get<BrowseView>(`/api/projects/${p}/browse?path=${encodeURIComponent(path)}`),

  resolveContext: (p: string, paths: string[]) =>
    post<{ items: ContextItem[] }>(`/api/projects/${p}/context/resolve`, { paths }),

  /** What has changed in the working tree a conversation edits. Not
   *  attributable to the model - see the endpoint's own docstring - and the UI
   *  says so rather than captioning it "what the conversation changed". */
  threadDiff: (p: string, ref: string, path?: string) =>
    get<DiffView>(
      `/api/projects/${p}/threads/${ref}/diff${path ? `?path=${encodeURIComponent(path)}` : ""}`,
    ),

  /** Run the project's allowlisted checks against the working tree. Never a
   *  command from the browser: the allowlist is the point. */
  runThreadChecks: (p: string, ref: string) =>
    post<ThreadCheckRun>(`/api/projects/${p}/threads/${ref}/checks`, {}),

  addContext: (p: string, ref: string, paths: string[]) =>
    post<TaskDetail>(`/api/projects/${p}/tasks/${ref}/context`, { paths }),

  removeContext: (p: string, ref: string, path: string) =>
    del<TaskDetail>(
      `/api/projects/${p}/tasks/${ref}/context?path=${encodeURIComponent(path)}`,
    ),

  /**
   * Configuration.
   *
   * Every field these return is read by something in the orchestrator, and
   * `read_by` names what. A control whose value nothing consumes is a control
   * that lies to the person adjusting it, so the backend reports the reader and
   * the UI shows it.
   */
  settings: () => get<SettingsView>("/api/settings"),

  saveSettings: (values: Record<string, unknown>) =>
    post<{ ok: boolean; applied: Record<string, unknown>; settings: SettingsView }>(
      "/api/settings",
      { values },
    ),

  projectConfig: (p: string) => get<ProjectConfig>(`/api/projects/${p}/config`),

  detectedConfig: (p: string) =>
    get<DetectedConfig>(`/api/projects/${p}/config/detected`),

  setVerificationCommand: (
    p: string,
    input: { kind: string; command: string; working_dir?: string; timeout_seconds?: number },
  ) => post<ProjectConfig>(`/api/projects/${p}/verification-commands`, input),

  deleteVerificationCommand: (p: string, id: number) =>
    del<ProjectConfig>(`/api/projects/${p}/verification-commands/${id}`),

  captureBaseline: (p: string) =>
    post<{
      ok: boolean;
      baseline: { commit_sha: string; captured_at: string; failing: string[] };
    }>(`/api/projects/${p}/baseline`),

  updateProvider: (input: {
    name: string;
    account?: string;
    max_concurrent?: number;
    daily_token_budget?: number | null;
    daily_cost_budget?: number | null;
  }) => post<{ ok: boolean; provider: Record<string, unknown> }>("/api/providers", input),

  setAgentEnabled: (name: string, enabled: boolean) =>
    post<AgentMutationResult>(`/api/agents/${name}/enabled`, { enabled }),

  resetBreaker: (p: string) =>
    post<{ ok: boolean; cleared: number }>(`/api/projects/${p}/breaker/reset`, {
      by: "dashboard",
    }),

  /**
   * Diagnostics, read-only and always bounded.
   *
   * Every filter is applied by the server. Filtering a page in the browser would
   * be filtering whatever happened to be fetched, which for a paged log means
   * showing a confident subset of the wrong thing.
   */
  logs: (query: LogQuery = {}) => {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== null && value !== "") {
        params.set(key, String(value));
      }
    }
    return get<LogPage>(`/api/logs?${params.toString()}`);
  },

  logFacets: (p?: string) =>
    get<LogFacets>(`/api/logs/facets${p ? `?project=${encodeURIComponent(p)}` : ""}`),

  /**
   * The writes and actions.
   *
   * Every one of these delegates to an endpoint that calls the orchestration
   * layer. The UI never routes a task itself: it states an intent, waits, and
   * then re-reads whatever the server decided. Nothing here predicts a resulting
   * state, and no caller should either.
   */
  approve: (p: string, ref: string, by: string) =>
    post<TaskDetail>(`/api/projects/${p}/tasks/${ref}/approve`, { by }),

  createTask: (p: string, input: TaskCreateInput) =>
    post<TaskDetail>(`/api/projects/${p}/tasks`, input),

  runTask: (p: string, ref: string, options: TaskRunOptions = {}) =>
    post<ActionAck>(`/api/projects/${p}/tasks/${ref}/run`, options),

  /**
   * Start attempt N+1 from the durable checkpoint.
   *
   * This is also how Resume works. The endpoint admits any task in the backend's
   * RESUMABLE_TASK_STATES and PAUSED belongs to that set, so resuming is not a
   * second mechanism - it is the handoff path, taken deliberately by a person who
   * names the agent picking the work up.
   */
  continueTask: (p: string, ref: string, options: TaskRunOptions = {}) =>
    post<ActionAck>(`/api/projects/${p}/tasks/${ref}/continue`, options),

  /**
   * Ask the orchestrator to stop this task's run and keep what it has.
   *
   * Contract: docs/API-CONTRACT-PAUSE-RESUME.md. The response only acknowledges
   * the request - the run winds down on its own timescale, and the authoritative
   * PAUSED state arrives through a re-read, never from this return value.
   */
  pauseTask: (p: string, ref: string, options: { reason?: string } = {}) =>
    post<ActionAck>(`/api/projects/${p}/tasks/${ref}/pause`, options),

  /** Abandon deliberately. Terminal, and a different decision from pausing. */
  cancelTask: (p: string, ref: string, options: { reason?: string } = {}) =>
    post<ActionAck>(`/api/projects/${p}/tasks/${ref}/cancel`, options),

  /** Reverse a completion or a cancellation. Contract pending, same document. */
  reopenTask: (p: string, ref: string, options: { reason?: string } = {}) =>
    post<ActionAck>(`/api/projects/${p}/tasks/${ref}/reopen`, options),

  checkpoint: (p: string, ref: string) =>
    post<CheckpointResult>(`/api/projects/${p}/tasks/${ref}/checkpoint`),

  handoff: (p: string, ref: string) =>
    get<HandoffResult>(`/api/projects/${p}/tasks/${ref}/handoff`),

  schedule: (p: string) => get<SchedulePlan>(`/api/projects/${p}/schedule`),

  runSchedule: (p: string, options: { timeout?: number } = {}) =>
    post<ScheduleRunResult>(`/api/projects/${p}/schedule/run`, options),

  adapters: () => get<AdapterItem[]>("/api/adapters"),

  registerAgent: (input: AgentRegisterInput) =>
    post<AgentMutationResult>("/api/agents/register", input),

  discoverAgent: (name: string) =>
    post<AgentMutationResult>(`/api/agents/${name}/discover`),

  /**
   * Change what an agent is: adapter, provider account, Claude account.
   *
   * `config_dir` is tri-state and the distinction is load-bearing: omit the key
   * to keep the configured account, send `""` to clear it back to the ambient
   * one. The name is not editable and the server refuses a request that tries.
   */
  updateAgent: (name: string, input: AgentUpdateInput) =>
    post<AgentMutationResult>(`/api/agents/${name}`, input),

  /**
   * Remove a registration that never ran anything.
   *
   * The server decides from run history alone - `enabled` has no bearing - and
   * answers 409 when the agent has runs, because deleting it would orphan
   * them. Callers must read that case through `ApiError.conflict` and say
   * "disable it instead" rather than showing a generic failure: it is the
   * expected answer for a working agent, not a fault.
   */
  deleteAgent: (name: string) => del<AgentDeleteResult>(`/api/agents/${name}`),

  // ---- conversation ------------------------------------------------------
  //
  // The same rule as everything above: these state an intent and return what
  // the server now believes. Nothing here predicts a reply, and no message is
  // considered real until the server has said so - which is what makes a
  // half-finished turn survive a refresh.

  /** Every model this installation can offer, with availability resolved. */
  models: () => get<ModelOption[]>("/api/models"),

  /**
   * A CLI provider's *plan* consumption: the account, across every session on
   * the machine. Separate from a thread's own telemetry on purpose — see
   * `PlanWindow`.
   *
   * `provider` selects whose quota is read (`claude_code`, `gemini_cli`). They
   * are independent subscriptions read by independent commands, so one being
   * unavailable says nothing about the other.
   */
  planUsage: (refresh = false, provider = "claude_code") =>
    get<PlanUsage>(
      `/api/usage/plan?provider=${encodeURIComponent(provider)}${
        refresh ? "&refresh=true" : ""
      }`,
    ),

  /** Durable project knowledge. Read-only - memory is written by verified
   *  tasks, never by hand. */
  memory: (p: string, q = "") =>
    get<MemoryView>(`/api/projects/${p}/memory?q=${encodeURIComponent(q)}`),

  /** Agree a proposal is true. The only way something a conversation suggested
   *  becomes retrievable. */
  confirmMemory: (p: string, id: number) =>
    post<MemoryEntry>(`/api/projects/${p}/memory/${id}/confirm`, {}),

  discardProposal: (p: string, id: number) =>
    del<{ discarded: boolean }>(`/api/projects/${p}/memory/${id}`),

  threads: (p: string, archived = false) =>
    get<ThreadRow[]>(`/api/projects/${p}/threads?archived=${archived}`),

  thread: (p: string, ref: string) =>
    get<ThreadDetail>(`/api/projects/${p}/threads/${ref}`),

  createThread: (p: string, input: { title?: string; model_key?: string } = {}) =>
    post<ThreadRow>(`/api/projects/${p}/threads`, input),

  /**
   * Point the conversation at a different model.
   *
   * Returns `cold_cache`, which is not cosmetic: the prompt cache is per-model,
   * so a switch re-reads the whole history at full price. The UI says so rather
   * than letting the bill be the first place anyone finds out.
   */
  selectModel: (p: string, ref: string, modelKey: string) =>
    post<ThreadRow & { cold_cache: boolean }>(
      `/api/projects/${p}/threads/${ref}/model`,
      { model_key: modelKey },
    ),

  updateThread: (p: string, ref: string, input: { title?: string; archived?: boolean }) =>
    post<ThreadRow>(`/api/projects/${p}/threads/${ref}`, input),

  deleteThread: (p: string, ref: string) =>
    del<{ deleted: boolean }>(`/api/projects/${p}/threads/${ref}`),

  attachThreadContext: (p: string, ref: string, path: string) =>
    post<ThreadContextRow>(`/api/projects/${p}/threads/${ref}/context`, { path }),

  detachThreadContext: (p: string, ref: string, path: string) =>
    del<{ detached: boolean }>(
      `/api/projects/${p}/threads/${ref}/context?path=${encodeURIComponent(path)}`,
    ),

  /**
   * What this conversation may write.
   *
   * Separate from context on purpose: attaching a file so a model can read it
   * is not the same act as letting it change that file, and one call for both
   * would make "@ Context" quietly mean "and you may edit this".
   */
  threadScope: (p: string, ref: string) =>
    get<ThreadScope>(`/api/projects/${p}/threads/${ref}/scope`),

  grantThreadScope: (p: string, ref: string, pathGlob: string) =>
    post<ThreadScopeRow>(`/api/projects/${p}/threads/${ref}/scope`, {
      path_glob: pathGlob,
    }),

  revokeThreadScope: (p: string, ref: string, pathGlob: string) =>
    del<{ revoked: boolean }>(
      `/api/projects/${p}/threads/${ref}/scope?path_glob=${encodeURIComponent(pathGlob)}`,
    ),
};

export interface ThreadScopeRow {
  id: number;
  path_glob: string;
  mode: "READ" | "WRITE" | "DENY";
  granted_by: string;
  created_at: string;
}

export interface MemoryEntry {
  id: number;
  kind: string;
  statement: string;
  detail: string;
  confidence: number;
  source_paths: string[];
  invalidated_at: string | null;
  invalidated_reason: string | null;
  /** NULL means proposed: a conversation suggested it and nobody has agreed.
   *  A proposal is never retrieved into a context packet. */
  confirmed_at: string | null;
  confirmed_by: string | null;
  proposed_by: string | null;
  created_at: string;
}

export interface MemoryView {
  entries: MemoryEntry[];
  live: number;
  revoked: number;
  /** Pairs that say different things about the same subject. Surfaced, never
   *  resolved - the repository is always the tiebreak. */
  conflicts: { left: MemoryEntry; right: MemoryEntry }[];
  /** Suggestions from conversations, awaiting a person. Kept separate from
   *  `entries` because they are not facts yet, and a screen that blurred the
   *  two would make confirming meaningless. */
  proposals: MemoryEntry[];
}

export interface ThreadScope {
  write: ThreadScopeRow[];
  shell_policy: string;
}

// ---------------------------------------------------------------------------
// Conversation types
//
// `BlockKind` mirrors the backend's normalized format. The UI renders blocks by
// kind and never reassembles a message from deltas: deltas paint, the stored
// message is the truth. That split is why a reconnect shows the same thing the
// server has rather than whatever this tab happened to catch.
// ---------------------------------------------------------------------------

export type BlockKind =
  | "TEXT" | "THINKING" | "TOOL_USE" | "TOOL_RESULT" | "IMAGE" | "FILE" | "CODE";

export type MessageRole = "USER" | "ASSISTANT" | "SYSTEM";

export type TurnState = "STREAMING" | "COMPLETED" | "FAILED" | "CANCELLED";

export interface ContentBlock {
  kind: BlockKind;
  text: string | null;
  language: string | null;
  tool_id: string | null;
  tool_name: string | null;
  tool_input: Record<string, unknown>;
  content: string | null;
  is_error: boolean;
  /** Scope refused the call. Older stored rows predate the field and arrive
   *  undefined, which is why every reader treats it as optional rather than
   *  assuming a boolean is there. */
  denied?: boolean;
  media_type: string | null;
  data: string | null;
  path: string | null;
}

export interface ChatMessage {
  id: number;
  thread_id: number;
  seq: number;
  role: MessageRole;
  content: ContentBlock[];
  model_key: string | null;
  provider: string | null;
  state: TurnState;
  stop_reason: string | null;
  error: string | null;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cost: number;
  created_at: string;
}

/** One allowlisted check, and what it did in the working tree. */
export interface ThreadCheckRun {
  ran: boolean;
  reason: string;
  passed: boolean;
  seconds: number;
  checks: {
    kind: string;
    command: string;
    passed: boolean;
    seconds: number;
    failing: string[];
    timed_out: boolean;
    flaky: boolean;
    stderr_tail: string;
  }[];
}

export interface ThreadUsage {
  turns: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cost: number;
}

export interface ThreadRow {
  id: number;
  ref: string;
  title: string;
  model_key: string | null;
  workspace_id: number | null;
  msg_seq: number;
  archived_at: string | null;
  created_at: string;
  updated_at: string;
  usage: ThreadUsage;
}

export interface ThreadContextRow {
  id: number;
  kind: "DIRECTORY" | "FILE" | "DOCUMENT";
  path: string;
  label: string;
  note: string;
}

export interface ThreadDetail {
  thread: ThreadRow;
  messages: ChatMessage[];
  context: ThreadContextRow[];
}

/**
 * One Claude *plan* rating window — account-level, every session on the machine.
 *
 * Not to be confused with `ThreadUsage`, which is what a single conversation
 * cost. They are different scopes and are never combined.
 *
 * `used_tokens` is measured and always real. `percent_used` is null whenever
 * there is no authoritative denominator, and is never defaulted to zero: "no
 * data" and "none used" are opposite claims and must not render alike.
 */
export interface PlanWindow {
  key: "five_hour" | "seven_day";
  label: string;
  used_tokens: number;
  limit_tokens: number | null;
  percent_used: number | null;
  /** ISO timestamp the window rolls over, from the CLI's rate-limit event.
   *  Drives a live countdown when present. */
  resets_at: string | null;
  /** The CLI's own phrasing, shown when there is no timestamp to count down. */
  resets_text: string | null;
  status: string | null;
  messages: number;
  sessions: number;
  since: string;
}

export interface PlanUsage {
  available: boolean;
  reason: string | null;
  /** "pro", "max" … for labelling only. */
  plan: string | null;
  /** True when the CLI answered with real plan percentages. False means the
   *  windows carry measured token detail but no percentage, and `reason` says
   *  why — it is never filled in from an estimate. */
  authoritative: boolean;
  windows: PlanWindow[];
  generated_at: string;
  measured_at: string;
  /**
   * These figures were served from cache and a fresh read is running behind
   * them. Reading the CLI costs seconds, so a stale answer is shown at once
   * rather than a skeleton — this is how the panel says so without implying
   * the numbers are wrong. They were true when they were taken.
   */
  refreshing?: boolean;
}

export interface ModelOption {
  key: string;
  display_name: string;
  provider: string;
  context_window: number | null;
  max_output: number | null;
  input_price: number | null;
  output_price: number | null;
  capabilities: Record<string, unknown>;
  enabled: boolean;
  /** Whether it could answer right now. A listed-but-unavailable model is shown
   *  with its reason rather than hidden, so nobody wonders where it went. */
  available: boolean;
  reason: string | null;
}

/**
 * What the conversation socket sends.
 *
 * `turn_end` carries *every* row the turn produced, not just the last one: a
 * turn that used tools writes an assistant message asking for them, a user
 * message holding their results, and another assistant message with the answer.
 * Sending only the last would leave the transcript missing the work.
 */
export type TurnEvent =
  | { type: "message"; message: ChatMessage }
  | { type: "turn_start" }
  | { type: "text"; text: string }
  /** Real model reasoning only. Runtime progress arrives as `status`. */
  | { type: "thinking"; text: string }
  /** Neutral runtime progress - "Working", "Compacting context". Never labelled
   *  as thinking, because calling a spinner reasoning invents reasoning. */
  | { type: "status"; label: string }
  | { type: "tool_start"; tool: string; subject: string; id: string }
  | {
      type: "tool_result";
      tool: string;
      id: string;
      failed: boolean;
      /** Scope refused it. A refusal and a failure look identical to a
       *  spinner and mean opposite things to a person: one is the
       *  boundary working, the other is the work going wrong. */
      denied: boolean;
    }
  /** What the turn in flight has spent so far. A tool-using turn is several
   *  provider rounds and each reports its own, so this arrives more than once
   *  and each one supersedes the last. `cost` is null unless the provider
   *  priced its own turn - a computed price belongs to the registry, not here. */
  | {
      type: "usage";
      input_tokens: number;
      output_tokens: number;
      cache_read_tokens: number;
      cost: number | null;
    }
  | { type: "error"; detail: string }
  /** The server acknowledging a stop. `paused` distinguishes "I stopped it to
   *  add something" from "I do not want this", which is the only thing that
   *  differs between the two - a turn is one streamed request either way. */
  | { type: "stopped"; paused: boolean }
  | { type: "turn_end"; messages: ChatMessage[]; usage: ThreadUsage }
  | { type: "ignored" };

/**
 * What the turn in flight has spent, as the last `usage` event reported it.
 *
 * Separate from `ThreadUsage`, which is the conversation's running total and
 * only changes at `turn_end`. The runtime panel needs the first and was showing
 * the second, so every figure it drew during a turn described the turn before.
 */
export interface LiveTurnUsage {
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  /** Only where the provider priced its own turn. Null everywhere else. */
  cost: number | null;
}

/** One tool call as the transcript shows it while a turn is still running. */
export interface LiveActivity {
  id: string;
  tool: string;
  subject: string;
  /** `denied` is its own state, not a kind of `failed`. The model asked for
   *  something outside what this conversation may change; nothing went wrong. */
  state: "running" | "done" | "failed" | "denied";
}

/**
 * Open one conversation's live turn.
 *
 * A second socket, not a second architecture: the project socket tails the
 * durable event log for work in other processes, and a turn's deltas are
 * ephemeral and belong to one thread. Reconnects re-read the thread rather than
 * replaying, because the stored messages are the authority either way.
 */
/** What the composer's two controls actually send. */
export interface TurnOptions {
  /** Whether the model should reason before answering, where it can. */
  thinking?: boolean;
  /**
   * How hard. The provider's own vocabulary, lowercase.
   *
   * Not a union of three. The set differs per provider - the Anthropic API
   * takes `low | medium | high`, the Claude Code CLI also takes `xhigh` and
   * `max` - so the levels come from the model's `effort_levels` capability and
   * the server checks the value against that model's own list. Narrowing it
   * here would make the two levels only one provider has unreachable, which is
   * exactly what the hardcoded union did.
   */
  effort?: string | null;
}

export function converse(
  project: string,
  ref: string,
  onEvent: (event: TurnEvent) => void,
  onStatus: (connected: boolean) => void,
): {
  /** Whether the socket actually took it. See the note on `deliver` below. */
  send: (text: string, options?: TurnOptions) => boolean;
  pause: () => boolean;
  stop: () => boolean;
  close: () => void;
} {
  let socket: WebSocket | null = null;
  let timer: number | undefined;
  let closed = false;

  const open = () => {
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    socket = new WebSocket(
      `${scheme}://${window.location.host}/api/ws/threads/${project}/${ref}`,
    );
    socket.onopen = () => onStatus(true);
    socket.onmessage = (raw) => onEvent(JSON.parse(raw.data) as TurnEvent);
    socket.onclose = () => {
      onStatus(false);
      if (!closed) timer = window.setTimeout(open, 2000);
    };
  };
  open();

  /**
   * Hand one frame to the socket, and say whether it went.
   *
   * `WebSocket.send` is not safe to call blind, and its two failure modes are
   * different: on CONNECTING it throws, and on CLOSING or CLOSED it *discards
   * the frame silently and returns normally*. The second is what lost messages.
   * The composer disabled its Send button while reconnecting but Enter went
   * straight past that check, so a message typed during the two-second retry
   * window was dropped by the browser, reported by nobody, and cleared from the
   * composer on the next line.
   *
   * So the state is checked rather than the call being attempted, and the
   * answer comes back to the caller. A transport that cannot say whether it
   * delivered something forces every caller above it to assume that it did.
   */
  const deliver = (frame: unknown): boolean => {
    if (!socket || socket.readyState !== WebSocket.OPEN) return false;
    try {
      socket.send(JSON.stringify(frame));
      return true;
    } catch {
      // A socket that failed between the check and the call. Rare, and the
      // honest answer is still "not delivered".
      return false;
    }
  };

  return {
    /** Per turn, never stored on the thread: asking for a cheap answer to one
     *  question and a careful one to the next is the normal case. The server
     *  refuses an effort outside its allowlist rather than defaulting, so a
     *  turn never quietly runs at a level nobody asked for. */
    send: (text: string, options: TurnOptions = {}) =>
      deliver({
        type: "say",
        text,
        thinking: options.thinking ?? true,
        effort: options.effort ?? null,
      }),
    /** Pause the running turn, allowing resumption later. */
    pause: () => deliver({ type: "pause" }),
    /** Stop the running turn completely. */
    stop: () => deliver({ type: "cancel" }),
    close: () => {
      closed = true;
      if (timer) window.clearTimeout(timer);
      socket?.close();
    },
  };
}

export interface AgentUpdateInput {
  adapter?: string;
  provider?: string;
  account?: string;
  max_concurrent?: number;
  daily_token_budget?: number | null;
  config_dir?: string;
}

/**
 * The acknowledgement a lifecycle action returns.
 *
 * Deliberately thin. It says the request was accepted, not that the transition
 * finished - pausing a run takes as long as the agent takes to wind down. The
 * authoritative state always comes from a re-read, never from this shape.
 */
export interface ActionAck {
  ok: boolean;
  ref?: string;
  state?: TaskState;
  status?: string;
  message?: string;
}

export interface ScheduleRunResult {
  ok: boolean;
  slots: { task: string; agent: string }[];
  status?: string;
  message?: string;
}

export interface AgentMutationResult {
  ok: boolean;
  agent: Record<string, unknown>;
  capabilities: Record<string, unknown>;
}

export interface AgentDeleteResult {
  ok: boolean;
  deleted: boolean;
  name: string;
}

export interface TaskCreateInput {
  title: string;
  objective?: string;
  /**
   * Repo-relative paths the requester attached. The server validates them,
   * records them against the task and declares the read scope they imply - the
   * browser sends paths and nothing else.
   */
  context?: string[];
  scope?: string[];
  read_scope?: string[];
  depends_on?: string[];
  risk?: "LOW" | "MEDIUM" | "HIGH";
  max_runtime?: number;
  max_retries?: number;
  max_tokens?: number;
  max_cost?: number;
}

export interface TaskRunOptions {
  agent?: string;
  timeout?: number;
  unsafe_no_scope?: boolean;
  no_verify?: boolean;
}

export interface SchedulePlan {
  halted: boolean;
  halt_reason: string;
  slots: { task: string; agent: string; reason: string }[];
  skipped: { task: string; reason: string }[];
  notes: string[];
}

export interface AdapterItem {
  key: string;
  display_name: string;
}

export interface AgentRegisterInput {
  name: string;
  adapter: string;
  provider?: string;
  account?: string;
  max_concurrent?: number;
  daily_tokens?: number;
  config_dir?: string;
}

export interface HandoffResult {
  ok: boolean;
  markdown: string;
  summary: string;
}

export interface CheckpointResult {
  ok: boolean;
  checkpoint: Record<string, unknown>;
  closed_abandoned_run: boolean;
}

/**
 * Live updates.
 *
 * The socket carries a snapshot, then event batches and periodic overview ticks.
 * It reconnects on close because the interesting case - the backend restarting
 * while agents keep working - is exactly when somebody is watching the screen.
 */
export function connect(
  project: string,
  onMessage: (message: { type: string; overview?: Overview; events?: RunEvent[] }) => void,
  onStatus: (connected: boolean) => void,
): () => void {
  let socket: WebSocket | null = null;
  let timer: number | undefined;
  let closed = false;

  const open = () => {
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    socket = new WebSocket(`${scheme}://${window.location.host}/api/ws/${project}`);
    socket.onopen = () => onStatus(true);
    socket.onmessage = (raw) => onMessage(JSON.parse(raw.data));
    socket.onclose = () => {
      onStatus(false);
      if (!closed) timer = window.setTimeout(open, 2000);
    };
  };
  open();

  return () => {
    closed = true;
    if (timer) window.clearTimeout(timer);
    socket?.close();
  };
}
