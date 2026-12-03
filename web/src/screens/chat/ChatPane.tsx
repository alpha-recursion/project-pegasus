/*
 * The chat's right-hand pane (docs/PLAN-CHAT-FIRST.md §6): one pane open at a
 * time, toggled from the chat header. Both panes only read.
 *
 *  - Changes: the working tree against HEAD, one file at a time. "Revert file"
 *    is deliberately absent - it writes the person's tree and needs its own
 *    decision first.
 *  - Files: a path search over the repository's file list and a read-only
 *    viewer. The backend opens only what that list shows (pegasus/files.py).
 *  - Terminal and Preview (phase 6): see ToolPanes.tsx.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { AppWindow, ArrowLeft, FileCode2, FileDiff, FileMinus2, FilePlus2, FolderTree, ListChecks, RefreshCw, Search, SquareTerminal, X } from "lucide-react";
import { PreviewPane, TerminalPane } from "./ToolPanes";
import { api } from "../../api/client";
import { useResource } from "../../api/resource";
import type { DiffFile } from "../../api/types";
import { Button, IconButton } from "../../components/ui/Button";
import { Chip, RiskBadge } from "../../components/ui/Badge";
import { CodeBlock } from "../../components/ui/CodeBlock";
import { DiffPatch, parseUnified } from "../../components/ui/DiffView";
import { EmptyState, ErrorState, Spinner } from "../../components/ui/Feedback";
import { OpenInMenu } from "../../components/domain/OpenIn";
import { useShowOrchestration } from "../../shell/layout";

export type PaneKind = "diff" | "files" | "terminal" | "preview";

const PANE_LABEL: Record<PaneKind, string> = { diff: "Changes", files: "Files", terminal: "Terminal", preview: "Preview" };

export const diffKey = (project: string, threadRef: string) => `p:${project}:thread-diff:${threadRef}`;
export const filesKey = (project: string) => `p:${project}:files`;

export function ChatPane({
  project,
  threadRef,
  pane,
  onPane,
  onClose,
  diffPath,
  onDiffPath,
  filePath,
  onFilePath,
  onTurnIntoTask,
}: {
  project: string;
  threadRef: string;
  pane: PaneKind;
  onPane: (p: PaneKind) => void;
  onClose: () => void;
  diffPath: string | null;
  onDiffPath: (p: string | null) => void;
  filePath: string | null;
  onFilePath: (p: string | null) => void;
  onTurnIntoTask: () => void;
}) {
  return (
    <aside className={`chat-pane chat-pane-${pane}`} aria-label={PANE_LABEL[pane]}>
      <div className="chat-pane-head">
        <div className="chat-pane-tabs" role="tablist" aria-label="Pane">
          <button type="button" role="tab" aria-selected={pane === "diff"} className="chat-pane-tab" onClick={() => onPane("diff")}>
            <FileDiff size={14} aria-hidden /> Changes
          </button>
          <button type="button" role="tab" aria-selected={pane === "files"} className="chat-pane-tab" onClick={() => onPane("files")}>
            <FolderTree size={14} aria-hidden /> Files
          </button>
          <button type="button" role="tab" aria-selected={pane === "terminal"} className="chat-pane-tab" onClick={() => onPane("terminal")}>
            <SquareTerminal size={14} aria-hidden /> Terminal
          </button>
          <button type="button" role="tab" aria-selected={pane === "preview"} className="chat-pane-tab" onClick={() => onPane("preview")}>
            <AppWindow size={14} aria-hidden /> Preview
          </button>
        </div>
        <span className="spacer" />
        <IconButton icon={X} label="Close pane" size="sm" onClick={onClose} />
      </div>
      {pane === "diff" ? (
        <DiffPane
          project={project}
          threadRef={threadRef}
          selected={diffPath}
          onSelect={onDiffPath}
          onOpenFile={(p) => {
            onFilePath(p);
            onPane("files");
          }}
          onTurnIntoTask={onTurnIntoTask}
        />
      ) : pane === "files" ? (
        <FilesPane project={project} selected={filePath} onSelect={onFilePath} />
      ) : pane === "terminal" ? (
        <TerminalPane project={project} />
      ) : (
        <PreviewPane project={project} />
      )}
    </aside>
  );
}

const CHANGE_ICON: Record<string, typeof FileCode2> = { A: FilePlus2, D: FileMinus2 };
const CHANGE_WORD: Record<string, string> = { A: "added", D: "deleted", R: "renamed", M: "modified" };

function DiffPane({
  project,
  threadRef,
  selected,
  onSelect,
  onOpenFile,
  onTurnIntoTask,
}: {
  project: string;
  threadRef: string;
  selected: string | null;
  onSelect: (p: string | null) => void;
  onOpenFile: (p: string) => void;
  onTurnIntoTask: () => void;
}) {
  const diff = useResource(diffKey(project, threadRef), () => api.threadDiff(project, threadRef), { staleMs: 0 });
  const orchestration = useShowOrchestration();
  const patches = useMemo(() => new Map(parseUnified(diff.data?.text || "").map((p) => [p.path, p])), [diff.data?.text]);
  const files = diff.data?.available ? diff.data.files : [];
  // A file that is no longer changed (committed, reverted by hand) falls back to the first one.
  const current: DiffFile | undefined = files.find((f) => f.path === selected) ?? files[0];
  const patch = current ? patches.get(current.path) : undefined;
  const risk = diff.data?.available ? diff.data.risk : undefined;

  if (diff.error && !diff.data) return <div className="chat-pane-body"><ErrorState error={diff.error} onRetry={diff.reload} compact /></div>;
  if (!diff.data) {
    return (
      <div className="chat-pane-body chat-pane-center">
        <Spinner /> Reading the working tree…
      </div>
    );
  }
  return (
    <>
      <div className="chat-pane-sub">
        <span className="muted">
          {files.length ? (
            <>
              {files.length === 1 ? "1 file" : `${files.length} files`} changed{" "}
              <span className="diff-stat tabular">
                <span className="diff-plus">+{diff.data.insertions}</span>
                <span className="diff-minus">−{diff.data.deletions}</span>
              </span>
            </>
          ) : (
            "Working tree vs HEAD"
          )}
        </span>
        <span className="spacer" />
        {orchestration && (
          <Button size="sm" icon={ListChecks} disabled={!files.length} onClick={onTurnIntoTask}>
            Turn into task…
          </Button>
        )}
        <IconButton icon={RefreshCw} label="Re-read the working tree" size="sm" onClick={diff.reload} />
      </div>
      {!files.length ? (
        <div className="chat-pane-body">
          <EmptyState icon={FileDiff} title={diff.data.available ? "No uncommitted changes" : "No diff available"} compact>
            {diff.data.reason ?? "The working tree matches HEAD. Changes made in this chat, or by you, appear here."}
          </EmptyState>
        </div>
      ) : (
        <>
          <ul className="pane-filelist" aria-label="Changed files">
            {files.map((f) => {
              const Icon = CHANGE_ICON[f.change] ?? FileCode2;
              const on = f.path === current?.path;
              return (
                <li key={f.path}>
                  <button type="button" className="pane-file" aria-current={on || undefined} onClick={() => onSelect(f.path)} title={`${f.path} (${f.untracked ? "untracked" : CHANGE_WORD[f.change] ?? f.change})`}>
                    <Icon size={14} strokeWidth={1.6} aria-hidden className="faint" />
                    <span className="pane-file-name truncate">
                      <span className="pane-file-base">{f.path.split("/").pop()}</span>
                      <span className="pane-file-dir faint">{f.path.includes("/") ? f.path.slice(0, f.path.lastIndexOf("/")) : ""}</span>
                    </span>
                    <span className="diff-stat tabular">
                      <span className="diff-plus">+{f.insertions}</span>
                      <span className="diff-minus">−{f.deletions}</span>
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
          {current && (
            <div className="chat-pane-body pane-diff">
              <div className="pane-diff-head">
                <span className="mono truncate" title={current.path}>{current.path}</span>
                {current.untracked && <Chip tone="info">untracked</Chip>}
                <span className="spacer" />
                {current.change !== "D" && (
                  <>
                    <Button size="sm" variant="ghost" icon={FolderTree} onClick={() => onOpenFile(current.path)}>
                      View file
                    </Button>
                    <OpenInMenu target={{ project, path: current.path }} label={`Open ${current.path} in…`} />
                  </>
                )}
              </div>
              {patch && patch.lines.length ? (
                <DiffPatch patch={patch} />
              ) : (
                <div className="diff-empty">{current.untracked ? "A new untracked file: its contents are not part of the diff. Use View file to read it." : "No textual changes to show."}</div>
              )}
            </div>
          )}
          {orchestration && risk && (
            <div className="row-wrap diff-risk pane-risk" aria-label="Risk if these changes became a task">
              <RiskBadge risk={risk.tier} />
              <span className="muted">{risk.reasons.length ? risk.reasons.slice(0, 2).join("; ") : "Nothing here routes a task to a human by itself."}</span>
            </div>
          )}
        </>
      )}
    </>
  );
}

/** Rank a path for a query: a contiguous match in the file name beats one in the folder, which beats a scattered one. */
export function rankPath(path: string, q: string): number {
  if (!q) return 1;
  const p = path.toLowerCase();
  const query = q.toLowerCase().replace(/\\/g, "/");
  const base = p.slice(p.lastIndexOf("/") + 1);
  if (base === query) return 1000;
  if (base.startsWith(query)) return 800 - base.length;
  if (base.includes(query)) return 600 - base.length;
  if (p.includes(query)) return 400 - p.length / 10;
  // Every character in order (fuzzy), e.g. "chsc" -> ChatScreen.
  let i = 0;
  for (const ch of p) if (ch === query[i]) i++;
  return i === query.length ? 100 - p.length / 10 : -1;
}

const MAX_RESULTS = 200;

const LANG: Record<string, string> = {
  ts: "typescript", tsx: "tsx", js: "javascript", jsx: "jsx", mjs: "javascript", py: "python", json: "json",
  css: "css", html: "html", md: "markdown", sql: "sql", sh: "bash", yml: "yaml", yaml: "yaml", toml: "toml", rs: "rust", go: "go",
};

function FilesPane({ project, selected, onSelect }: { project: string; selected: string | null; onSelect: (p: string | null) => void }) {
  const listing = useResource(filesKey(project), () => api.files(project), { staleMs: 15000 });
  const [q, setQ] = useState("");
  const input = useRef<HTMLInputElement>(null);
  const untracked = useMemo(() => new Set(listing.data?.untracked ?? []), [listing.data]);
  const results = useMemo(() => {
    const paths = listing.data?.paths ?? [];
    const query = q.trim();
    if (!query) return paths.slice(0, MAX_RESULTS);
    return paths
      .map((p) => [p, rankPath(p, query)] as const)
      .filter(([, r]) => r >= 0)
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .slice(0, MAX_RESULTS)
      .map(([p]) => p);
  }, [listing.data, q]);

  useEffect(() => {
    if (!selected) input.current?.focus();
  }, [selected]);

  if (selected) return <FileViewer project={project} path={selected} onBack={() => onSelect(null)} />;

  return (
    <>
      <div className="chat-pane-sub">
        <label className="pane-search">
          <Search size={14} aria-hidden className="faint" />
          <input
            ref={input}
            type="search"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Search files by path"
            aria-label="Search files by path"
            onKeyDown={(e) => {
              if (e.key === "Enter" && results[0]) onSelect(results[0]);
            }}
          />
        </label>
        <IconButton icon={RefreshCw} label="Re-read the file list" size="sm" onClick={listing.reload} />
      </div>
      <div className="chat-pane-body">
        {listing.error && !listing.data ? (
          <ErrorState error={listing.error} onRetry={listing.reload} compact />
        ) : !listing.data ? (
          <div className="chat-pane-center">
            <Spinner /> Listing files…
          </div>
        ) : listing.data.error ? (
          <EmptyState icon={FolderTree} title="Can't list this project's files" compact>
            {listing.data.error}
          </EmptyState>
        ) : !results.length ? (
          <EmptyState icon={Search} title={q ? "No file matches" : "No files"} compact>
            {q ? "Only files git tracks, or new files it does not ignore, are listed." : "This repository has no files yet."}
          </EmptyState>
        ) : (
          <>
            <ul className="pane-filelist pane-filelist-full" aria-label="Files">
              {results.map((p) => (
                <li key={p}>
                  <button type="button" className="pane-file" onClick={() => onSelect(p)} title={p}>
                    <FileCode2 size={14} strokeWidth={1.6} aria-hidden className="faint" />
                    <span className="pane-file-name truncate">
                      <span className="pane-file-base">{p.split("/").pop()}</span>
                      <span className="pane-file-dir faint">{p.includes("/") ? p.slice(0, p.lastIndexOf("/")) : ""}</span>
                    </span>
                    {untracked.has(p) && <Chip tone="info">new</Chip>}
                  </button>
                </li>
              ))}
            </ul>
            {(results.length === MAX_RESULTS || listing.data.truncated) && (
              <p className="faint pane-note">Showing the first {results.length} matches{listing.data.truncated ? " of a very large repository" : ""}. Type more of the path to narrow it.</p>
            )}
          </>
        )}
      </div>
    </>
  );
}

function FileViewer({ project, path, onBack }: { project: string; path: string; onBack: () => void }) {
  const file = useResource(`p:${project}:file:${path}`, () => api.file(project, path), { staleMs: 0 });
  const ext = path.slice(path.lastIndexOf(".") + 1).toLowerCase();
  return (
    <>
      <div className="chat-pane-sub">
        <IconButton icon={ArrowLeft} label="Back to the file list" size="sm" onClick={onBack} />
        <span className="mono truncate pane-viewer-path" title={path}>{path}</span>
        <span className="spacer" />
        <span className="faint pane-readonly">Read-only</span>
        <IconButton icon={RefreshCw} label="Re-read this file" size="sm" onClick={file.reload} />
        {file.data?.exists && <OpenInMenu target={{ project, path }} label={`Open ${path} in…`} />}
      </div>
      <div className="chat-pane-body pane-viewer">
        {file.error && !file.data ? (
          <ErrorState error={file.error} onRetry={file.reload} compact />
        ) : !file.data ? (
          <div className="chat-pane-center">
            <Spinner /> Reading…
          </div>
        ) : !file.data.exists ? (
          <EmptyState icon={FileMinus2} title="Not on disk" compact>
            Git tracks this file, but it has been deleted from the working tree.
          </EmptyState>
        ) : file.data.binary ? (
          <EmptyState icon={FileCode2} title="Binary file" compact>
            This file is not text, so it isn't shown here. Use "Open in…" to view it.
          </EmptyState>
        ) : (
          <>
            {file.data.truncated && (
              <p className="pane-note muted">Only the first 512 KB of this file is shown; the rest is not.</p>
            )}
            <CodeBlock code={file.data.text ?? ""} language={LANG[ext]} lineNumbers compact />
          </>
        )}
      </div>
    </>
  );
}
