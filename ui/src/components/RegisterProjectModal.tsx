import { useEffect, useState } from "react";
import { Icon } from "./Icon";
import { api, type Project,
  errorText,
} from "../api";
import { StatusBanner } from "./StatusBanner";

interface RegisterProjectModalProps {
  onClose: () => void;
  onCreated: (project: Project) => void;
}

export function RegisterProjectModal({ onClose, onCreated }: RegisterProjectModalProps) {
  const [repoPath, setRepoPath] = useState("");
  const [name, setName] = useState("");
  const [initIfMissing, setInitIfMissing] = useState(true);
  const [busy, setBusy] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy && !browsing) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, busy, browsing]);

  const handleBrowse = async () => {
    setBrowsing(true);
    setError(null);
    try {
      const res = await api.browseDirectory();
      if (res.path && !res.cancelled) {
        setRepoPath(res.path);
        if (!name.trim()) {
          const parts = res.path.replace(/[\\/]+$/, "").split(/[\\/]/);
          const folderName = parts[parts.length - 1];
          if (folderName) setName(folderName);
        }
      }
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBrowsing(false);
    }
  };

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    const trimmedPath = repoPath.trim();
    if (!trimmedPath) {
      setError("Please provide a repository path.");
      return;
    }

    setBusy(true);
    setError(null);
    try {
      const res = await api.createProject(trimmedPath, name.trim() || undefined, initIfMissing);
      if (res.ok && res.project) {
        onCreated(res.project);
        onClose();
      } else {
        setError("Failed to register repository.");
      }
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-backdrop" onClick={() => !busy && !browsing && onClose()}>
      <div
        className="modal register-modal"
        onClick={(event) => event.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-labelledby="register-repo-title"
      >
        <div className="modal-head">
          <h2 id="register-repo-title" className="modal-title">Register a Git repository</h2>
          <button
            type="button"
            className="icon-button"
            onClick={onClose}
            disabled={busy || browsing}
            aria-label="Close"
          >
            <Icon name="close" />
          </button>
        </div>

        <div className="modal-body">
          <p className="register-intro">
            Point Pegasus at an existing Git repository on this machine. It will
            detect the project stack and verification commands automatically.
          </p>

          {error && <StatusBanner variant="error">{error}</StatusBanner>}

          <form onSubmit={handleSubmit} className="register-form">
            <div className="field">
              <div className="field-label-row">
                <label className="field-label" htmlFor="register-repo-path">
                  Repository path <span className="field-required">*</span>
                </label>
                <button
                  type="button"
                  className="field-browse"
                  onClick={handleBrowse}
                  disabled={busy || browsing}
                  title="Open the native file explorer to choose a directory"
                >
                  <Icon name="folder-open" /> {browsing ? "Selecting folder…" : "Select folder…"}
                </button>
              </div>
              <input
                id="register-repo-path"
                type="text"
                className="field-control mono"
                placeholder="e.g. D:\projects\my-app or /home/user/my-app"
                value={repoPath}
                onChange={(e) => setRepoPath(e.target.value)}
                disabled={busy || browsing}
                autoFocus
              />
            </div>

            <div className="field">
              <label className="field-label" htmlFor="register-repo-name">
                Project name <span className="field-optional">(optional)</span>
              </label>
              <input
                id="register-repo-name"
                type="text"
                className="field-control"
                placeholder="Defaults to the directory name"
                value={name}
                onChange={(e) => setName(e.target.value)}
                disabled={busy}
              />
            </div>

            <label className="field-check">
              <input
                type="checkbox"
                checked={initIfMissing}
                onChange={(e) => setInitIfMissing(e.target.checked)}
                disabled={busy || browsing}
              />
              <span>Initialize as a new Git repository if it is not one already</span>
            </label>

            <div className="modal-foot">
              <button
                type="button"
                className="act act-neutral"
                onClick={onClose}
                disabled={busy}
              >
                Cancel
              </button>
              <button
                type="submit"
                className="act act-primary"
                disabled={busy || !repoPath.trim()}
              >
                {busy ? "Detecting and registering…" : "Register repository"}
              </button>
            </div>
          </form>
        </div>
      </div>
    </div>
  );
}

