import { useState, useMemo } from "react";
import type { DiffView, DiffFile } from "../api";
import { Icon } from "./Icon";

interface DiffViewerProps {
  diff: DiffView;
}

export function DiffViewer({ diff }: DiffViewerProps) {
  const [selectedFile, setSelectedFile] = useState<string | null>(
    diff.files.length > 0 ? diff.files[0].path : null
  );

  const activePath =
    selectedFile && diff.files.some((f) => f.path === selectedFile)
      ? selectedFile
      : diff.files[0]?.path ?? null;

  const file = useMemo(() => {
    return diff.files.find((f) => f.path === activePath) || null;
  }, [diff, activePath]);

  if (!diff.available) {
    return (
      <div className="diff-viewer empty">
        <p>{diff.reason}</p>
      </div>
    );
  }

  return (
    <div className="diff-viewer">
      <div className="diff-sidebar">
        <div className="diff-sidebar-head">
          <span>Files Changed</span>
          <span className="diff-stats">
            <span className="add">+{diff.insertions}</span>
            <span className="del">-{diff.deletions}</span>
          </span>
        </div>
        <ul className="diff-file-list">
          {diff.files.map((f) => (
            <li
              key={f.path}
              className={activePath === f.path ? "active" : ""}
              onClick={() => setSelectedFile(f.path)}
            >
              <span className="file-path">{f.path}</span>
              <span className="file-stats">
                {f.insertions > 0 && <span className="add">+{f.insertions}</span>}
                {f.deletions > 0 && <span className="del">-{f.deletions}</span>}
              </span>
            </li>
          ))}
        </ul>
      </div>
      <div className="diff-content">
        {file ? (
          <FileDiffRenderer file={file} />
        ) : (
          <div className="diff-empty">Select a file to view changes</div>
        )}
      </div>
    </div>
  );
}

function FileDiffRenderer({ file }: { file: DiffFile }) {
  // Parse unified diff
  const lines = file.change.split("\n");

  return (
    <div className="file-diff">
      <div className="file-diff-head">
        <span className="file-path">{file.path}</span>
        {!file.in_scope && (
          <span className="out-of-scope-warning">
            <Icon name="alert-triangle" size="sm" /> Modified outside of allowed scope
          </span>
        )}
      </div>
      <pre className="file-diff-body">
        {lines.map((line, idx) => {
          let kind = "context";
          if (line.startsWith("+")) kind = "add";
          else if (line.startsWith("-")) kind = "del";
          else if (line.startsWith("@@")) kind = "hunk";

          return (
            <div key={idx} className={`diff-line ${kind}`}>
              <span className="diff-line-content">{line}</span>
            </div>
          );
        })}
      </pre>
    </div>
  );
}
