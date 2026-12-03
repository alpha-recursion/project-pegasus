/**
 * How a turn got to its answer: the model's reasoning, the tools it used and
 * what it said between them, as one timeline in the order it happened.
 *
 * One component for both the turn in flight and the stored one, fed by the same
 * `Step` list - built from socket events while streaming and from the stored
 * blocks afterwards - so the two cannot drift into describing the same turn
 * differently. Reasoning and tools used to be two separate panels, which lost
 * the one thing a person reading it wants: *why* the model opened that file.
 */

import { useState } from "react";
import type { ContentBlock } from "../api";
import { Icon } from "./Icon";

export type ToolState = "running" | "done" | "failed" | "denied" | "called";

export type Step =
  | { kind: "thinking"; text: string }
  /** Something the model said *between* tool calls - "Let me check the tests".
   *  Narration, not the answer, which is whatever text follows the last step. */
  | { kind: "text"; text: string }
  | {
      kind: "tool";
      id: string;
      tool: string;
      subject: string;
      state: ToolState;
      result?: string;
    };

/**
 * A readable verb for a tool call.
 *
 * The transcript should say "Reading src/auth.py", not "Read(file_path=...)".
 * Unknown tools fall back to their own name rather than to a guess - a runtime
 * can add a tool at any time, and inventing a friendly label for one we have
 * never seen would describe work that may not be what it did.
 */
const TOOL_VERBS: Record<string, string> = {
  Read: "Reading",
  read_file: "Reading",
  Write: "Writing",
  write_file: "Writing",
  Edit: "Editing",
  edit_file: "Editing",
  MultiEdit: "Editing",
  NotebookEdit: "Editing notebook",
  Bash: "Running",
  terminal: "Running",
  Glob: "Finding files",
  Grep: "Searching",
  search: "Searching",
  list_files: "Listing",
  git_status: "Checking git status",
  git_diff: "Reading changes",
  run_checks: "Running verification",
  WebSearch: "Searching the web",
  WebFetch: "Fetching",
  Task: "Delegating",
};

export function toolVerb(tool: string): string {
  return TOOL_VERBS[tool] ?? tool;
}

/** The same keys, in the same order, as the backend's `_subject`. */
function subjectOf(block: ContentBlock): string {
  const input = block.tool_input ?? {};
  for (const key of ["file_path", "notebook_path", "path", "command", "pattern", "query", "url"]) {
    const value = input[key];
    if (typeof value === "string" && value) {
      return value.length <= 120 ? value : `${value.slice(0, 117)}...`;
    }
  }
  return "";
}

/** A block that belongs in the timeline rather than in the answer. A thinking
 *  block with no text is a model that reasoned with its display omitted: there
 *  is nothing to show, and an empty "Thought" row would claim otherwise. */
function isProcess(block: ContentBlock): boolean {
  return (
    (block.kind === "THINKING" && !!block.text?.trim()) ||
    block.kind === "TOOL_USE" ||
    block.kind === "TOOL_RESULT"
  );
}

/**
 * Split a stored turn into how it got there and what it answered.
 *
 * The answer is everything after the last reasoning or tool block. Text
 * *before* that point was said on the way - narration - and belongs in the
 * timeline, in order, beside the call it introduced.
 */
export function splitTurn(blocks: ContentBlock[]): {
  steps: Step[];
  answer: ContentBlock[];
} {
  let last = -1;
  blocks.forEach((block, i) => {
    if (isProcess(block)) last = i;
  });
  const answer = blocks.slice(last + 1).filter((b) => b.kind !== "THINKING");

  const steps: Step[] = [];
  const tools = new Map<string, Extract<Step, { kind: "tool" }>>();
  for (const block of blocks.slice(0, last + 1)) {
    if (block.kind === "THINKING" && block.text?.trim()) {
      steps.push({ kind: "thinking", text: block.text });
    } else if (block.kind === "TEXT" && block.text?.trim()) {
      steps.push({ kind: "text", text: block.text });
    } else if (block.kind === "TOOL_USE") {
      // "called" until a result says otherwise. On the API path results arrive
      // in a separate row, and a tick for a call whose outcome this message does
      // not hold would be a claim nothing here supports.
      const step: Extract<Step, { kind: "tool" }> = {
        kind: "tool",
        id: block.tool_id ?? "",
        tool: block.tool_name ?? "tool",
        subject: subjectOf(block),
        state: "called",
      };
      tools.set(step.id, step);
      steps.push(step);
    } else if (block.kind === "TOOL_RESULT") {
      const step = tools.get(block.tool_id ?? "");
      if (step) {
        step.state = block.denied ? "denied" : block.is_error ? "failed" : "done";
        step.result = block.content ?? undefined;
      }
    }
  }
  return { steps, answer };
}

// ---- live assembly ---------------------------------------------------------
//
// Pure functions over the step list, so the socket handler stays a sequence of
// `setSteps(s => ...)` and the order of arrival is the order shown.

export function appendDelta(steps: Step[], kind: "thinking" | "text", text: string): Step[] {
  const last = steps[steps.length - 1];
  if (last && last.kind === kind) {
    return [...steps.slice(0, -1), { kind, text: last.text + text }];
  }
  return [...steps, { kind, text }];
}

export function startTool(steps: Step[], id: string, tool: string, subject: string): Step[] {
  return [...steps, { kind: "tool", id, tool, subject, state: "running" }];
}

export function finishTool(steps: Step[], id: string, state: ToolState): Step[] {
  return steps.map((step) => (step.kind === "tool" && step.id === id ? { ...step, state } : step));
}

/** Live counterpart of `splitTurn`: text after the last step is the answer
 *  being written, everything before it is the process. */
export function splitLive(steps: Step[]): { process: Step[]; answer: string } {
  let last = -1;
  steps.forEach((step, i) => {
    if (step.kind !== "text") last = i;
  });
  const answer = steps
    .slice(last + 1)
    .map((step) => (step.kind === "text" ? step.text : ""))
    .join("");
  return { process: steps.slice(0, last + 1), answer };
}

// ---- rendering -------------------------------------------------------------

function headline(steps: Step[], live: boolean, status: string): string {
  if (live) {
    const last = steps[steps.length - 1];
    if (last?.kind === "thinking") return "Thinking…";
    if (last?.kind === "tool" && last.state === "running") {
      return `${toolVerb(last.tool)}${last.subject ? ` ${last.subject}` : ""}…`;
    }
    return `${status || "Working"}…`;
  }
  return "Thought process";
}

function tally(steps: Step[]): string {
  const calls = steps.filter((s) => s.kind === "tool").length;
  const words = steps
    .filter((s) => s.kind === "thinking")
    .reduce((n, s) => n + (s.kind === "thinking" ? s.text.trim().split(/\s+/).length : 0), 0);
  return [
    words > 0 && `${words} word${words === 1 ? "" : "s"} of reasoning`,
    calls > 0 && `${calls} tool call${calls === 1 ? "" : "s"}`,
  ]
    .filter(Boolean)
    .join(" · ");
}

const MARK: Record<ToolState, "spinner" | "check" | "close" | "shield" | "circle"> = {
  running: "spinner",
  done: "check",
  failed: "close",
  denied: "shield",
  called: "circle",
};

export function ThoughtProcess({
  steps,
  live = false,
  status = "",
  summarized = false,
}: {
  steps: Step[];
  /** The turn is still running: open by default, headline follows the work. */
  live?: boolean;
  status?: string;
  /** The provider returns a summary of its reasoning, not the reasoning
   *  itself. Said in the panel, because presenting a summary as the model's
   *  own chain of thought would overstate what anybody is looking at. */
  summarized?: boolean;
}) {
  // A running turn is opened so it can be watched; a finished one is closed,
  // because the answer is what somebody came for and the process is context.
  const [open, setOpen] = useState(live);
  const hasThinking = steps.some((s) => s.kind === "thinking");
  const meta = live ? "" : tally(steps);

  return (
    <div className={`thought ${open ? "is-open" : ""} ${live ? "is-live" : ""}`}>
      <button
        type="button"
        className="thought-toggle"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        disabled={steps.length === 0}
      >
        <svg className="thought-icon" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          <path d="M8 1.75 9.4 6.6 13.75 8 9.4 9.4 8 13.75 6.6 9.4 2.25 8 6.6 6.6 8 1.75Z" />
        </svg>
        <span className="thought-label">{headline(steps, live, status)}</span>
        {meta && <span className="thought-meta">{meta}</span>}
        {steps.length > 0 && (
          <svg className="thought-caret" width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M4 6.5l4 4 4-4" />
          </svg>
        )}
      </button>

      {open && steps.length > 0 && (
        <div className="thought-body">
          <ol className="thought-steps">
            {steps.map((step, i) => (
              <StepRow key={i} step={step} />
            ))}
          </ol>
          {summarized && hasThinking && (
            <p className="thought-note">
              Reasoning shown is a summary provided by the model, not its full chain of thought.
            </p>
          )}
        </div>
      )}
    </div>
  );
}

function StepRow({ step }: { step: Step }) {
  const [expanded, setExpanded] = useState(false);

  if (step.kind === "thinking") {
    return (
      <li className="thought-step is-thinking">
        <p className="thought-thinking">{step.text}</p>
      </li>
    );
  }
  if (step.kind === "text") {
    return (
      <li className="thought-step is-text">
        <p className="thought-narration">{step.text}</p>
      </li>
    );
  }
  const verb = toolVerb(step.tool);
  return (
    <li className={`thought-step is-tool is-${step.state}`}>
      <button
        type="button"
        className="thought-tool"
        onClick={() => setExpanded((v) => !v)}
        disabled={!step.result}
        aria-expanded={step.result ? expanded : undefined}
        title={step.state === "denied" ? "Refused by this conversation's write scope" : undefined}
      >
        <span className="thought-tool-mark" aria-hidden="true">
          <Icon name={MARK[step.state]} size="xs" />
        </span>
        <span className="thought-tool-verb">{verb}</span>
        {step.subject && <span className="thought-tool-subject">{step.subject}</span>}
        {step.state === "denied" && <span className="thought-tool-flag">denied by scope</span>}
      </button>
      {expanded && step.result && <pre className="thought-tool-result">{step.result}</pre>}
    </li>
  );
}
