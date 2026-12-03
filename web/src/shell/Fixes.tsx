import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { CheckCircle2, ExternalLink, EyeOff, FolderOpen, KeyRound, LogIn, RotateCcw, Trash2 } from "lucide-react";
import { RemoveProjectsDialog } from "./RemoveProjects";
import { useProject } from "./ProjectContext";
import { Dialog } from "../components/ui/Dialog";
import { Button } from "../components/ui/Button";
import { Field, Input } from "../components/ui/Form";
import { Banner, Spinner, errorText } from "../components/ui/Feedback";
import { useToast } from "../components/ui/Toast";
import { api } from "../api/client";
import { invalidate } from "../api/resource";
import type { LoginView, Project } from "../api/types";
import { desktop } from "../lib/desktop";

/**
 * The two problems a person can fix without leaving the app, reachable from
 * anywhere that meets them: an error card, a banner, the model picker,
 * settings. Before this, both arrived as raw errors - "OAuth session expired",
 * "[WinError 267] The directory name is invalid" - and the fix was a terminal
 * command or a database edit.
 */
interface Fixes {
  /**
   * Open the sign-in for an AI account: an account key ("claude-2") or a
   * provider name (`claude_code`, `gemini_cli`) meaning its default account.
   * `name` titles the dialog when the ref is a key.
   */
  signIn: (ref: string, onSignedIn?: () => void, name?: string) => void;
  /** Point a project whose folder moved at its new location, or hide it. */
  locateFolder: (project: Project) => void;
  /** Remove projects, backup first. `missingOnly` is "Remove all missing". */
  removeProjects: (projects: Project[], missingOnly?: boolean) => void;
}

const FixesContext = createContext<Fixes | null>(null);

export function useFixes(): Fixes {
  const ctx = useContext(FixesContext);
  if (!ctx) throw new Error("useFixes outside FixesProvider");
  return ctx;
}

export const PROVIDER_LABEL: Record<string, string> = {
  claude_code: "Claude Code",
  gemini_cli: "Gemini (Antigravity CLI)",
};

export function FixesProvider({ children }: { children: ReactNode }) {
  const [signingIn, setSigningIn] = useState<{ ref: string; name?: string; onSignedIn?: () => void } | null>(null);
  const [locating, setLocating] = useState<Project | null>(null);
  const signIn = useCallback(
    (ref: string, onSignedIn?: () => void, name?: string) => setSigningIn({ ref, name, onSignedIn }),
    [],
  );
  const locateFolder = useCallback((project: Project) => setLocating(project), []);
  const { project: currentProject } = useProject();
  const [removing, setRemoving] = useState<{ projects: Project[]; missingOnly: boolean } | null>(null);
  const removeProjects = useCallback(
    (projects: Project[], missingOnly = false) => projects.length && setRemoving({ projects, missingOnly }),
    [],
  );
  return (
    <FixesContext.Provider value={{ signIn, locateFolder, removeProjects }}>
      {children}
      {signingIn && (
        <SignInDialog
          account={signingIn.ref}
          name={signingIn.name}
          onClose={() => setSigningIn(null)}
          onSignedIn={signingIn.onSignedIn}
        />
      )}
      {locating && (
        <LocateFolderDialog
          project={locating}
          onClose={() => setLocating(null)}
          onRemove={() => {
            setRemoving({ projects: [locating], missingOnly: false });
            setLocating(null);
          }}
        />
      )}
      {removing && (
        <RemoveProjectsDialog
          projects={removing.projects}
          missingOnly={removing.missingOnly}
          current={currentProject}
          onClose={() => setRemoving(null)}
        />
      )}
    </FixesContext.Provider>
  );
}

/* ---------------- Sign in ---------------- */

const DONE = new Set(["succeeded", "failed", "cancelled"]);

/** Which CLI an account ref belongs to. Only Claude Code accounts can be added,
 * so any key that is not a provider name is a Claude one unless it says gemini. */
function providerOf(ref: string): string {
  if (ref in PROVIDER_LABEL) return ref;
  return ref.startsWith("gemini") ? "gemini_cli" : "claude_code";
}

function SignInDialog({
  account,
  name,
  onClose,
  onSignedIn,
}: {
  account: string;
  name?: string;
  onClose: () => void;
  onSignedIn?: () => void;
}) {
  const provider = providerOf(account);
  const label = name ? `${PROVIDER_LABEL[provider]} – ${name}` : (PROVIDER_LABEL[provider] ?? provider);
  const [view, setView] = useState<LoginView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [code, setCode] = useState("");
  const [sendingCode, setSendingCode] = useState(false);
  const [method, setMethod] = useState<"claudeai" | "console">("claudeai");
  const toast = useToast();
  const announced = useRef(false);

  const start = useCallback(
    async (m: "claudeai" | "console") => {
      setError(null);
      setView(null);
      setCode("");
      announced.current = false;
      try {
        setView(await api.startSignIn(account, m));
      } catch (e) {
        setError(errorText(e));
      }
    },
    [account],
  );

  useEffect(() => {
    void start("claudeai");
  }, [start]);

  // Watch the sign-in until the CLI says it worked (or gave up).
  useEffect(() => {
    if (!view || DONE.has(view.state)) return;
    const t = window.setInterval(async () => {
      try {
        setView(await api.signInState(account));
      } catch {
        /* a missed poll is retried on the next tick */
      }
    }, 1500);
    return () => window.clearInterval(t);
  }, [view?.state, view?.id, account]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (view?.state === "succeeded" && !announced.current) {
      announced.current = true;
      invalidate("models");
      invalidate("accounts");
      toast.success(`Signed in to ${label}`);
      onSignedIn?.();
    }
  }, [view?.state]); // eslint-disable-line react-hooks/exhaustive-deps

  const close = () => {
    // Leaving mid-way stops the CLI's sign-in rather than leaving it waiting.
    if (view && !DONE.has(view.state)) void api.cancelSignIn(account).catch(() => undefined);
    onClose();
  };

  const sendCode = async () => {
    if (!code.trim()) return;
    setSendingCode(true);
    try {
      setView(await api.submitSignInCode(account, code));
    } catch (e) {
      setError(errorText(e));
    } finally {
      setSendingCode(false);
    }
  };

  const succeeded = view?.state === "succeeded";
  const failed = view?.state === "failed" || view?.state === "cancelled" || !!error;

  return (
    <Dialog
      open
      onClose={close}
      title={succeeded ? `You're signed in to ${label}` : `Sign in to ${label}`}
      description={
        succeeded
          ? undefined
          : provider === "claude_code"
            ? "Pegasus uses your own Claude account. You sign in on Anthropic's website; Pegasus never sees your password."
            : "Pegasus uses your own Google account through the Antigravity CLI. You sign in in its window; Pegasus never sees your password."
      }
      footer={
        succeeded ? (
          <Button variant="primary" onClick={onClose} data-autofocus>
            Done
          </Button>
        ) : failed ? (
          <>
            <Button variant="ghost" onClick={onClose}>
              Close
            </Button>
            <Button variant="primary" icon={RotateCcw} onClick={() => void start(method)}>
              Try again
            </Button>
          </>
        ) : (
          <Button variant="ghost" onClick={close}>
            Cancel
          </Button>
        )
      }
    >
      <div className="stack signin">
        {succeeded ? (
          <div className="signin-done">
            <CheckCircle2 size={28} aria-hidden />
            <p>{view?.message}</p>
          </div>
        ) : failed ? (
          <Banner tone="danger">{error ?? view?.message ?? "Sign-in did not finish."}</Banner>
        ) : !view ? (
          <div className="row">
            <Spinner /> Starting sign-in…
          </div>
        ) : (
          <>
            <ol className="signin-steps">
              <li>
                <strong>{view.message}</strong>
                {view.url && (
                  <div className="signin-sub">
                    Didn't see it?{" "}
                    <a href={view.url} target="_blank" rel="noreferrer">
                      Open the sign-in page <ExternalLink size={12} aria-hidden />
                    </a>
                  </div>
                )}
              </li>
              {view.accepts_code && (
                <li>
                  If the page shows you a code, paste it here:
                  <form
                    className="signin-code"
                    onSubmit={(e) => {
                      e.preventDefault();
                      void sendCode();
                    }}
                  >
                    <Input
                      value={code}
                      onChange={(e) => setCode(e.target.value)}
                      placeholder="Paste the code"
                      aria-label="Sign-in code"
                      autoComplete="off"
                      spellCheck={false}
                    />
                    <Button type="submit" icon={KeyRound} loading={sendingCode} disabled={!code.trim()}>
                      Submit
                    </Button>
                  </form>
                </li>
              )}
            </ol>
            <div className="row muted">
              <Spinner size={14} /> Waiting for you to finish signing in…
            </div>
            {provider === "claude_code" && (
              <button
                type="button"
                className="linkish signin-alt"
                onClick={() => {
                  const next = method === "claudeai" ? "console" : "claudeai";
                  setMethod(next);
                  void api.cancelSignIn(account).catch(() => undefined).then(() => start(next));
                }}
              >
                {method === "claudeai"
                  ? "Use an Anthropic Console account (API billing) instead"
                  : "Use a Claude subscription instead"}
              </button>
            )}
          </>
        )}
      </div>
    </Dialog>
  );
}

/* ---------------- Missing folder ---------------- */

function LocateFolderDialog({ project, onClose, onRemove }: { project: Project; onClose: () => void; onRemove: () => void }) {
  const [path, setPath] = useState("");
  const [busy, setBusy] = useState<"save" | "hide" | "browse" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();
  const navigate = useNavigate();

  const browse = async () => {
    setBusy("browse");
    try {
      const picked = desktop?.pickFolder
        ? await desktop.pickFolder(`Where is “${project.name}” now?`)
        : (await api.browseDirectory()).path;
      if (picked) {
        setPath(picked);
        setError(null);
      }
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  };

  const save = async () => {
    if (!path.trim()) {
      setError("Choose the folder the project moved to.");
      return;
    }
    setBusy("save");
    setError(null);
    try {
      await api.relocateProject(project.name, path.trim());
      invalidate("projects");
      invalidate(`p:${project.name}:overview`);
      toast.success(`Found “${project.name}”`, path.trim());
      onClose();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  };

  const hide = async () => {
    setBusy("hide");
    try {
      await api.hideProject(project.name);
      invalidate("projects");
      toast.success(`Hid “${project.name}”`, "Its tasks and chats are kept. Show it again from the project menu.");
      onClose();
      navigate("/", { replace: true });
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(null);
    }
  };

  return (
    <Dialog
      open
      onClose={onClose}
      title={`Where is “${project.name}” now?`}
      description={
        <>
          Pegasus can't find this project's folder at <span className="mono">{project.repo_path}</span>. If you moved or renamed it,
          choose its new location. If it's gone for good, hide the project (its tasks and chats are kept), or remove it
          (a backup is saved first).
        </>
      }
      footer={
        <>
          <Button variant="ghost" icon={EyeOff} loading={busy === "hide"} onClick={() => void hide()}>
            Hide project
          </Button>
          <Button variant="ghost" icon={Trash2} onClick={onRemove}>
            Remove…
          </Button>
          <span className="spacer" />
          <Button variant="ghost" onClick={onClose}>
            Cancel
          </Button>
          <Button variant="primary" loading={busy === "save"} onClick={() => void save()}>
            Use this folder
          </Button>
        </>
      }
    >
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        <Field
          label="New location"
          htmlFor="relocate-path"
          error={error}
          aside={
            <Button size="sm" variant="ghost" icon={FolderOpen} loading={busy === "browse"} onClick={() => void browse()}>
              Browse…
            </Button>
          }
        >
          <Input id="relocate-path" mono value={path} onChange={(e) => setPath(e.target.value)} placeholder="D:\code\my-app" autoFocus />
        </Field>
        <button type="submit" hidden />
      </form>
    </Dialog>
  );
}

/** A button that opens sign-in for one provider's default account, or for `account`. */
export function SignInButton({
  provider,
  account,
  name,
  label,
  variant = "primary",
  size = "sm",
}: {
  provider: string;
  account?: string;
  name?: string;
  label?: string;
  variant?: "primary" | "secondary" | "ghost";
  size?: "sm" | "md";
}) {
  const fixes = useFixes();
  return (
    <Button variant={variant} size={size} icon={LogIn} onClick={() => fixes.signIn(account ?? provider, undefined, name)}>
      {label ?? `Sign in to ${PROVIDER_LABEL[provider] ?? provider}`}
    </Button>
  );
}
