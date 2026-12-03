// Types mirror pegasus/models.py and the composed read models in pegasus/api.py.
// Nothing here is a UI invention: if a field is not in the backend, it is not here.

export type TaskState =
  | "DISCOVERED" | "PLANNED" | "READY" | "ASSIGNED" | "RUNNING" | "CHECKPOINTED"
  | "VERIFYING" | "REVIEWING" | "COMPLETED" | "BLOCKED" | "FAILED" | "INTERRUPTED"
  | "QUOTA_EXHAUSTED" | "AUTH_ERROR" | "CONFLICT" | "TEST_FAILURE" | "NO_CHECKS"
  | "INTEGRATION_FAILURE" | "BUDGET_EXCEEDED" | "NEEDS_HUMAN" | "PAUSED"
  | "CANCELLED" | "SUPERSEDED" | "REOPENED";

export type RiskTier = "LOW" | "MEDIUM" | "HIGH";
export type RunState = "STARTING" | "RUNNING" | "TERMINATING" | "FINISHED";
export type ExitClass =
  | "SUCCESS" | "QUOTA_LIMIT" | "AUTH_ERROR" | "CRASH" | "TIMEOUT"
  | "CANCELLED" | "PAUSED" | "VERIFICATION_FAILURE";
export type EdgeKind = "DEPENDS_ON" | "SPAWNED_BY" | "CONFLICTS_WITH" | "SUPERSEDES" | "REOPENS";
export type ScopeMode = "READ" | "WRITE" | "DENY";
export type CheckKind = "TEST" | "LINT" | "TYPECHECK" | "BUILD" | "E2E";
export type MemoryKind = "DECISION" | "CONSTRAINT" | "GOTCHA" | "CONVENTION" | "ARCHITECTURE";
export type ContextKind = "DIRECTORY" | "FILE" | "DOCUMENT";
export type MessageRole = "USER" | "ASSISTANT" | "SYSTEM";
export type BlockKind = "TEXT" | "THINKING" | "TOOL_USE" | "TOOL_RESULT" | "IMAGE" | "FILE" | "CODE";
export type TurnState = "STREAMING" | "COMPLETED" | "FAILED" | "CANCELLED";

export interface Project {
  id: number;
  name: string;
  repo_path: string;
  default_branch: string;
  stack: Record<string, unknown>;
  provision_profile: Record<string, unknown>;
  task_seq: number;
  thread_seq: number;
  created_at: string;
  updated_at: string;
  hidden_at?: string | null;
  /** Asked of the disk on every read: false when the folder was moved or deleted. */
  folder_exists: boolean;
  /** Put out of sight by a person; its tasks and chats are kept. */
  hidden: boolean;
  /** Which tier's database holds it. Fixed for the project's life. */
  tier: "personal" | "work";
}

/** A removed project's backup zip (pegasus/projects_admin.py `Backup.view`). */
export interface ProjectBackup {
  file: string;
  project: string;
  tier: "personal" | "work";
  repo_path: string;
  created_at: string;
  schema_version: number;
  size: number;
  counts: Record<string, number>;
  attachments: number;
}

/** What a removal did (`RemovalResult.view`). `kept` lists Pegasus files left in place, with why. */
export interface ProjectRemoval {
  project: string;
  tier: "personal" | "work";
  backup: ProjectBackup;
  backup_path: string;
  counts: Record<string, number>;
  removed_files: string[];
  kept: string[];
}

/** A failure explained for a person (pegasus/userfacing.py). */
export interface ErrorAction {
  kind: "sign_in" | "locate_folder" | "install" | "retry" | "switch_model" | "settings";
  provider?: string;
  /** The account to sign in to, when it is not the provider's default. */
  account?: string;
}
export interface ErrorInfo {
  title: string;
  message: string;
  action: ErrorAction | null;
  /** The raw error, for "Show details". */
  technical: string;
}

/** An AI account a CLI holds (pegasus/accounts.py). */
export interface AccountStatus {
  provider: string;
  label: string;
  installed: boolean;
  /** null when the CLI's answer could not be read. */
  signed_in: boolean | null;
  detail: string;
  account: string | null;
  /** "in_app": the whole sign-in runs in Pegasus. "window": the CLI's own window. */
  sign_in: "in_app" | "window";
  can_sign_out: boolean;
  checked_at: number;
  /** The registry account this describes ("claude-default", "claude-2"). */
  key: string;
  /** The person's name for it. */
  name: string;
  tier: "personal" | "work";
  /** True: a login folder of its own, separate from the Claude app and terminals. */
  own_folder: boolean;
  /** The first account of its kind: used when a chat has not chosen one. Cannot be removed. */
  is_default: boolean;
  /** Environment variables that would have overridden this login and were ignored. */
  overrides_ignored: string[];
}
export interface LoginView {
  id: string;
  provider: string;
  state: "starting" | "waiting" | "succeeded" | "failed" | "cancelled";
  message: string;
  url: string | null;
  accepts_code: boolean;
  started_at: number;
  key: string;
  email: string | null;
}

export interface Task {
  id: number;
  project_id: number;
  ref: string;
  title: string;
  objective: string;
  state: TaskState;
  risk_tier: RiskTier;
  branch: string | null;
  base_commit: string | null;
  max_wall_seconds: number | null;
  max_retries: number;
  max_tokens: number | null;
  max_cost: number | null;
  attempt_count: number;
  stop_requested: "pause" | "cancel" | null;
  stop_requested_by: string | null;
  stop_requested_at: string | null;
  /** The conversation this task came out of (spawned or adopted), if any. */
  origin_thread_id?: number | null;
  created_at: string;
  updated_at: string;
}

export interface TaskFile {
  id: number;
  task_id: number;
  path_glob: string;
  mode: ScopeMode;
  predicted: boolean;
  created_at: string;
}

export interface ContextItem {
  path: string;
  display?: string;
  kind: ContextKind;
  exists?: boolean;
  valid?: boolean;
  inside_repo?: boolean;
  size_bytes?: number | null;
  reason?: string | null;
  label?: string;
  note?: string;
  attached_at?: string;
}

export interface Run {
  id: number;
  task_id: number;
  agent_id: number;
  workspace_id: number | null;
  attempt: number;
  resumed_from: number | null;
  state: RunState;
  pid: number | null;
  heartbeat_at: string | null;
  started_at: string;
  ended_at: string | null;
  exit_class: ExitClass | null;
  exit_detail: string | null;
  input_tokens: number;
  output_tokens: number;
  cost: number;
  agent?: string | null;
}

export interface Workspace {
  id: number;
  path: string;
  branch: string | null;
  state: string;
  provision_seconds: number | null;
  disk_bytes: number | null;
  last_used_at: string | null;
}

export interface Checkpoint {
  id: number;
  task_id: number;
  run_id: number;
  from_seq: number;
  to_seq: number;
  phase: string | null;
  summary: string;
  done: string[];
  undone: string[];
  files_changed: string[];
  blockers: string[];
  git_state: Record<string, unknown>;
  test_state: Record<string, unknown>;
  memory_refs: number[];
  created_at: string;
}

export interface Decision {
  id: number;
  task_id: number;
  run_id: number | null;
  statement: string;
  rationale: string;
  created_at: string;
}

export interface Verification {
  id: number;
  task_id: number;
  run_id: number | null;
  baseline_id: number | null;
  kind: "BASELINE" | "TASK" | "INTEGRATION";
  commit_sha: string | null;
  passed: boolean | null;
  newly_failing: string[];
  still_failing: string[];
  newly_passing: string[];
  flaky: string[];
  duration_seconds: number | null;
  detail: Record<string, unknown>;
  created_at: string;
}

export interface Review {
  id: number;
  task_id: number;
  risk_tier: RiskTier;
  required_human: boolean;
  approved_by: string | null;
  approved_at: string | null;
  notes: string;
  created_at: string;
}

export interface ScopeDenial {
  task_id: number;
  task_ref: string;
  run_id: number;
  ts: string;
  path: string;
  intent: string;
  reason: string;
}

export interface TaskDetail {
  task: Task;
  context: ContextItem[];
  scope: TaskFile[];
  depends_on: Task[];
  unblocks: Task[];
  conflicts_with: Task[];
  runs: Run[];
  workspace: Workspace | null;
  checkpoint: Checkpoint | null;
  output: RunOutput | null;
  decisions: Decision[];
  verifications: Verification[];
  review: Review | null;
  denials: ScopeDenial[];
  /** Ref of the conversation this task came out of, when there was one. */
  origin_thread?: string | null;
  /** Set by approve when another gate held integration: the approval stands,
   *  and the merge was handed to a background process. */
  integration_queued?: string;
}

/** The latest attempt's final answer - for a report task, the deliverable. */
export interface RunOutput {
  run_id: number;
  attempt: number;
  agent: string | null;
  ended_at: string | null;
  markdown: string;
}

export interface Baseline {
  id: number;
  project_id: number;
  commit_sha: string;
  captured_at: string;
  duration_seconds: number | null;
  failing: string[];
  totals: Record<string, unknown>;
}

export interface ProviderBudget {
  name: string;
  max_concurrent: number;
  tokens_today: number;
  daily_token_budget: number | null;
  cost_today: number;
  daily_cost_budget: number | null;
  exhausted: boolean;
}

export interface Budget {
  scheduling_halted: boolean;
  halt_reason: string | null;
  consecutive_failures: number;
  breaker_reset_at: string | null;
  threshold: number;
  providers: ProviderBudget[];
}

export interface Overview {
  project: Project;
  tasks: {
    total: number;
    completed: number;
    active: number;
    settled: number;
    by_state: Partial<Record<TaskState, number>>;
  };
  budget: Budget;
  integration: {
    branch: string;
    exists: boolean;
    head: string | null;
    workspace: string | null;
    integrated: string[];
  };
  baseline: Baseline | null;
}

export interface Agent {
  id: number;
  name: string;
  adapter: string;
  provider_id: number;
  version: string | null;
  capabilities: Record<string, unknown>;
  enabled: boolean;
  created_at: string;
}

export interface Provider {
  id: number;
  name: string;
  account_label: string;
  max_concurrent: number;
  daily_token_budget: number | null;
  daily_cost_budget: number | null;
  reports_usage: boolean;
  created_at: string;
}

export interface AgentRow {
  agent: Agent;
  provider: Provider;
  run: Run | null;
  task: Task | null;
  busy: boolean;
  run_count: number;
}

export interface BlockedView {
  tasks: { task: Task; waiting_for: Task[]; conflicts_with: Task[] }[];
  scheduling_halted: boolean;
  halt_reason: string | null;
  exhausted_providers: string[];
}

export interface RunEvent {
  id: number;
  run_id: number;
  seq: number;
  ts: string;
  kind: string;
  payload: Record<string, unknown>;
}

export interface ActivityEvent {
  event: RunEvent;
  task_ref: string;
  attempt: number;
}

export interface Commit {
  sha: string;
  short_sha: string;
  author_name: string;
  author_email: string;
  committed_at: string;
  subject: string;
}

export interface ActivityView {
  events: ActivityEvent[];
  commits: Commit[];
  branch: string | null;
}

export interface AttentionItem {
  task: Task;
  reason: string;
  review: Review | null;
  can_approve: boolean;
}

export interface GraphView {
  nodes: { ref: string; id: number; title: string; state: TaskState; risk: RiskTier }[];
  edges: { from: string; to: string; kind: EdgeKind; reason: string | null }[];
  cycle: string[] | null;
}

export interface ScheduleView {
  halted: boolean;
  halt_reason: string | null;
  slots: { task: string; agent: string; reason: string }[];
  skipped: { task: string; reason: string }[];
  notes: string[];
}

export interface ActionResult {
  ok: boolean;
  ref: string;
  state: TaskState;
  status: string;
  message?: string;
  already_requested?: boolean;
  pid?: number;
}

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

export interface TaskPrompt {
  objective: string;
  objective_is_title: boolean;
  instructions: string;
  provisioned: boolean;
  resumes_from_checkpoint: boolean;
  note: string | null;
}

/** `GET /api/doctor`: can this machine run PEGASUS (pegasus/doctor.py). */
export interface DoctorCheck {
  key: string;
  label: string;
  ok: boolean;
  /** A required check failing means PEGASUS cannot work, or is unsafe, here. */
  required: boolean;
  detail: string;
  fix: string;
}
export interface DoctorReport {
  checks: DoctorCheck[];
  ready: boolean;
  has_agent: boolean;
}

export interface DiffFile {
  path: string;
  change: string;
  orig_path?: string | null;
  insertions: number;
  deletions: number;
  in_scope?: boolean;
  untracked?: boolean;
}

/** The review gate's routing decision (section 11.5), computed by the backend. */
export interface RiskAssessment {
  tier: RiskTier;
  declared: RiskTier;
  reasons: string[];
  requires_human: boolean;
}

export interface DiffView {
  available: boolean;
  reason: string | null;
  base: string | null;
  head: string | null;
  files: DiffFile[];
  insertions: number;
  deletions: number;
  churn?: number;
  write_scope?: string[];
  /** The tier these changes would reach as a task (conversation diffs only). */
  risk?: RiskAssessment;
  text: string;
  path: string | null;
  attributable?: boolean;
}

/** One working-tree change as the adopt dialog sees it. */
export interface AdoptFile {
  path: string;
  change: string;
  orig_path: string | null;
  insertions: number;
  deletions: number;
  untracked: boolean;
  /** Inside the conversation's write grants (both sides of a rename). */
  in_scope: boolean;
  /** Echoed back on adopt, so a file edited after the preview is refused. */
  fingerprint: string | null;
  /** Why this path can never be adopted, whatever is selected. */
  refused: string | null;
}

export interface AdoptPreview {
  available: boolean;
  reason: string;
  head: string | null;
  branch: string | null;
  default_branch: string;
  files: AdoptFile[];
  selected: string[];
  write_scope: string[];
  widened: string[];
  riders: { sha: string; short_sha: string; subject: string }[];
  riders_total: number;
  risk: RiskAssessment;
  needs_approval: boolean;
  approval_reasons: string[];
  no_checks: boolean;
  baseline: "exact" | "fallback" | "none";
  baseline_commit: string | null;
  open_tasks: { ref: string; title: string; state: TaskState }[];
  max_files: number;
}

export interface AdoptResult {
  ref: string;
  state: TaskState;
  commit: string;
  files: string[];
  widened: string[];
  riders: number;
  settle: { started: boolean; reason: string; pid: number | null };
}

export interface Handoff {
  ok: boolean;
  markdown: string;
  summary: unknown;
}

export interface BrowseEntry {
  name: string;
  path: string;
  kind: ContextKind | string;
  size_bytes: number | null;
}

export interface BrowseView {
  path: string;
  parent: string | null;
  entries: BrowseEntry[];
}

export interface Adapter {
  key: string;
  display_name: string;
}

export interface SettingDef {
  key: string;
  label: string;
  help: string;
  type: "int" | "bool" | "choice" | "str" | "float" | string;
  value: unknown;
  default: unknown;
  source: "CONFIGURED" | "DEFAULT";
  choices: string[] | null;
  minimum: number | null;
  maximum: number | null;
  nullable: boolean;
  developer_only: boolean;
  warning: string | null;
  read_by: string | string[] | null;
  /** For type "model": the enabled models it may name (phase 7's fallback settings). */
  model_choices?: { key: string; display_name: string }[];
}

export interface SettingsView {
  scope: string;
  note: string;
  groups: { key: string; label: string; settings: SettingDef[] }[];
}

export interface VerificationCommand {
  id: number;
  project_id: number;
  kind: CheckKind;
  command: string;
  working_dir: string | null;
  timeout_seconds: number;
  source: "DETECTED" | "CONFIGURED";
  enabled: boolean;
  created_at: string;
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
  verification_commands: VerificationCommand[];
  check_kinds: CheckKind[];
  can_complete_tasks: boolean;
  why_not: string | null;
  baseline: Baseline | null;
  stack: Record<string, unknown>;
}

export interface DetectedConfig {
  stack: Record<string, unknown>;
  commands: { kind: CheckKind; command: string; working_dir: string | null }[];
  install_commands: unknown;
}

export interface LogRow {
  id: number;
  ts: string;
  level: string;
  event: string;
  component: string;
  message: string;
  project_id: number | null;
  task_id: number | null;
  task_ref: string | null;
  thread_ref: string | null;
  run_id: number | null;
  agent: string | null;
  duration_ms: number | null;
  fields: Record<string, unknown> | string | null;
}

export interface LogPage {
  logs: LogRow[];
  next_cursor: number | null;
  count: number;
}

export interface LogFacets {
  components: string[];
  events: string[];
  agents: string[];
  levels: string[];
}

export interface ModelInfo {
  key: string;
  display_name: string;
  provider: string;
  context_window: number | null;
  max_output: number | null;
  input_price: number | null;
  output_price: number | null;
  capabilities: Record<string, unknown> & { effort_levels?: string[]; runtime?: string | boolean; alias?: string };
  /** What holds this model's file writes to a chat's grants. "advisory" means nothing does. */
  write_boundary: "gateway" | "hook" | "advisory";
  enabled: boolean;
  available: boolean;
  reason: string | null;
  /** Whether the CLI behind this model is signed in, as last checked; null if unknown or not a CLI. */
  signed_in?: boolean | null;
  /** For a Claude Code alias: the version it last resolved to ("5.5"), once it has answered. */
  version?: string;
}

export interface PlanWindow {
  key: string;
  label: string;
  used_tokens: number;
  limit_tokens: number | null;
  percent_used: number | null;
  resets_at: string | null;
  resets_text: string | null;
  status: string | null;
  messages: number;
  sessions: number;
  since: string | null;
}

export interface PlanUsage {
  available: boolean;
  reason: string | null;
  plan: string | null;
  authoritative: boolean;
  windows: PlanWindow[];
  generated_at: string | null;
  measured_at: string | null;
  refreshing: boolean;
}

export interface InsightsDaily {
  date: string;
  prompts: number;
  coached: number;
  flagged: number;
  average_score: number | null;
}

export interface ConversationInsights {
  days: number;
  start_date: string;
  end_date: string;
  tier: "personal" | "work";
  scope: "project" | "tier";
  project_count: number;
  project_names: string[];
  summary: {
    prompts: number;
    reviewed_prompts: number;
    flagged_prompts: number;
    flagged_share: number | null;
    average_score: number | null;
    input_tokens: number;
    output_tokens: number;
    cost: number;
    model_switches: number;
    fallbacks: number;
  };
  daily: InsightsDaily[];
  outcomes: {
    sent_improved: number;
    sent_original: number;
    skipped: number;
    timed_out: number;
  };
  issues: { issue: string; count: number }[];
  models: {
    model_key: string;
    provider: string;
    source: "chat" | "coach";
    turns: number;
    input_tokens: number;
    output_tokens: number;
    cost: number | null;
    cost_unknown_turns: number;
  }[];
  threads: {
    project: string;
    ref: string;
    title: string;
    model_switches: number;
    fallbacks: number;
  }[];
}

export interface Memory {
  id: number;
  project_id: number;
  kind: MemoryKind;
  statement: string;
  detail: string;
  confidence: number;
  source_task_id: number | null;
  source_run_id: number | null;
  source_commit: string | null;
  source_paths: string[];
  invalidated_at: string | null;
  invalidated_reason: string | null;
  confirmed_at: string | null;
  confirmed_by: string | null;
  proposed_by: string | null;
  created_at: string;
  updated_at: string;
}

export interface MemoryView {
  entries: Memory[];
  live: number;
  revoked: number;
  conflicts: { left: Memory; right: Memory }[];
  proposals: Memory[];
}

export interface ThreadUsage {
  turns: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cost: number;
}

/** GET /api/projects/{p}/working-tree - what Home shows about Git. */
export interface WorkingTreeSummary {
  branch: string | null;
  detached?: boolean;
  /** Uncommitted files, tracked and untracked; null when git could not be read. */
  changed: number | null;
  error: string | null;
}

export interface Thread {
  id: number;
  project_id: number;
  ref: string;
  title: string;
  model_key: string | null;
  workspace_id: number | null;
  msg_seq: number;
  provider_session: string | null;
  archived_at: string | null;
  /** Set while the chat is pinned to the top of the list (schema v16). */
  pinned_at?: string | null;
  title_source?: string;
  /** The automatic prompt coach here (schema v17): "" follows the setting, "off" is off. */
  coach?: "" | "off";
  /** Automatic fallback on a usage limit (schema v18): "" off, "on" on. */
  fallback?: "" | "on";
  /** This chat's own fallback model; null follows the setting. */
  fallback_model?: string | null;
  /** How edits are decided here (schema v19, plan phase 6). */
  permission_mode?: PermissionMode;
  created_at: string;
  updated_at: string;
  usage?: ThreadUsage;
  cold_cache?: boolean;
  /** The account chosen for this chat (schema v15); null means the tier's default. */
  account_key?: string | null;
  /** From choosing an account: whether the next turn re-sends the conversation. */
  catch_up?: boolean;
}

export interface ContentBlock {
  kind: BlockKind;
  text?: string | null;
  language?: string | null;
  tool_id?: string | null;
  tool_name?: string | null;
  tool_input?: Record<string, unknown>;
  content?: string | null;
  is_error?: boolean;
  denied?: boolean;
  media_type?: string | null;
  data?: string | null;
  path?: string | null;
}

export interface Message {
  /** The AI account that answered (schema v14); null for user turns and older ones. */
  account_key?: string | null;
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
  /** The error explained for a person, when there is one. */
  error_info?: ErrorInfo;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cost: number;
  created_at: string;
}

export interface ThreadContext {
  id: number;
  thread_id: number;
  kind: ContextKind;
  path: string;
  label: string;
  note: string;
  created_at: string;
}

export interface ThreadFile {
  id: number;
  thread_id: number;
  path_glob: string;
  mode: ScopeMode;
  granted_by: string;
  created_at: string;
}

export interface ThreadDetail {
  thread: Thread;
  messages: Message[];
  context: ThreadContext[];
  /** Tasks that came out of this conversation, spawned or adopted. */
  tasks?: { ref: string; title: string; state: TaskState }[];
  /** Prompt-coach reviews behind sent messages (for the "Refined by Gemini" marker). */
  coach_reviews?: CoachReview[];
}

/* ---------- The Gemini prompt coach (plan phase 4) ---------- */

export interface CoachQuestion {
  id: string;
  text: string;
  options: string[];
  multi: boolean;
}

export interface CoachAnswer {
  choices: string[];
  other: string;
}

export type CoachVerdict = "pending" | "clear" | "needs_context" | "timed_out" | "error";
export type CoachOutcome = "sent_improved" | "sent_original" | "skipped" | "timed_out" | "abandoned";

export interface CoachReview {
  id: number;
  trigger: "auto" | "manual";
  verdict: CoachVerdict;
  score: number | null;
  issues: string[];
  questions: CoachQuestion[];
  answers: Record<string, CoachAnswer>;
  original: string;
  final: string | null;
  outcome: CoachOutcome | null;
  latency_ms: number | null;
  coach_model: string | null;
  message_id: number | null;
  error: string | null;
}

export interface VoiceStatus {
  installed: boolean;
  downloaded: boolean;
  state: "missing" | "idle" | "downloading" | "failed" | "ready";
  model: string;
  size_mb: number;
  error?: string | null;
  reason: string;
}

export interface CoachStatus {
  available: boolean;
  reason: string;
  mode: "auto" | "manual" | "off";
  /** Whether a send here is reviewed automatically when it looks weak. */
  auto: boolean;
  chat: "" | "off";
}

export type CoachResult =
  | { status: "unavailable"; reason: string }
  | { status: "not_needed"; reasons: string[] }
  | { status: "reviewed"; review: CoachReview };

export interface ThreadScope {
  write: ThreadFile[];
  shell_policy: string;
}

export interface CheckResult {
  kind: string;
  command: string;
  passed: boolean;
  seconds: number;
  failing: string[];
  timed_out: boolean;
  flaky: string[] | boolean;
  stderr_tail: string;
}

export interface ChecksRun {
  ran: boolean;
  reason: string | null;
  /** Nothing newly failing against the baseline; all-green when there is none. */
  passed: boolean | null;
  seconds: number;
  checks: CheckResult[];
  /** Whether a baseline was compared against at all. */
  compared?: boolean;
  baseline_commit?: string | null;
  /** The baseline is at HEAD, not a fallback from an older commit. */
  baseline_exact?: boolean;
  newly_failing?: string[];
  still_failing?: string[];
  newly_passing?: string[];
  flaky?: string[];
}

// Server -> client messages on the chat socket.
/** ask: outside the grants, pause and ask; auto: outside the grants, refuse; plan: no edits, answer with a plan. */
export type PermissionMode = "ask" | "auto" | "plan";

/** A tool call the Claude Code hook is holding for the person (pegasus/permissions.py). */
export interface PermissionRequest {
  id: number;
  tool: string;
  kind: "path" | "command";
  target: string;
  reason: string;
  suggested_glob: string | null;
  status: "pending" | "allowed" | "denied";
  decision: "once" | "path" | "deny" | "timeout" | "stopped" | null;
  created_at: string;
  /** Seconds the hook waits before refusing on its own. */
  expires_in: number;
}

export type TurnEvent =
  | { type: "message"; message: Message }
  | { type: "permission"; request: PermissionRequest }
  | { type: "permission_settled"; request: PermissionRequest }
  | { type: "turn_start" }
  | { type: "title"; title: string }
  | { type: "text"; text: string }
  | { type: "thinking"; text: string }
  // `state` is set for a CLI runtime's lifecycle (STARTING, READY, RUNNING,
  // IDLE, STOPPING, STOPPED, CRASHED); `label` is always what is shown.
  | { type: "status"; label: string; state?: string }
  | { type: "tool_start"; tool: string; subject: string; id: string }
  | { type: "tool_result"; tool: string; id: string; failed: boolean; denied: boolean }
  | { type: "usage"; input_tokens: number; output_tokens: number; cache_read_tokens: number; cost: number | null }
  | { type: "error"; detail: string; info?: ErrorInfo }
  | { type: "stopped"; paused: boolean }
  | { type: "turn_end"; messages: Message[]; usage: ThreadUsage }
  // A usage limit: the turn starts again on the other vendor's model (phase 7).
  | { type: "fallback"; note: string; from_model: string; to_model: string; from_provider: string; to_provider: string }
  | { type: "ignored" };

// Server -> client messages on the project socket.
export type ProjectEvent =
  | { type: "snapshot"; overview: Overview; events: ActivityEvent[] }
  | { type: "events"; events: ActivityEvent[] }
  | { type: "tick"; overview: Overview }
  | { type: "error"; detail: string };

/** GET /api/projects/{name}/files - what the chat's Files pane can open. */
export interface FileListing {
  paths: string[];
  untracked: string[];
  truncated: boolean;
  error: string | null;
}

/** GET /api/projects/{name}/file - one file, read-only and bounded. */
export interface FileContent {
  path: string;
  exists: boolean;
  size: number | null;
  binary: boolean;
  truncated: boolean;
  text: string | null;
}

/** GET /api/projects/{p}/threads/{ref}/fallback - automatic fallback in one chat (phase 7). */
export interface FallbackView {
  available: boolean;
  /** Why it cannot be on here (a Work project), when it cannot. */
  reason: string | null;
  on: boolean;
  fallback_model: string | null;
  /** Provider that hits a limit -> the model the chat would continue on. */
  targets: Record<string, { key: string; display_name: string } | null>;
  /** Provider -> its enabled models, for the chat's own choice. */
  choices: Record<string, { key: string; display_name: string }[]>;
}
