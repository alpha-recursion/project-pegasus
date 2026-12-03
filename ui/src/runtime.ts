/**
 * What the agent is doing, as one value.
 *
 * The panel had two modes - executing and review - driven by a single `busy`
 * flag, so five of the six situations a person actually wants described looked
 * identical: a turn that failed, a turn somebody paused, a turn blocked on a
 * write grant and a turn that finished all rendered the same empty panel, and
 * the panel simply vanished between turns.
 *
 * Every state here is derived from something already recorded - the socket's
 * events for the turn in flight, the stored transcript for everything else. No
 * state is inferred from the absence of another.
 */

import type { ChatMessage, LiveActivity } from "./api";

export type RuntimeState =
  /** Nothing has run in this conversation yet. The panel is not drawn. */
  | "idle"
  /** A turn is streaming right now. */
  | "running"
  /** A person stopped a turn and kept what it had produced. */
  | "paused"
  /** The last turn asked for something outside this conversation's write
   *  scope. Nothing is wrong; it needs a grant before it can continue. */
  | "waiting"
  /** The last turn ended on an error. */
  | "failed"
  /** The last turn finished normally. */
  | "completed";

/** A path the last turn was refused, and the tool that asked for it. */
export interface Denial {
  tool: string;
  detail: string;
}

export interface RuntimeSnapshot {
  state: RuntimeState;
  /** Everything refused in the most recent turn. Empty unless `waiting`. */
  denials: Denial[];
}

/**
 * Read the state off what is already known.
 *
 * Order matters and is not arbitrary: a turn in flight outranks anything the
 * last one ended as, a deliberate stop outranks a failure (the person chose
 * it), and a failure outranks a denial because a turn that died has a bigger
 * problem than a path it could not write.
 */
export function runtimeSnapshot(input: {
  busy: boolean;
  wasPaused: boolean;
  failed: boolean;
  messages: ChatMessage[] | undefined;
  liveActivity: LiveActivity[];
}): RuntimeSnapshot {
  const denials = lastTurnDenials(input.messages);

  if (input.busy) return { state: "running", denials };
  if (input.wasPaused) return { state: "paused", denials };
  if (input.failed) return { state: "failed", denials };
  if (denials.length > 0) return { state: "waiting", denials };
  if ((input.messages?.length ?? 0) > 0) return { state: "completed", denials };
  return { state: "idle", denials: [] };
}

/**
 * Refusals in the most recent exchange, not in the whole conversation.
 *
 * A denial from twenty turns ago is history; one from the turn that just ran is
 * the reason nothing happened. The scan walks back to the last user message and
 * stops, which is where "this turn" begins.
 */
function lastTurnDenials(messages: ChatMessage[] | undefined): Denial[] {
  if (!messages || messages.length === 0) return [];

  let start = 0;
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === "USER" && !hasToolResult(messages[i])) {
      start = i;
      break;
    }
  }

  const out: Denial[] = [];
  for (const message of messages.slice(start)) {
    for (const block of message.content) {
      if (block.kind === "TOOL_RESULT" && block.denied) {
        out.push({
          tool: block.tool_name ?? "a tool",
          detail: (block.content ?? "").split("\n")[0] || "Denied.",
        });
      }
    }
  }
  return out;
}

/** Tool results are stored on a USER row, so "the person spoke" needs more
 *  than the role to identify it. */
function hasToolResult(message: ChatMessage): boolean {
  return message.content.some((block) => block.kind === "TOOL_RESULT");
}
