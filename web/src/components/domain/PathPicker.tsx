import { useState } from "react";
import { ChevronRight, CornerLeftUp, File, Folder, FolderGit2, Check } from "lucide-react";
import { Dialog } from "../ui/Dialog";
import { Button } from "../ui/Button";
import { EmptyState, ErrorState, SkeletonRows } from "../ui/Feedback";
import { api } from "../../api/client";
import { useResource } from "../../api/resource";
import { bytes } from "../../lib/format";

/**
 * Browse the repository one level at a time (GET /browse) and pick paths.
 * Used for task context and chat context; it only returns paths, it never
 * grants anything.
 */
export function PathPicker({
  project,
  open,
  onClose,
  onPick,
  title = "Attach files or folders",
  confirmLabel = "Attach",
  already = [],
}: {
  project: string;
  open: boolean;
  onClose: () => void;
  onPick: (paths: string[]) => void | Promise<void>;
  title?: string;
  confirmLabel?: string;
  already?: string[];
}) {
  const [path, setPath] = useState<string | undefined>(undefined);
  const [picked, setPicked] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const view = useResource(open ? `p:${project}:browse:${path ?? ""}` : null, () => api.browse(project, path), { staleMs: 30000 });

  const crumbs = (view.data?.path ?? "").split(/[\\/]/).filter(Boolean);
  const toggle = (p: string) => setPicked((all) => (all.includes(p) ? all.filter((x) => x !== p) : [...all, p]));

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title={title}
      width={640}
      description="Paths are relative to the repository root."
      footer={
        <>
          <span className="muted grow">{picked.length ? `${picked.length} selected` : "Nothing selected"}</span>
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="primary"
            disabled={!picked.length}
            loading={busy}
            onClick={async () => {
              setBusy(true);
              try {
                await onPick(picked);
                setPicked([]);
                onClose();
              } finally {
                setBusy(false);
              }
            }}
          >
            {confirmLabel}
          </Button>
        </>
      }
    >
      <div className="picker-crumbs">
        <button type="button" className="picker-crumb" onClick={() => setPath(undefined)}>
          <FolderGit2 size={15} aria-hidden /> root
        </button>
        {crumbs.map((c, i) => (
          <span key={i} className="row">
            <ChevronRight size={14} className="faint" aria-hidden />
            <button type="button" className="picker-crumb" onClick={() => setPath(crumbs.slice(0, i + 1).join("/"))}>
              {c}
            </button>
          </span>
        ))}
      </div>
      <div className="picker-list">
        {view.error ? (
          <ErrorState error={view.error} onRetry={view.reload} compact />
        ) : !view.data ? (
          <SkeletonRows rows={6} cols={2} />
        ) : (
          <>
            {view.data.parent !== null && view.data.path && (
              <button type="button" className="picker-row" onClick={() => setPath(view.data!.parent || undefined)}>
                <CornerLeftUp size={16} className="faint" aria-hidden />
                <span className="grow">..</span>
              </button>
            )}
            {view.data.entries.length === 0 && <EmptyState icon={Folder} title="Empty folder" compact />}
            {view.data.entries.map((e) => {
              const dir = e.kind === "DIRECTORY";
              const isPicked = picked.includes(e.path);
              const isAlready = already.includes(e.path);
              return (
                <div key={e.path} className={`picker-row${isPicked ? " is-picked" : ""}`}>
                  <button
                    type="button"
                    className="picker-check"
                    aria-pressed={isPicked}
                    aria-label={`${isPicked ? "Unselect" : "Select"} ${e.path}`}
                    disabled={isAlready}
                    onClick={() => toggle(e.path)}
                  >
                    {(isPicked || isAlready) && <Check size={13} strokeWidth={2.5} />}
                  </button>
                  {dir ? <Folder size={16} className="picker-dir" aria-hidden /> : <File size={16} className="faint" aria-hidden />}
                  <button
                    type="button"
                    className="picker-name grow truncate mono"
                    onClick={() => (dir ? setPath(e.path) : toggle(e.path))}
                  >
                    {e.name}
                    {dir && "/"}
                  </button>
                  {isAlready && <span className="faint picker-size">attached</span>}
                  {!dir && !isAlready && <span className="faint picker-size">{bytes(e.size_bytes)}</span>}
                  {dir && <ChevronRight size={15} className="faint" aria-hidden />}
                </div>
              );
            })}
          </>
        )}
      </div>
    </Dialog>
  );
}
