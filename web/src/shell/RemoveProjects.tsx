import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Trash2 } from "lucide-react";
import { Dialog } from "../components/ui/Dialog";
import { Button } from "../components/ui/Button";
import { Banner, errorText } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { api } from "../api/client";
import { invalidate } from "../api/resource";
import type { Project } from "../api/types";

/**
 * Remove one project, or every project whose folder is missing
 * (pegasus/projects_admin.py). Lists exactly what will go, says where the
 * backup is written and that the repository folder is not touched. The
 * backend writes and checks the backup before it deletes anything.
 */
export function RemoveProjectsDialog({
  projects,
  missingOnly,
  current,
  onClose,
}: {
  projects: Project[];
  /** "Remove all missing": the backend re-checks each folder is still missing. */
  missingOnly: boolean;
  /** The project the window is on; removing it navigates away. */
  current?: string;
  onClose: () => void;
}) {
  const [dir, setDir] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();
  const navigate = useNavigate();
  const many = projects.length > 1;

  useEffect(() => {
    let live = true;
    api.projectBackups().then((r) => live && setDir(r.dir)).catch(() => undefined);
    return () => {
      live = false;
    };
  }, []);

  const remove = async () => {
    setBusy(true);
    setError(null);
    try {
      let removed: string[];
      let failed: { project: string; detail: string }[] = [];
      if (missingOnly) {
        const r = await api.removeMissingProjects(projects.map((p) => p.name));
        removed = r.removed.map((x) => x.project);
        failed = r.failed;
      } else {
        const r = await api.removeProject(projects[0].name);
        removed = [r.project];
      }
      invalidate("projects");
      invalidate("project-backups");
      if (removed.length) {
        toast.success(
          removed.length === 1 ? `Removed “${removed[0]}”` : `Removed ${removed.length} projects`,
          "A backup was saved. Restore it from Settings → Advanced → Recently removed.",
        );
      }
      if (failed.length) {
        setError(failed.map((f) => `${f.project}: ${f.detail}`).join("\n"));
        return;
      }
      onClose();
      if (current && removed.includes(current)) navigate("/", { replace: true });
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog
      open
      onClose={() => !busy && onClose()}
      title={many ? `Remove ${projects.length} projects?` : `Remove “${projects[0]?.name}”?`}
      description="Pegasus forgets these projects: their chats, memory, attachments and settings."
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button variant="danger" icon={Trash2} loading={busy} disabled={!projects.length} onClick={() => void remove()}>
            {many ? `Remove ${projects.length} projects` : "Remove project"}
          </Button>
        </>
      }
    >
      <div className="stack">
        <ul className="remove-list">
          {projects.map((p) => (
            <li key={p.id}>
              <strong>{p.name}</strong>
              <div className="menu-sub mono truncate" title={p.repo_path}>
                {p.repo_path}
                {!p.folder_exists && " (folder missing)"}
              </div>
            </li>
          ))}
        </ul>
        <p>
          A backup zip is written first{dir ? (
            <>
              {" "}to <span className="mono break-path">{dir}</span>
            </>
          ) : null}
          . If it can't be written, nothing is removed. You can restore it later from Settings → Advanced → Recently
          removed, into this tier only.
        </p>
        <p className="muted">
          The repository folder, its branches and its commits are not touched. Once removed, the folder can be registered
          again, in either tier, as a fresh project.
        </p>
        {error && (
          <Banner tone="danger">
            <span style={{ whiteSpace: "pre-line" }}>{error}</span>
          </Banner>
        )}
      </div>
    </Dialog>
  );
}
