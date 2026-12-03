import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { FolderGit2, GitBranch, ImagePlus, KeyRound, MessagesSquare } from "lucide-react";
import { Skeleton } from "../components/ui/Feedback";
import { ErrorCard } from "../components/domain/ErrorCard";
import { ProviderMark } from "../components/domain/ProviderMark";
import { useToast } from "../components/ui/Toast";
import { useProject } from "../shell/ProjectContext";
import { PROVIDER_LABEL, SignInButton } from "../shell/Fixes";
import { api } from "../api/client";
import { invalidate, useResource } from "../api/resource";
import type { ErrorInfo, ModelInfo } from "../api/types";
import { relativeTime, absoluteTime, pluralize } from "../lib/format";
import { Composer } from "./chat/Composer";
import { ModelPicker } from "./chat/ModelPicker";
import { UsageIndicator } from "./chat/ComposerControls";
import { IMAGE_LIMITS, useImageDraft } from "./chat/images";
import { queueFirstMessage } from "./chat/firstMessage";

/*
 * Home, rebuilt as a start screen like Claude Code's (docs/PLAN-CHAT-FIRST.md §5):
 * a composer that starts a chat, the one piece of Git state a chat user cares
 * about, recent chats, and notices only when something is wrong. Nothing about
 * tasks, runs, integration or baselines - those screens are frozen and hidden.
 */

/** Providers whose account can be signed in from the app (pegasus/accounts.py). */
const SIGN_IN_PROVIDERS = new Set(["claude_code", "gemini_cli"]);
const MODEL_KEY = "pegasus.home.model";

function readLocal(key: string): string {
  try {
    return localStorage.getItem(key) ?? "";
  } catch {
    return "";
  }
}
function writeLocal(key: string, v: string) {
  try {
    if (v) localStorage.setItem(key, v);
    else localStorage.removeItem(key);
  } catch {
    /* storage unavailable: the value just won't persist */
  }
}

/**
 * Shown only when no AI account is signed in, and gone the moment one is.
 * Without it a first chat was the place somebody found out, from an OAuth error.
 */
function ConnectAccount() {
  const { project, current } = useProject();
  const accounts = useResource("accounts", () => api.accounts());
  const list = accounts.data ?? [];
  if (!accounts.data || list.some((a) => a.signed_in === true)) return null;
  const usable = list.filter((a) => a.installed);
  if (current?.tier === "work" && list.length === 0) {
    // Work has no accounts until one is added: there is nothing to install or
    // sign in to yet, only an account to create.
    return (
      <div className="connect-card" role="region" aria-label="Add a Work account">
        <KeyRound size={22} aria-hidden className="connect-icon" />
        <div className="grow">
          <div className="connect-title">Add a Work account to start</div>
          <div className="muted">
            Work projects are answered only by a Work Claude account, kept apart from your personal ones.
          </div>
        </div>
        <Link className="btn btn-primary btn-sm" to={`/p/${encodeURIComponent(project)}/settings/ai-accounts`}>
          <span className="btn-label">Add a Work account</span>
        </Link>
      </div>
    );
  }
  return (
    <div className="connect-card" role="region" aria-label="Connect an AI account">
      <KeyRound size={22} aria-hidden className="connect-icon" />
      <div className="grow">
        <div className="connect-title">Connect an AI account to start</div>
        <div className="muted">Pegasus chats through your own Claude or Gemini account. Sign in once; Pegasus never sees your password.</div>
      </div>
      <div className="row-wrap">
        {usable.length ? (
          usable.map((a) => (
            <SignInButton key={a.provider} provider={a.provider} label={`Sign in to ${a.label}`} variant={a.provider === "claude_code" ? "primary" : "secondary"} />
          ))
        ) : (
          <span className="muted">Install Claude Code or the Antigravity CLI first.</span>
        )}
      </div>
    </div>
  );
}

/** The model a new chat starts on: the last one picked here, else the first usable one. */
function initialModel(models: ModelInfo[], remembered: string): string | null {
  const usable = (m: ModelInfo) => m.available && m.signed_in !== false;
  const kept = models.find((m) => m.key === remembered);
  if (kept && usable(kept)) return kept.key;
  return (models.find(usable) ?? models.find((m) => m.available) ?? kept ?? models[0])?.key ?? null;
}

export default function Home() {
  const { project, current } = useProject();
  const navigate = useNavigate();
  const toast = useToast();
  const imageInput = useRef<HTMLInputElement>(null);
  const base = `/p/${encodeURIComponent(project)}`;
  const homeDraftKey = `pegasus.draft.${project}.__home`;

  const models = useResource("models", api.models, { staleMs: 60000 });
  const threads = useResource(`p:${project}:threads:false`, () => api.threads(project, false));
  const tree = useResource(`p:${project}:working-tree`, () => api.workingTree(project), { interval: 15000, staleMs: 5000 });

  const [draft, setDraftState] = useState(() => readLocal(homeDraftKey));
  const [modelKey, setModelKey] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const draftImages = useImageDraft((message) => toast.error("Couldn't add image", message));

  useEffect(() => draftImages.clear(), [project]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => setDraftState(readLocal(homeDraftKey)), [homeDraftKey]);
  useEffect(() => {
    if (models.data && modelKey === null) setModelKey(initialModel(models.data, readLocal(MODEL_KEY)));
  }, [models.data, modelKey]);

  const setDraft = (v: string) => {
    setDraftState(v);
    writeLocal(homeDraftKey, v);
  };
  const chooseModel = (k: string) => {
    setModelKey(k);
    writeLocal(MODEL_KEY, k);
  };

  const modelMap = useMemo(() => new Map((models.data ?? []).map((m) => [m.key, m])), [models.data]);
  const model = modelKey ? modelMap.get(modelKey) : undefined;
  const folderMissing = current !== undefined && !current.folder_exists;
  const needsSignIn = !!model && SIGN_IN_PROVIDERS.has(model.provider) && model.signed_in === false;

  const disabledReason = folderMissing
    ? "This project's folder is missing"
    : !models.data
      ? null
      : !model
        ? "Choose a model to start"
        : !model.available
          ? `${model.display_name} is unavailable: ${model.reason ?? "no credential"}`
          : needsSignIn
            ? `Sign in to ${PROVIDER_LABEL[model.provider]} to chat with ${model.display_name}`
            : null;

  const blocker: ErrorInfo | null =
    needsSignIn && model
      ? {
          title: `Sign in to ${PROVIDER_LABEL[model.provider]}`,
          message: `${model.display_name} answers through ${PROVIDER_LABEL[model.provider]}, which isn't signed in on this computer yet.`,
          action: { kind: "sign_in", provider: model.provider },
          technical: "",
        }
      : null;

  const start = async () => {
    const text = draft.trim();
    if ((!text && draftImages.images.length === 0) || sending) return;
    setSending(true);
    try {
      const thread = await api.createThread(project, modelKey ? { model_key: modelKey } : {});
      queueFirstMessage(project, thread.ref, text, draftImages.images);
      setDraft("");
      draftImages.clear();
      invalidate(`p:${project}:threads`);
      navigate(`${base}/chat/${encodeURIComponent(thread.ref)}`);
    } catch (e) {
      toast.error("Couldn't start a chat", e);
      setSending(false);
    }
  };

  const recent = useMemo(
    () => [...(threads.data ?? [])].sort((a, b) => b.updated_at.localeCompare(a.updated_at)).slice(0, 5),
    [threads.data],
  );

  return (
    <div className="home">
      <div className="home-inner">
        <h1 className="home-title">What are we working on?</h1>

        <ConnectAccount />
        {blocker && <ErrorCard info={blocker} />}

        <Composer
          value={draft}
          onChange={setDraft}
          onSend={start}
          onStop={() => {}}
          running={false}
          sending={sending}
          socket="open"
          disabledReason={disabledReason}
          images={draftImages.images}
          onAddImages={draftImages.add}
          onRemoveImage={draftImages.remove}
          lead={
            <button
              type="button"
              className="cchip cchip-icon"
              aria-label="Add an image"
              data-tip="Add an image"
              data-tip-side="top"
              onClick={() => imageInput.current?.click()}
            >
              <ImagePlus size={16} strokeWidth={1.8} aria-hidden />
            </button>
          }
          controls={
            models.data ? (
              <ModelPicker models={models.data} value={modelKey} onChange={chooseModel} />
            ) : (
              <Skeleton w={160} h={24} />
            )
          }
          trailing={<UsageIndicator project={project} provider={model?.provider} threadUsage={undefined} />}
        />
        <input
          ref={imageInput}
          type="file"
          hidden
          multiple
          accept={IMAGE_LIMITS.types.join(",")}
          aria-label="Add an image"
          onChange={(e) => {
            void draftImages.add(Array.from(e.target.files ?? []));
            e.target.value = "";
          }}
        />

        <div className="home-project" aria-label="Project">
          <span className="row">
            <FolderGit2 size={14} aria-hidden />
            <span title={current?.repo_path}>{current?.name ?? project}</span>
          </span>
          {tree.data?.branch && (
            <span className="row">
              <GitBranch size={14} aria-hidden />
              <span className="mono">{tree.data.branch}</span>
            </span>
          )}
          {tree.data && tree.data.changed !== null && (
            <span className={tree.data.changed ? "home-dirty" : "faint"}>
              {tree.data.changed ? `${pluralize(tree.data.changed, "uncommitted change")}` : "Working tree clean"}
            </span>
          )}
        </div>

        <section className="home-recent" aria-labelledby="home-recent-title">
          <h2 id="home-recent-title" className="home-recent-title">Recent chats</h2>
          {!threads.data ? (
            <div className="home-recent-list">
              {Array.from({ length: 3 }).map((_, i) => (
                <div className="home-recent-row" key={i}>
                  <Skeleton w="55%" />
                </div>
              ))}
            </div>
          ) : recent.length === 0 ? (
            <p className="faint home-recent-empty">
              <MessagesSquare size={14} aria-hidden /> No chats yet. Your first one starts above, and it keeps its history when you switch between Claude and Gemini.
            </p>
          ) : (
            <ul className="home-recent-list">
              {recent.map((t) => {
                const m = t.model_key ? modelMap.get(t.model_key) : undefined;
                return (
                  <li key={t.id}>
                    <Link to={`${base}/chat/${encodeURIComponent(t.ref)}`} className="home-recent-row">
                      <span className="home-recent-name truncate">{t.title || "Untitled chat"}</span>
                      {m && (
                        <span className="home-recent-model">
                          <ProviderMark provider={m.provider} size={14} />
                          <span className="truncate">{m.display_name}</span>
                        </span>
                      )}
                      <span className="home-recent-time" title={absoluteTime(t.updated_at)}>
                        {relativeTime(t.updated_at)}
                      </span>
                    </Link>
                  </li>
                );
              })}
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}
