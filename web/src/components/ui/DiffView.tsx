import { useMemo, useState, type ReactNode } from "react";
import { ChevronDown, ChevronRight, FileCode2, FilePlus2, FileMinus2, FileDiff, ShieldAlert } from "lucide-react";
import type { DiffFile, DiffView as DiffData } from "../../api/types";
import { Chip } from "./Badge";
import { EmptyState } from "./Feedback";

interface Line {
  kind: "add" | "del" | "ctx" | "hunk" | "meta";
  text: string;
  oldNo?: number;
  newNo?: number;
}

interface FilePatch {
  path: string;
  lines: Line[];
}

/** Split a unified diff into per-file line lists with line numbers. */
export function parseUnified(text: string): FilePatch[] {
  const files: FilePatch[] = [];
  let cur: FilePatch | null = null;
  let oldNo = 0;
  let newNo = 0;
  // Lines still owed by the current hunk, from its `@@ -a,b +c,d @@` header.
  // Only those lines belong to it: text after a hunk's last line (the backend's
  // untracked-files note, say) used to be drawn as part of the last file, and a
  // removed line that itself starts with "--- " used to be read as a header.
  let oldLeft = 0;
  let newLeft = 0;
  for (const raw of text.split("\n")) {
    if (oldLeft > 0 || newLeft > 0) {
      if (raw.startsWith("+")) {
        cur!.lines.push({ kind: "add", text: raw.slice(1), newNo: newNo++ });
        newLeft--;
      } else if (raw.startsWith("-")) {
        cur!.lines.push({ kind: "del", text: raw.slice(1), oldNo: oldNo++ });
        oldLeft--;
      } else if (raw.startsWith("\\")) {
        cur!.lines.push({ kind: "meta", text: raw });
      } else {
        // " text", or an empty line where a tool stripped a blank context line's space.
        cur!.lines.push({ kind: "ctx", text: raw.slice(1), oldNo: oldNo++, newNo: newNo++ });
        oldLeft--;
        newLeft--;
      }
      continue;
    }
    if (raw.startsWith("\\")) {
      // "\ No newline at end of file" follows a hunk's last line.
      if (cur) cur.lines.push({ kind: "meta", text: raw });
      continue;
    }
    if (raw.startsWith("diff --git")) {
      const m = raw.match(/ b\/(.+)$/);
      cur = { path: m ? m[1] : raw, lines: [] };
      files.push(cur);
      continue;
    }
    if (!cur) {
      cur = { path: "", lines: [] };
      files.push(cur);
    }
    if (raw.startsWith("@@")) {
      const m = raw.match(/@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))?/);
      if (m) {
        oldNo = Number(m[1]);
        oldLeft = m[2] === undefined ? 1 : Number(m[2]);
        newNo = Number(m[3]);
        newLeft = m[4] === undefined ? 1 : Number(m[4]);
      }
      cur.lines.push({ kind: "hunk", text: raw });
    } else if (raw.startsWith("Binary")) {
      cur.lines.push({ kind: "meta", text: raw });
    }
    // Anything else between hunks is a header (index, ---, +++, mode, rename) or
    // not part of the patch at all, and is not drawn.
  }
  return files.filter((f) => f.path || f.lines.length);
}

const CHANGE_ICON: Record<string, typeof FileCode2> = { A: FilePlus2, D: FileMinus2 };

function FileHeader({ file, open, onToggle }: { file: DiffFile | { path: string }; open: boolean; onToggle: () => void }) {
  const meta = "change" in file ? (file as DiffFile) : null;
  const Icon = meta ? CHANGE_ICON[meta.change] ?? FileCode2 : FileCode2;
  return (
    <button type="button" className="diff-file-head" onClick={onToggle} aria-expanded={open}>
      {open ? <ChevronDown size={15} aria-hidden /> : <ChevronRight size={15} aria-hidden />}
      <Icon size={15} strokeWidth={1.6} aria-hidden className="faint" />
      <span className="mono truncate diff-file-path">{file.path}</span>
      {meta?.untracked && <Chip tone="info">untracked</Chip>}
      {meta?.in_scope === false && (
        <Chip tone="danger" icon={ShieldAlert}>
          out of scope
        </Chip>
      )}
      <span className="spacer" />
      {meta && (
        <span className="diff-stat tabular">
          <span className="diff-plus">+{meta.insertions}</span>
          <span className="diff-minus">−{meta.deletions}</span>
        </span>
      )}
    </button>
  );
}

export function DiffPatch({ patch }: { patch: FilePatch }) {
  return (
    <div className="diff-body" role="table" aria-label={`Diff of ${patch.path}`}>
      {patch.lines.map((l, i) =>
        l.kind === "hunk" ? (
          <div key={i} className="diff-line diff-hunk">
            <span className="diff-ln" />
            <span className="diff-ln" />
            <span className="diff-text">{l.text}</span>
          </div>
        ) : (
          <div key={i} className={`diff-line diff-${l.kind}`}>
            <span className="diff-ln">{l.oldNo ?? ""}</span>
            <span className="diff-ln">{l.newNo ?? ""}</span>
            <span className="diff-sign" aria-hidden>
              {l.kind === "add" ? "+" : l.kind === "del" ? "−" : " "}
            </span>
            <span className="diff-text">{l.text || " "}</span>
          </div>
        ),
      )}
    </div>
  );
}

/** A whole diff: summary, then one collapsible block per file. */
export function DiffView({
  diff,
  emptyTitle = "No changes",
  fileAction,
}: {
  diff: DiffData;
  emptyTitle?: string;
  /** Extra controls beside a file's header (the header itself is a button, so they cannot go inside it). */
  fileAction?: (file: DiffFile) => ReactNode;
}) {
  const patches = useMemo(() => parseUnified(diff.text || ""), [diff.text]);
  const [closed, setClosed] = useState<Record<string, boolean>>({});
  if (!diff.available) {
    return (
      <EmptyState icon={FileDiff} title="No diff available" compact>
        {diff.reason ?? "There is nothing to compare yet."}
      </EmptyState>
    );
  }
  if (!diff.files.length) {
    return (
      <EmptyState icon={FileDiff} title={emptyTitle} compact>
        {diff.reason ?? "The working tree matches the base."}
      </EmptyState>
    );
  }
  const byPath = new Map(patches.map((p) => [p.path, p]));
  return (
    <div className="diff">
      {diff.files.map((f) => {
        const patch = byPath.get(f.path);
        const open = !closed[f.path];
        return (
          <div className="diff-file" key={f.path}>
            {fileAction ? (
              <div className="diff-file-head-row">
                <FileHeader file={f} open={open} onToggle={() => setClosed((c) => ({ ...c, [f.path]: open }))} />
                <span className="diff-file-actions">{fileAction(f)}</span>
              </div>
            ) : (
              <FileHeader file={f} open={open} onToggle={() => setClosed((c) => ({ ...c, [f.path]: open }))} />
            )}
            {open &&
              (patch && patch.lines.length ? (
                <DiffPatch patch={patch} />
              ) : (
                <div className="diff-empty">{f.untracked ? "New untracked file; contents are not part of the diff." : "No textual changes to show."}</div>
              ))}
          </div>
        );
      })}
    </div>
  );
}
