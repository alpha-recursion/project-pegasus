/*
 * One-line summaries of tool calls, and which files a turn changed.
 *
 * Display only: the transcript reads these to say "Edited src/app.ts +12 −3".
 * Nothing is decided from them. The line counts come from what the model *sent*
 * (old/new text), not from git, so they describe the edit as asked; the Diff
 * pane is where the tree's actual state is shown. Claude Code, agy and the
 * gateway name their tools and keys differently, hence the lists below.
 */
import type { ContentBlock, Message } from "../../api/types";

export type ToolVerb = "read" | "edit" | "write" | "run" | "search" | "fetch" | "other";

const PATH_KEYS = ["file_path", "notebook_path", "path", "TargetFile", "AbsolutePath"];

const VERB_RULES: [RegExp, ToolVerb][] = [
  [/^(write|write_file|write_to_file|create_file)$/i, "write"],
  [/(edit|replace|notebookedit|str_replace)/i, "edit"],
  [/^(read|read_file|view|view_file|cat|notebookread)$/i, "read"],
  [/(bash|terminal|shell|command|run_command)/i, "run"],
  [/(grep|glob|find|search|list_files|list_dir|^ls$)/i, "search"],
  [/(web|fetch|url|browser)/i, "fetch"],
];

export function toolVerb(name: string | null | undefined): ToolVerb {
  for (const [re, verb] of VERB_RULES) if (name && re.test(name)) return verb;
  return "other";
}

function str(v: unknown): string {
  return typeof v === "string" ? v : "";
}

/** Lines in a string, counting a final line without a newline. */
function lines(s: string): number {
  if (!s) return 0;
  const n = s.split("\n").length;
  return s.endsWith("\n") ? n - 1 : n;
}

export function toolPath(input: Record<string, unknown> | null | undefined): string {
  for (const k of PATH_KEYS) {
    const v = str(input?.[k]);
    if (v) return v;
  }
  return "";
}

/** Lines added and removed, as the model asked for them. Null when the input does not say. */
export function editStats(name: string | null | undefined, input: Record<string, unknown> | null | undefined): { add: number; del: number } | null {
  const verb = toolVerb(name);
  if (!input || (verb !== "edit" && verb !== "write")) return null;
  let add = 0;
  let del = 0;
  let seen = false;
  const pair = (oldText: unknown, newText: unknown) => {
    if (typeof oldText !== "string" && typeof newText !== "string") return;
    seen = true;
    add += lines(str(newText));
    del += lines(str(oldText));
  };
  pair(input.old_string, input.new_string);
  pair(input.TargetContent, input.ReplacementContent);
  for (const listKey of ["edits", "ReplacementChunks"]) {
    const list = input[listKey];
    if (Array.isArray(list)) {
      for (const e of list) {
        if (e && typeof e === "object") {
          const r = e as Record<string, unknown>;
          pair(r.old_string ?? r.TargetContent, r.new_string ?? r.ReplacementContent);
        }
      }
    }
  }
  for (const k of ["content", "CodeContent", "file_text", "new_source"]) {
    if (typeof input[k] === "string") {
      seen = true;
      add += lines(str(input[k]));
    }
  }
  return seen ? { add, del } : null;
}

const VERB_LABEL: Record<ToolVerb, string> = {
  read: "Read",
  edit: "Edited",
  write: "Wrote",
  run: "Ran",
  search: "Searched",
  fetch: "Fetched",
  other: "",
};

/** "Edited", "Ran", or the tool's own name when it is not one we recognise. */
export function toolLabel(name: string | null | undefined): string {
  return VERB_LABEL[toolVerb(name)] || name || "Tool";
}

/** A path as the person would say it: relative to the project when it is inside it. */
export function relativePath(path: string, root: string | undefined): string {
  if (!path) return path;
  const norm = path.replace(/\\/g, "/");
  if (!root) return norm;
  const base = root.replace(/\\/g, "/").replace(/\/+$/, "");
  // Windows paths compare case-insensitively; a POSIX root never matches a different case anyway.
  if (norm.toLowerCase().startsWith(base.toLowerCase() + "/")) return norm.slice(base.length + 1);
  return norm;
}

/** True when a path, as given, points inside the project (relative, or under its root). */
export function insideProject(path: string, root: string | undefined): boolean {
  if (!path) return false;
  const norm = path.replace(/\\/g, "/");
  const absolute = norm.startsWith("/") || /^[a-zA-Z]:\//.test(norm);
  if (!absolute) return !norm.startsWith("../");
  return !!root && relativePath(norm, root) !== norm;
}

export interface FileChange {
  path: string;
  add: number;
  del: number;
}

/** Files a set of tool calls changed, merged by path, in first-touched order. Refused calls are left out. */
export function changedFiles(blocks: ContentBlock[], results: Map<string, ContentBlock>, root: string | undefined): FileChange[] {
  const out = new Map<string, FileChange>();
  for (const b of blocks) {
    if (b.kind !== "TOOL_USE") continue;
    const verb = toolVerb(b.tool_name);
    if (verb !== "edit" && verb !== "write") continue;
    const r = b.tool_id ? results.get(b.tool_id) : undefined;
    if (r && (r.denied || r.is_error)) continue;
    const raw = toolPath(b.tool_input as Record<string, unknown> | null);
    if (!raw) continue;
    const path = relativePath(raw, root);
    const s = editStats(b.tool_name, b.tool_input as Record<string, unknown> | null) ?? { add: 0, del: 0 };
    const cur = out.get(path) ?? { path, add: 0, del: 0 };
    cur.add += s.add;
    cur.del += s.del;
    out.set(path, cur);
  }
  return [...out.values()];
}

/**
 * Group a transcript into turns: each real user message and the assistant
 * messages that answered it. Returns, for the last assistant message of each
 * turn, the files that turn changed - which is where the footer is drawn.
 */
export function turnFooters(messages: Message[], results: Map<string, ContentBlock>, root: string | undefined): Map<number, FileChange[]> {
  const footers = new Map<number, FileChange[]>();
  let blocks: ContentBlock[] = [];
  let lastAssistant: number | null = null;
  const flush = () => {
    if (lastAssistant !== null) {
      const files = changedFiles(blocks, results, root);
      if (files.length) footers.set(lastAssistant, files);
    }
    blocks = [];
    lastAssistant = null;
  };
  for (const m of messages) {
    if (m.role === "USER") {
      const onlyResults = m.content.length > 0 && m.content.every((b) => b.kind === "TOOL_RESULT");
      if (!onlyResults) flush();
      continue;
    }
    if (m.role === "ASSISTANT") {
      blocks.push(...m.content);
      lastAssistant = m.id;
    }
  }
  flush();
  return footers;
}
