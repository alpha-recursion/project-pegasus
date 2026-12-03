/**
 * How each task state is presented, and which actions it affords.
 *
 * This is presentation policy, not lifecycle logic. The distinction matters and
 * is worth stating precisely, because the line is easy to cross:
 *
 *   - Deciding *which button to draw* is unavoidably the frontend's job. That is
 *     what lives here.
 *   - Deciding *what state follows an action* is the orchestrator's job. Nothing
 *     here does that. No function in this file returns a next state, and no
 *     caller may write one into local state.
 *
 * So the flow is always: render from the server's state -> the user acts -> post
 * the intent -> re-read -> render from the server's state again. If this file and
 * the backend's transition table ever disagree, the backend wins and the user
 * sees a refusal rather than a UI that quietly invented a transition.
 *
 * The other job this file does is translation. The backend keeps twenty-three
 * states because each one routes differently - collapsing them into "failed"
 * would throw away the product's main advantage. But an enum name is not an
 * explanation, so every state here carries a human label, a reason, and the
 * actions that actually resolve it. The raw name stays available for anyone who
 * wants it; it is just never the first thing read.
 */

import type { TaskState } from "./api";

/** Tone drives colour. Colour carries meaning here, so these are not decorative. */
export type StateTone =
  | "active"      // an agent holds it right now
  | "attention"   // nothing moves until a person acts
  | "paused"      // stopped on purpose, by this user
  | "resumable"   // stopped by circumstance, and the work survived
  | "waiting"     // held up by other work
  | "done"        // finished
  | "failed"      // settled badly
  | "idle";       // proposed, queued, or otherwise not yet real

export type ActionId =
  | "start"
  | "pause"
  | "resume"
  | "continue"
  | "cancel"
  | "approve"
  | "reopen"
  | "rework";

export interface ActionSpec {
  id: ActionId;
  label: string;
  /** Shown while the request is in flight and the server has not confirmed. */
  pendingLabel: string;
  tone: "primary" | "neutral" | "danger" | "positive";
  /** A short explanation rendered next to the control, where one earns its place. */
  hint?: string;
  /** Destructive or irreversible actions confirm first. */
  confirm?: { title: string; body: string; confirmLabel: string };
  /**
   * Set when the backend does not expose this action yet. The control still
   * renders, disabled, saying why - which is honest, and better than a button
   * that 404s or a capability the user cannot discover exists.
   *
   * Nothing carries this today: pause, cancel, resume and reopen are all live.
   * The field stays because the next action added will need it before its
   * endpoint exists, and because a disabled-with-a-reason control is the right
   * answer in that window. Contract: docs/API-CONTRACT-PAUSE-RESUME.md
   */
  pendingContract?: string;
}

export interface StatePresentation {
  tone: StateTone;
  /** What a person reads first. Never the enum name. */
  label: string;
  /** Why the task is here, in one line. */
  blurb: string;
  /** Ordered: the first is the primary action. */
  actions: ActionSpec[];
}

// ---------------------------------------------------------------------------
// Action definitions, written once and shared between states
// ---------------------------------------------------------------------------

const PAUSE: ActionSpec = {
  id: "pause",
  label: "Pause",
  pendingLabel: "Pausing…",
  tone: "neutral",
  hint: "Stops the agent and keeps everything it has done so far.",
};

const RESUME: ActionSpec = {
  id: "resume",
  label: "Resume",
  pendingLabel: "Resuming…",
  tone: "primary",
  hint: "Starts a new attempt from the saved checkpoint.",
};

const CONTINUE: ActionSpec = {
  id: "continue",
  label: "Continue",
  pendingLabel: "Starting…",
  tone: "primary",
  hint: "Starts a new attempt from the saved checkpoint.",
};

const CANCEL: ActionSpec = {
  id: "cancel",
  label: "Cancel",
  pendingLabel: "Cancelling…",
  tone: "danger",
  confirm: {
    title: "Cancel this task?",
    body:
      "The agent stops and the task is abandoned. Work already committed to the " +
      "task branch is kept - Git owns the code and nothing here deletes it - but " +
      "the task will not continue on its own. A cancelled task can be reopened.",
    confirmLabel: "Cancel the task",
  },
};

const START: ActionSpec = {
  id: "start",
  label: "Start",
  pendingLabel: "Starting…",
  tone: "primary",
};

const APPROVE: ActionSpec = {
  id: "approve",
  label: "Approve & ship",
  pendingLabel: "Merging…",
  tone: "positive",
  hint:
    "Merges into the integration branch and re-runs the checks there. This can " +
    "take minutes.",
};

const REOPEN: ActionSpec = {
  id: "reopen",
  label: "Reopen",
  pendingLabel: "Reopening…",
  tone: "neutral",
  hint: "Reopening revokes what this task taught the project memory.",
};

const REWORK: ActionSpec = {
  id: "rework",
  label: "Fix scope and re-run",
  pendingLabel: "Starting…",
  tone: "primary",
  hint:
    "This task wrote outside what it was given, so the decomposition is what " +
    "needs fixing - not the change.",
};

// ---------------------------------------------------------------------------
// The registry
// ---------------------------------------------------------------------------

const PRESENTATION: Record<TaskState, StatePresentation> = {
  // ---- in flight ---------------------------------------------------------
  ASSIGNED: {
    tone: "active",
    label: "Starting",
    blurb: "Preparing a workspace for the agent.",
    actions: [PAUSE, CANCEL],
  },
  RUNNING: {
    tone: "active",
    label: "Working",
    blurb: "An agent is editing files right now.",
    actions: [PAUSE, CANCEL],
  },
  VERIFYING: {
    tone: "active",
    label: "Checking the work",
    blurb: "Running the project's own checks against the captured baseline.",
    actions: [
      {
        ...PAUSE,
        hint:
          "A check that has already started runs to the end; the task pauses " +
          "after it finishes.",
      },
      CANCEL,
    ],
  },

  // ---- paused on purpose -------------------------------------------------
  PAUSED: {
    tone: "paused",
    label: "Paused by you",
    blurb: "Stopped on purpose. Everything done so far is saved.",
    actions: [RESUME, CANCEL],
  },

  // ---- needs a person ----------------------------------------------------
  REVIEWING: {
    tone: "attention",
    label: "Ready to ship",
    blurb: "The checks passed. This one needs your approval before it merges.",
    actions: [APPROVE, CANCEL],
  },
  NEEDS_HUMAN: {
    // Deliberately no Approve. NEEDS_HUMAN cannot reach COMPLETED in the
    // backend's transition table, and semantically it means the scope was wrong -
    // approving would merge work whose boundary was violated.
    tone: "attention",
    label: "Needs rework",
    blurb: "This task wrote outside its scope, so the plan needs fixing first.",
    actions: [REWORK, CANCEL],
  },
  AUTH_ERROR: {
    tone: "attention",
    label: "Can't sign in",
    blurb:
      "The agent could not authenticate. No other task on this provider will " +
      "run either.",
    actions: [{ ...CONTINUE, label: "Retry after fixing credentials" }, CANCEL],
  },

  // ---- stopped, and resumable -------------------------------------------
  CHECKPOINTED: {
    tone: "resumable",
    label: "Saved",
    blurb: "A checkpoint was taken. The work is not finished.",
    actions: [CONTINUE, CANCEL],
  },
  INTERRUPTED: {
    tone: "resumable",
    label: "Stopped unexpectedly",
    blurb: "The agent died partway through. The work is saved.",
    actions: [CONTINUE, CANCEL],
  },
  QUOTA_EXHAUSTED: {
    tone: "resumable",
    label: "Out of quota",
    blurb:
      "The provider hit its limit. The work is saved and another provider can " +
      "pick it up.",
    actions: [{ ...CONTINUE, label: "Continue on another agent" }, CANCEL],
  },
  BUDGET_EXCEEDED: {
    tone: "resumable",
    label: "Hit its budget",
    blurb: "It ran out of room, not out of road. The work is saved.",
    actions: [CONTINUE, CANCEL],
  },
  TEST_FAILURE: {
    tone: "resumable",
    label: "Tests broke",
    blurb: "Checks that passed before this task now fail.",
    actions: [{ ...CONTINUE, label: "Continue with the failures as context" }, CANCEL],
  },
  INTEGRATION_FAILURE: {
    tone: "resumable",
    label: "Doesn't merge cleanly",
    blurb:
      "Green on its own, red once merged with the other work. The merge was " +
      "rolled back and this branch is untouched.",
    actions: [{ ...CONTINUE, label: "Rebase and retry" }, CANCEL],
  },
  CONFLICT: {
    tone: "resumable",
    label: "Collides with other work",
    blurb: "Git could not produce a merged tree, or two tasks claim the same files.",
    actions: [CONTINUE, CANCEL],
  },

  // ---- waiting on other work --------------------------------------------
  BLOCKED: {
    tone: "waiting",
    label: "Waiting",
    blurb: "Held up by work that has not finished.",
    actions: [CANCEL],
  },

  // ---- settled -----------------------------------------------------------
  COMPLETED: {
    tone: "done",
    label: "Done",
    blurb:
      "Merged into the integration branch and re-verified there. Not yet on the " +
      "default branch.",
    actions: [REOPEN],
  },
  CANCELLED: {
    tone: "idle",
    label: "Cancelled",
    blurb: "Abandoned on purpose.",
    actions: [REOPEN],
  },
  FAILED: {
    tone: "failed",
    label: "Gave up",
    blurb: "The agent failed in a way nothing could classify further.",
    actions: [CONTINUE, REOPEN],
  },
  SUPERSEDED: {
    tone: "idle",
    label: "Replaced",
    blurb: "Another task took this work over.",
    actions: [],
  },

  // ---- not yet real ------------------------------------------------------
  DISCOVERED: {
    tone: "idle",
    label: "Proposed",
    blurb: "Suggested by planning. Nothing starts until it is promoted.",
    actions: [CANCEL],
  },
  PLANNED: {
    tone: "idle",
    label: "Planned",
    blurb: "Accepted, not yet queued.",
    actions: [CANCEL],
  },
  READY: {
    tone: "idle",
    label: "Queued",
    blurb: "Will start when an agent and a slot are free.",
    actions: [START, CANCEL],
  },
  REOPENED: {
    tone: "idle",
    label: "Reopened",
    blurb: "Previously settled, now being revisited.",
    actions: [START, CANCEL],
  },
};

/**
 * What each normalized exit class means, in a sentence a person can act on.
 *
 * Lives here rather than in one screen because two surfaces now read it - the
 * Execution panel and the task feed - and a run that "crashed" in one place and
 * "stopped unexpectedly" in the other is the same contradiction this file
 * exists to prevent. `ExitClass` is a closed set in `pegasus/enums.py`, so this
 * is exhaustive rather than a guess; an unrecognised value falls through to the
 * raw class instead of being described wrongly.
 */
export const EXIT_MEANING: Record<string, string> = {
  SUCCESS: "The agent finished its turn.",
  CRASH: "The agent stopped unexpectedly.",
  TIMEOUT: "The agent ran out of time.",
  QUOTA_LIMIT: "The account hit its usage limit.",
  AUTH_ERROR: "The agent could not sign in.",
  CANCELLED: "The run was cancelled.",
  PAUSED: "You paused this run.",
  BUDGET_EXCEEDED: "The run reached its token or cost budget.",
};

/** Falls back rather than throwing: an unknown state must still render. */
const UNKNOWN: StatePresentation = {
  tone: "idle",
  label: "Unknown state",
  blurb: "This dashboard does not recognise the state the server reported.",
  actions: [],
};

export function presentation(state: string): StatePresentation {
  return PRESENTATION[state as TaskState] ?? UNKNOWN;
}

export function stateLabel(state: string): string {
  return presentation(state).label;
}

export function stateTone(state: string): StateTone {
  return presentation(state).tone;
}

export function actionsFor(state: string): ActionSpec[] {
  return presentation(state).actions;
}

/** True where an agent currently holds the task, so Pause is meaningful. */
export function isActive(state: string): boolean {
  return presentation(state).tone === "active";
}

export function isPaused(state: string): boolean {
  return state === "PAUSED";
}

/**
 * Whether a checkpoint carries enough for a resume to continue rather than
 * restart. Read from backend data only - nothing is inferred about progress the
 * server did not report.
 */
export function checkpointHasProgress(
  checkpoint: { done: string[]; files_changed: string[] } | null | undefined,
): boolean {
  if (!checkpoint) return false;
  return checkpoint.done.length > 0 || checkpoint.files_changed.length > 0;
}

