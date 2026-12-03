import { useState, type CSSProperties } from "react";
import type { ThreadContextRow } from "../api";
import { Icon } from "./Icon";

interface TreeNode {
  name: string;
  kind: "DIRECTORY" | "FILE" | "DOCUMENT";
  path: string;
  children: Map<string, TreeNode>;
}

export function ContextGraph({ context, onDetach }: { context: ThreadContextRow[], onDetach: (path: string) => void }) {
  // Build the tree
  const root: TreeNode = { name: "root", kind: "DIRECTORY", path: "", children: new Map() };

  for (const item of context) {
    if (item.kind === "DOCUMENT") {
      // Documents go at the root with a special document type
      root.children.set(item.label, { name: item.label, kind: "DOCUMENT", path: item.path, children: new Map() });
      continue;
    }

    const parts = item.path.split('/');
    let current = root;
    
    for (let i = 0; i < parts.length; i++) {
      const part = parts[i];
      if (!current.children.has(part)) {
        current.children.set(part, {
          name: part,
          kind: i === parts.length - 1 ? item.kind : "DIRECTORY",
          path: parts.slice(0, i + 1).join('/'),
          children: new Map()
        });
      }
      current = current.children.get(part)!;
    }
  }

  // If there are no items, show nothing
  if (root.children.size === 0) return null;

  return (
    <div className="context-graph">
      <div className="context-graph-title">
        <span>Context Dependencies</span>
      </div>
      <div className="context-graph-tree">
        {Array.from(root.children.values()).map(node => (
          <TreeNodeView key={node.path} node={node} depth={0} onDetach={onDetach} />
        ))}
      </div>
    </div>
  );
}

function TreeNodeView({ node, depth, onDetach }: { node: TreeNode, depth: number, onDetach: (path: string) => void }) {
  const [open, setOpen] = useState(true);

  const isDir = node.kind === "DIRECTORY";
  const icon = isDir ? (open ? "folder-open" : "folder") : node.kind === "DOCUMENT" ? "file-text" : "file";

  return (
    <div className="tree-node">
      <div
        className={`tree-node-row ${isDir ? "is-dir" : ""}`}
        style={{ "--depth": depth } as CSSProperties}
      >
        <span className="tree-node-icon" onClick={() => isDir && setOpen(!open)}>
          <Icon name={icon} size="sm" />
        </span>
        <span className="tree-node-name" onClick={() => isDir && setOpen(!open)}>{node.name}</span>
        {!isDir && (
          <button
            type="button"
            className="context-detach-btn"
            onClick={() => onDetach(node.path)}
            aria-label={`Detach ${node.name} from context`}
            title="Detach from context"
          >
            <Icon name="close" size="xs" />
          </button>
        )}
      </div>
      {isDir && open && (
        <div className="tree-node-children">
          {Array.from(node.children.values()).map(child => (
            <TreeNodeView key={child.path} node={child} depth={depth + 1} onDetach={onDetach} />
          ))}
        </div>
      )}
    </div>
  );
}
