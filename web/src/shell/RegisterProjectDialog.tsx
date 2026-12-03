import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { FolderOpen } from "lucide-react";
import { Dialog } from "../components/ui/Dialog";
import { Button } from "../components/ui/Button";
import { Field, Input, Toggle } from "../components/ui/Form";
import { api } from "../api/client";
import { invalidate } from "../api/resource";
import { useToast } from "../components/ui/Toast";
import { errorText } from "../components/ui/Feedback";
import { desktop } from "../lib/desktop";
import { useActiveTier } from "../lib/tier";

export function RegisterProjectDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [path, setPath] = useState("");
  const [name, setName] = useState("");
  const [init, setInit] = useState(true);
  const [busy, setBusy] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();
  const navigate = useNavigate();
  const tier = useActiveTier();

  const browse = async () => {
    setBrowsing(true);
    try {
      // The desktop app's own dialog when there is one: it opens in front of
      // this window. The engine's picker is the browser's fallback.
      const picked = desktop?.pickFolder
        ? await desktop.pickFolder("Choose a Git repository")
        : (await api.browseDirectory()).path;
      if (picked) {
        setPath(picked);
        setError(null);
      }
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBrowsing(false);
    }
  };

  const submit = async () => {
    if (!path.trim()) {
      setError("Enter the path to a repository.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const r = await api.registerProject({ repo_path: path.trim(), name: name.trim() || undefined, init_if_missing: init, tier });
      invalidate("projects");
      toast.success("Repository registered", r.project.name);
      onClose();
      setPath("");
      setName("");
      navigate(`/p/${encodeURIComponent(r.project.name)}/home`);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog
      open={open}
      onClose={() => !busy && onClose()}
      title={tier === "work" ? "Register a Work repository" : "Register a repository"}
      description={
        tier === "work"
          ? "It becomes a Work project for good: kept apart from Personal, answered only by Work accounts. Pegasus writes nothing into the repository."
          : "Pegasus keeps its own state outside the repository; nothing is written into it."
      }
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button variant="primary" loading={busy} onClick={submit}>
            Register
          </Button>
        </>
      }
    >
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <Field
          label="Repository path"
          htmlFor="repo-path"
          error={error}
          help="An absolute path on this machine."
          aside={
            <Button size="sm" variant="ghost" icon={FolderOpen} loading={browsing} onClick={browse}>
              Browse…
            </Button>
          }
        >
          <Input id="repo-path" mono value={path} onChange={(e) => setPath(e.target.value)} placeholder="D:\code\my-app" autoFocus />
        </Field>
        <Field label="Name" optional htmlFor="repo-name" help="Defaults to the folder name.">
          <Input id="repo-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="my-app" />
        </Field>
        <Toggle
          checked={init}
          onChange={setInit}
          label="Initialise Git if needed"
          description="Runs git init and makes an initial commit when the folder is not a repository yet."
        />
        <button type="submit" hidden />
      </form>
    </Dialog>
  );
}
