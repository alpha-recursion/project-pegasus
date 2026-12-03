import type { RiskTier, Task, TaskState } from "../api/types";

/*
 * How each backend state is *shown*, and which buttons may be drawn for it.
 * These sets copy the backend's own (enums.py / lifecycle.py): the backend
 * still decides every transition, and a 409 is surfaced if we are ever wrong.
 */

export type Tone = "neutral" | "info" | "accent" | "success" | "warn" | "danger" | "violet";

interface StateMeta {
  label: string;
  tone: Tone;
  hint: string;
}

export const STATE_META: Record<TaskState, StateMeta> = {
  DISCOVERED: { label: "Discovered", tone: "neutral", hint: "Proposed; promote from the CLI before it can run" },
  PLANNED: { label: "Planned", tone: "neutral", hint: "Planned; not yet promoted to ready" },
  READY: { label: "Ready", tone: "info", hint: "Can start now" },
  ASSIGNED: { label: "Assigned", tone: "accent", hint: "An agent is being started" },
  RUNNING: { label: "Running", tone: "accent", hint: "An agent is working on it" },
  CHECKPOINTED: { label: "Checkpointed", tone: "info", hint: "Progress saved; can continue" },
  VERIFYING: { label: "Verifying", tone: "accent", hint: "Running the project's checks" },
  REVIEWING: { label: "In review", tone: "violet", hint: "Waiting for approval" },
  COMPLETED: { label: "Completed", tone: "success", hint: "Merged and re-verified on the integration branch" },
  BLOCKED: { label: "Blocked", tone: "warn", hint: "Waiting on unfinished dependencies" },
  FAILED: { label: "Failed", tone: "danger", hint: "The agent gave up" },
  INTERRUPTED: { label: "Interrupted", tone: "warn", hint: "The run died; resumable from its checkpoint" },
  QUOTA_EXHAUSTED: { label: "Quota exhausted", tone: "warn", hint: "Provider quota ran out; another agent can continue" },
  AUTH_ERROR: { label: "Auth error", tone: "danger", hint: "The agent could not authenticate" },
  CONFLICT: { label: "Conflict", tone: "danger", hint: "Git could not merge; needs a rebase" },
  TEST_FAILURE: { label: "Checks failed", tone: "danger", hint: "Newly failing checks against the baseline" },
  NO_CHECKS: { label: "No checks configured", tone: "neutral", hint: "Nothing was verified: add verification commands, then re-verify" },
  INTEGRATION_FAILURE: { label: "Integration failed", tone: "danger", hint: "Green alone, red once merged" },
  BUDGET_EXCEEDED: { label: "Over budget", tone: "warn", hint: "Ran out of room; the work is not wrong" },
  NEEDS_HUMAN: { label: "Needs you", tone: "danger", hint: "Escalated for a human decision" },
  PAUSED: { label: "Paused", tone: "neutral", hint: "Stopped on request; resumes from its checkpoint" },
  CANCELLED: { label: "Cancelled", tone: "neutral", hint: "Cancelled" },
  SUPERSEDED: { label: "Superseded", tone: "neutral", hint: "Replaced by another task" },
  REOPENED: { label: "Reopened", tone: "info", hint: "Reopened after completion" },
};

export const LIVE: TaskState[] = ["ASSIGNED", "RUNNING", "VERIFYING"];
export const RESUMABLE: TaskState[] = [
  "CHECKPOINTED", "INTERRUPTED", "QUOTA_EXHAUSTED", "BUDGET_EXCEEDED",
  "TEST_FAILURE", "NO_CHECKS", "INTEGRATION_FAILURE", "CONFLICT", "PAUSED",
];
export const REOPENABLE: TaskState[] = ["COMPLETED", "CANCELLED"];

/** The groups the task filter panel offers, in the order a person triages. */
export const STATE_GROUPS: { key: string; label: string; states: TaskState[] }[] = [
  { key: "live", label: "Running", states: LIVE },
  {
    key: "attention",
    label: "Needs attention",
    states: ["REVIEWING", "NEEDS_HUMAN", "AUTH_ERROR", "CONFLICT", "TEST_FAILURE", "NO_CHECKS", "INTEGRATION_FAILURE", "FAILED"],
  },
  { key: "waiting", label: "Waiting", states: ["READY", "BLOCKED", "DISCOVERED", "PLANNED", "REOPENED"] },
  { key: "resumable", label: "Resumable", states: ["CHECKPOINTED", "INTERRUPTED", "QUOTA_EXHAUSTED", "BUDGET_EXCEEDED", "PAUSED"] },
  { key: "done", label: "Done", states: ["COMPLETED", "CANCELLED", "SUPERSEDED"] },
];

export type TaskAction = "run" | "continue" | "pause" | "cancel" | "reopen" | "requeue" | "approve" | "settle";

/** States where the work is on the branch and only the gates are left, so the
 *  checks can be re-run with no agent (`pegasus task settle`). */
const SETTLEABLE: TaskState[] = ["NO_CHECKS", "INTEGRATION_FAILURE"];

/** Which actions to draw. Never predicts the result - the backend decides.
 *
 *  `hasCheckpoint` and `hasRuns` come from the task detail, when the caller has
 *  it. A task adopted from a conversation has neither: "continue" resumes from a
 *  checkpoint it does not have, so it is offered a fresh run instead, and its
 *  settle process (which leaves no run behind) can be restarted from VERIFYING. */
export function actionsFor(
  task: Task,
  canApprove: boolean,
  known: { hasCheckpoint?: boolean; hasRuns?: boolean } = {},
): TaskAction[] {
  if (task.stop_requested) return [];
  const out: TaskAction[] = [];
  if (task.state === "READY") out.push("run");
  if (RESUMABLE.includes(task.state)) {
    out.push(known.hasCheckpoint === false && task.state !== "PAUSED" ? "run" : "continue");
  }
  if (SETTLEABLE.includes(task.state) || (task.state === "VERIFYING" && known.hasRuns === false)) {
    out.push("settle");
  }
  // REOPENED is its own door, not RESUMABLE: `reopen` deliberately stops there
  // (revoking what a task taught is separate from deciding it should run
  // again), so it needs its own action rather than reusing "continue".
  if (task.state === "REOPENED") out.push("requeue");
  if (task.state === "REVIEWING" && canApprove) out.push("approve");
  if (LIVE.includes(task.state)) out.push("pause", "cancel");
  else if (!["COMPLETED", "CANCELLED", "SUPERSEDED"].includes(task.state)) out.push("cancel");
  if (REOPENABLE.includes(task.state)) out.push("reopen");
  return out;
}

export const RISK_META: Record<RiskTier, { label: string; tone: Tone; hint: string }> = {
  LOW: { label: "Low risk", tone: "success", hint: "Verified, in-scope changes complete automatically" },
  MEDIUM: { label: "Medium risk", tone: "warn", hint: "Needs a human approval before merging" },
  HIGH: { label: "High risk", tone: "danger", hint: "Needs a human approval before merging" },
};

export const EVENT_LABEL: Record<string, string> = {
  RUN_STARTED: "Run started",
  PROMPT_SENT: "Prompt sent",
  FILE_READ: "Read file",
  FILE_EDITED: "Edited file",
  COMMAND_RUN: "Ran command",
  TEST_RUN: "Ran checks",
  DECISION: "Decision",
  SCOPE_DENIED: "Scope denied",
  BLOCKER: "Blocker",
  COMMIT: "Commit",
  TOKEN_USAGE: "Token usage",
  HEARTBEAT: "Heartbeat",
  BUDGET_WARNING: "Budget warning",
  BUDGET_EXCEEDED: "Budget exceeded",
  CHECKPOINT_WRITTEN: "Checkpoint saved",
  RUN_ENDED: "Run ended",
  RESULT: "Final answer recorded",
  TASK_PAUSED: "Paused",
  TASK_RESUMED: "Resumed",
};

export const EXIT_META: Record<string, { label: string; tone: Tone }> = {
  SUCCESS: { label: "Success", tone: "success" },
  QUOTA_LIMIT: { label: "Quota limit", tone: "warn" },
  AUTH_ERROR: { label: "Auth error", tone: "danger" },
  CRASH: { label: "Crashed", tone: "danger" },
  TIMEOUT: { label: "Timed out", tone: "warn" },
  CANCELLED: { label: "Cancelled", tone: "neutral" },
  PAUSED: { label: "Paused", tone: "neutral" },
  VERIFICATION_FAILURE: { label: "Checks failed", tone: "danger" },
};
