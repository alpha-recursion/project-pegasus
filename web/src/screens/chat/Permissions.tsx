import { useEffect, useState } from "react";
import { Check, FolderCheck, ScrollText, ShieldQuestion, X } from "lucide-react";
import { Button } from "../../components/ui/Button";
import { useToast } from "../../components/ui/Toast";
import { api } from "../../api/client";
import type { PermissionRequest } from "../../api/types";

/**
 * A tool call the Claude Code hook is holding for the person (plan phase 6).
 *
 * The hook waits in its own process; this card is the only way to answer it.
 * "Allow once" may go beyond the chat's allowed paths (owner, 2026-11-17); the
 * floor (.git, .env, outside the project) never reaches this card. No answer
 * within the hook's wait is a refusal, which the countdown says.
 */
export function PermissionCards({
  project,
  threadRef,
  requests,
  onSettled,
}: {
  project: string;
  threadRef: string;
  requests: PermissionRequest[];
  onSettled: (id: number) => void;
}) {
  if (!requests.length) return null;
  return (
    <div className="perm-stack" role="region" aria-label="Waiting for your permission">
      {requests.map((r) => (
        <PermissionCard key={r.id} project={project} threadRef={threadRef} request={r} onSettled={onSettled} />
      ))}
    </div>
  );
}

function verb(r: PermissionRequest): string {
  if (r.kind === "command") return "run a command";
  if (/^(Write|NotebookEdit)$/.test(r.tool)) return "write a file";
  return "edit a file";
}

function useCountdown(createdAt: string, seconds: number): number {
  const started = Date.parse(createdAt.endsWith("Z") || createdAt.includes("+") ? createdAt : `${createdAt}Z`);
  const left = () => Math.max(0, Math.round((started + seconds * 1000 - Date.now()) / 1000));
  const [value, setValue] = useState(left);
  useEffect(() => {
    const t = window.setInterval(() => setValue(left()), 1000);
    return () => window.clearInterval(t);
  }); // eslint-disable-line react-hooks/exhaustive-deps
  return Number.isFinite(value) ? value : seconds;
}

function PermissionCard({
  project,
  threadRef,
  request: r,
  onSettled,
}: {
  project: string;
  threadRef: string;
  request: PermissionRequest;
  onSettled: (id: number) => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const left = useCountdown(r.created_at, r.expires_in);
  const mm = Math.floor(left / 60);
  const ss = String(left % 60).padStart(2, "0");

  const decide = async (decision: "once" | "path" | "deny") => {
    setBusy(decision);
    try {
      await api.answerPermission(project, threadRef, r.id, decision);
      onSettled(r.id);
    } catch (e) {
      toast.error("Couldn't send your answer", e);
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="perm-card" role="alertdialog" aria-labelledby={`perm-${r.id}-title`}>
      <div className="perm-head">
        <ShieldQuestion size={16} aria-hidden className="perm-icon" />
        <span id={`perm-${r.id}-title`} className="perm-title">
          Claude wants to {verb(r)}
        </span>
        <span className="perm-timer muted" title="With no answer, Pegasus refuses it">
          {mm}:{ss}
        </span>
      </div>
      <pre className="perm-target mono">{r.target}</pre>
      <p className="perm-reason muted">
        {r.kind === "command"
          ? "This command changes something this chat's allowed paths don't cover."
          : "This path is not in this chat's allowed paths."}
      </p>
      <div className="perm-actions">
        <Button size="sm" variant="primary" icon={Check} disabled={!!busy} loading={busy === "once"} onClick={() => void decide("once")}>
          Allow once
        </Button>
        {r.suggested_glob && (
          <Button size="sm" icon={FolderCheck} disabled={!!busy} loading={busy === "path"} onClick={() => void decide("path")}>
            Allow <span className="mono">{r.suggested_glob}</span> in this chat
          </Button>
        )}
        <span className="spacer" />
        <Button size="sm" variant="ghost" icon={X} disabled={!!busy} loading={busy === "deny"} onClick={() => void decide("deny")}>
          Deny
        </Button>
      </div>
    </div>
  );
}

/**
 * Shown under a plan while the chat is in Plan mode. Claude Code's own
 * approval tool (ExitPlanMode) is disabled in the headless CLI, so the answer
 * is the plan and Pegasus asks for the approval: switching the chat out of
 * Plan restarts the CLI in the chosen mode, and the next message carries it out.
 */
export function PlanApproval({
  onApprove,
  onKeepPlanning,
  busy,
}: {
  onApprove: () => void;
  onKeepPlanning: () => void;
  busy: boolean;
}) {
  return (
    <div className="plan-approval" role="region" aria-label="Plan approval">
      <ScrollText size={16} aria-hidden className="perm-icon" />
      <span className="grow">
        <strong>Ready to carry out this plan?</strong>
        <span className="muted"> Approving leaves Plan mode; edits outside the allowed paths will still ask you.</span>
      </span>
      <Button size="sm" variant="ghost" onClick={onKeepPlanning} disabled={busy}>
        Keep planning
      </Button>
      <Button size="sm" variant="primary" icon={Check} onClick={onApprove} loading={busy} disabled={busy}>
        Approve and run
      </Button>
    </div>
  );
}
