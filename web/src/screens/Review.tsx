import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { ClipboardCheck, CheckCheck, ArrowRight, Inbox, KeyRound, GitMerge, FlaskConical, UserRound, ShieldAlert } from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { Page } from "../components/ui/Page";
import { PageHeader } from "../components/ui/Layout";
import { Button } from "../components/ui/Button";
import { Chip, RiskBadge, StateBadge } from "../components/ui/Badge";
import { EmptyState, SkeletonCards } from "../components/ui/Feedback";
import { Dialog } from "../components/ui/Dialog";
import { Field, Textarea } from "../components/ui/Form";
import { taskHref } from "../components/domain/TaskBits";
import { useToast } from "../components/ui/Toast";
import { useProject } from "../shell/ProjectContext";
import { api } from "../api/client";
import { invalidate } from "../api/resource";
import { relativeTime } from "../lib/format";
import type { AttentionItem, TaskState } from "../api/types";

const WHY: Partial<Record<TaskState, { icon: LucideIcon; label: string }>> = {
  AUTH_ERROR: { icon: KeyRound, label: "Credentials" },
  NEEDS_HUMAN: { icon: UserRound, label: "Escalated" },
  CONFLICT: { icon: GitMerge, label: "Merge conflict" },
  REVIEWING: { icon: ClipboardCheck, label: "Awaiting approval" },
  INTEGRATION_FAILURE: { icon: GitMerge, label: "Integration" },
  TEST_FAILURE: { icon: FlaskConical, label: "Checks failed" },
  NO_CHECKS: { icon: FlaskConical, label: "No checks configured" },
  BLOCKED: { icon: ShieldAlert, label: "Blocked" },
};

/** Ordered by the backend: what stops the most work comes first. */
export default function Review() {
  const { project, attention } = useProject();
  const [approving, setApproving] = useState<AttentionItem | null>(null);
  const navigate = useNavigate();

  return (
    <Page narrow>
      <PageHeader
        icon={ClipboardCheck}
        title="Review queue"
        description="Everything waiting on a person, most blocking first. Low-risk, verified changes never land here; they complete on their own."
      />
      {!attention ? (
        <SkeletonCards count={3} height={140} />
      ) : attention.length === 0 ? (
        <div className="card">
          <EmptyState
            icon={Inbox}
            title="Nothing needs you"
            action={<Button onClick={() => navigate(`/p/${encodeURIComponent(project)}/tasks`)}>Go to tasks</Button>}
          >
            Reviews, failed checks, conflicts and escalations show up here.
          </EmptyState>
        </div>
      ) : (
        <div className="stack">
          {attention.map((a) => {
            const why = WHY[a.task.state] ?? { icon: Inbox, label: a.task.state };
            return (
              <article className="card review-card" key={a.task.id}>
                <div className="review-head">
                  <span className={`review-icon review-${a.task.state.toLowerCase()}`}>
                    <why.icon size={18} strokeWidth={1.7} aria-hidden />
                  </span>
                  <div className="grow">
                    <div className="row-wrap">
                      <span className="review-why">{why.label}</span>
                      <span className="faint">·</span>
                      <span className="muted" title={a.task.updated_at}>{relativeTime(a.task.updated_at)}</span>
                    </div>
                    <h2 className="review-title">
                      <span className="cell-ref">{a.task.ref}</span> {a.task.title}
                    </h2>
                  </div>
                  <div className="row-wrap review-badges">
                    <RiskBadge risk={a.task.risk_tier} />
                    <StateBadge state={a.task.state} />
                  </div>
                </div>
                <p className="review-reason">{a.reason}</p>
                {a.review && a.review.notes && a.review.notes !== a.reason && <p className="review-notes">{a.review.notes}</p>}
                <div className="review-foot">
                  {a.review?.required_human && <Chip tone="violet">Human approval required</Chip>}
                  <span className="spacer" />
                  <Button variant="ghost" iconRight={ArrowRight} onClick={() => navigate(taskHref(project, a.task.ref))}>
                    Open task
                  </Button>
                  {a.can_approve && (
                    <Button variant="primary" icon={CheckCheck} onClick={() => setApproving(a)}>
                      Approve
                    </Button>
                  )}
                </div>
              </article>
            );
          })}
        </div>
      )}
      <ApproveDialog project={project} item={approving} onClose={() => setApproving(null)} />
    </Page>
  );
}

function ApproveDialog({ project, item, onClose }: { project: string; item: AttentionItem | null; onClose: () => void }) {
  const [notes, setNotes] = useState("");
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  return (
    <Dialog
      open={!!item}
      onClose={() => !busy && onClose()}
      title={item ? `Approve ${item.task.ref}` : "Approve"}
      description="Approving merges the change into the integration branch and re-runs the checks there. It completes only if they still pass."
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button
            variant="primary"
            loading={busy}
            onClick={async () => {
              if (!item) return;
              setBusy(true);
              try {
                const d = await api.approveTask(project, item.task.ref, notes.trim() || undefined);
                toast.success(`${item.task.ref} approved`, `Now ${d.task.state.toLowerCase().replace("_", " ")}.`);
                invalidate(`p:${project}:`);
                setNotes("");
                onClose();
              } catch (e) {
                toast.error("Couldn't approve", e);
              } finally {
                setBusy(false);
              }
            }}
          >
            Approve and integrate
          </Button>
        </>
      }
    >
      <Field label="Review notes" optional>
        <Textarea value={notes} onChange={(e) => setNotes(e.target.value)} rows={3} />
      </Field>
    </Dialog>
  );
}
