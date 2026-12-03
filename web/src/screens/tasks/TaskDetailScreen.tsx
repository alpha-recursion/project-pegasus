import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import {
  ArrowLeft, ListChecks, Pause, Square, RotateCcw, ListRestart, CheckCheck, MoreHorizontal, Save, PackageOpen, Copy,
  LayoutList, Activity, FileDiff, FlaskConical, History, ShieldX, ScrollText, Target, Save as SaveIcon,
  ClipboardCheck, Lightbulb, FileText, FolderTree, FileSymlink, Network, Gauge, HardDrive, Plus, X, FolderPlus,
  MessagesSquare,
} from "lucide-react";
import { Page } from "../../components/ui/Page";
import { Card, KeyValues } from "../../components/ui/Layout";
import { Button, IconButton } from "../../components/ui/Button";
import { Chip, RiskBadge, StateBadge } from "../../components/ui/Badge";
import { Banner, EmptyState, ErrorState, Skeleton, SkeletonRows, errorText } from "../../components/ui/Feedback";
import { Tabs, Field, Input, Textarea } from "../../components/ui/Form";
import { Popover, MenuItem, MenuDivider } from "../../components/ui/Popover";
import { ConfirmDialog, Dialog } from "../../components/ui/Dialog";
import { CodeBlock, Code } from "../../components/ui/CodeBlock";
import { DiffView } from "../../components/ui/DiffView";
import { Markdown } from "../../components/ui/Markdown";
import { DataTable } from "../../components/ui/DataTable";
import { Timeline, TimelineEvent } from "../../components/domain/Timeline";
import { StartButton, TaskLink } from "../../components/domain/TaskBits";
import { PathPicker } from "../../components/domain/PathPicker";
import { OpenInMenu } from "../../components/domain/OpenIn";
import { CatAnimation } from "../../components/ui/CatAnimation";
import { useToast } from "../../components/ui/Toast";
import { useProject } from "../../shell/ProjectContext";
import { api } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import { actionsFor, EXIT_META, STATE_META } from "../../lib/states";
import { absoluteTime, compact, duration, money, num, relativeTime, shortSha, pluralize, bytes } from "../../lib/format";
import type { Run, TaskDetail, Verification } from "../../api/types";

type TabKey = "overview" | "activity" | "changes" | "checks" | "runs" | "denials" | "prompt";

export default function TaskDetailScreen() {
  const { ref = "" } = useParams();
  const { project, attention } = useProject();
  const key = `p:${project}:task:${ref}`;
  const detail = useResource(key, () => api.task(project, ref), { interval: 10000 });
  const [tab, setTab] = useState<TabKey>("overview");
  const toast = useToast();
  const [busy, setBusy] = useState<string | null>(null);
  const [dialog, setDialog] = useState<null | "cancel" | "approve" | "reopen" | "handoff">(null);
  const base = `/p/${encodeURIComponent(project)}`;

  if (detail.error && !detail.data) {
    return (
      <Page>
        <BackLink base={base} />
        <div className="card">
          <ErrorState error={detail.error} onRetry={detail.reload} />
        </div>
      </Page>
    );
  }
  if (!detail.data) return <DetailSkeleton base={base} />;

  const d = detail.data;
  const t = d.task;
  const canApprove = attention?.some((a) => a.task.id === t.id && a.can_approve) ?? (t.state === "REVIEWING" && !!d.review && !d.review.approved_at);
  const actions = actionsFor(t, canApprove, { hasCheckpoint: !!d.checkpoint, hasRuns: d.runs.length > 0 });
  const meta = STATE_META[t.state];
  // Work adopted from a conversation arrives already written: no agent ran it,
  // so its story is the commit, the checks and the review rather than a run log.
  const adopted = !!d.origin_thread && d.runs.length === 0 && !!t.base_commit;
  const chatHref = d.origin_thread ? `${base}/chat/${encodeURIComponent(d.origin_thread)}` : null;

  const act = async (
    label: string,
    fn: () => Promise<{ message?: string; status?: string } | unknown>,
    success: string,
    busyKey: string = label,
  ) => {
    setBusy(busyKey);
    try {
      const r = (await fn()) as { message?: string; already_requested?: boolean; integration_queued?: string } | undefined;
      if (r && typeof r === "object" && r.integration_queued) {
        // Approved, but another gate held integration: the merge was queued, not done.
        toast.info(`${t.ref} approved — merge queued`, r.integration_queued);
      } else {
        toast.success(success, r && typeof r === "object" && "message" in r ? r.message : undefined);
      }
      invalidate(`p:${project}:`);
    } catch (e) {
      toast.error(`Couldn't ${label}`, e);
    } finally {
      setBusy(null);
    }
  };

  const latestVerification = d.verifications[d.verifications.length - 1];
  const failing = latestVerification && latestVerification.passed === false ? latestVerification.newly_failing.length : 0;

  return (
    <Page>
      <BackLink base={base} />
      <header className="detail-head">
        <div className="detail-head-main">
          <div className="row-wrap detail-meta">
            <Chip mono tone="plain">{t.ref}</Chip>
            <StateBadge state={t.state} stop={t.stop_requested} />
            <RiskBadge risk={t.risk_tier} />
            {t.attempt_count > 0 && <span className="muted">{pluralize(t.attempt_count, "attempt")}</span>}
            {chatHref && (
              <Link to={chatHref} className="origin-link">
                <MessagesSquare size={14} strokeWidth={1.75} aria-hidden />
                From conversation {d.origin_thread}
              </Link>
            )}
          </div>
          <h1 className="detail-title">{t.title}</h1>
          <p className="muted">{meta.hint}</p>
        </div>
        <div className="detail-actions">
          {actions.includes("approve") && (
            <Button variant="primary" icon={CheckCheck} onClick={() => setDialog("approve")}>
              Approve
            </Button>
          )}
          {actions.includes("settle") && (
            <Button
              icon={FlaskConical}
              variant={actions.includes("run") || actions.includes("continue") ? "secondary" : "primary"}
              loading={busy === "settle"}
              onClick={() => act("re-run the checks", () => api.settleTask(project, t.ref), "Checks started", "settle")}
            >
              Re-run checks
            </Button>
          )}
          {actions.includes("run") && (
            <StartButton
              project={project}
              kind="run"
              label={t.state === "READY" ? undefined : "Hand to an agent"}
              busy={busy === "run"}
              onStart={(agent) => act("run", () => api.runTask(project, t.ref, agent), `${t.ref} started`)}
            />
          )}
          {actions.includes("continue") && (
            <StartButton
              project={project}
              kind="continue"
              busy={busy === "continue"}
              onStart={(agent) => act("continue", () => api.continueTask(project, t.ref, agent), `${t.ref} resumed from its checkpoint`)}
            />
          )}
          {actions.includes("pause") && (
            <Button icon={Pause} loading={busy === "pause"} onClick={() => act("pause", () => api.pauseTask(project, t.ref), "Pause requested")}>
              Pause
            </Button>
          )}
          {actions.includes("reopen") && (
            <Button icon={RotateCcw} onClick={() => setDialog("reopen")}>
              Reopen
            </Button>
          )}
          {actions.includes("requeue") && (
            <Button
              variant="primary"
              icon={ListRestart}
              loading={busy === "requeue"}
              onClick={() => act("requeue", () => api.requeueTask(project, t.ref), `${t.ref} is ready again`)}
            >
              Requeue
            </Button>
          )}
          <Popover align="end" width={240} trigger={<IconButton icon={MoreHorizontal} label="More actions" />}>
            <MenuItem icon={Save} onSelect={() => act("checkpoint", () => api.checkpointTask(project, t.ref), "Checkpoint saved")}>
              Save checkpoint
            </MenuItem>
            <MenuItem icon={PackageOpen} onSelect={() => setDialog("handoff")}>
              Build handoff package
            </MenuItem>
            <MenuItem icon={Copy} onSelect={() => navigator.clipboard?.writeText(t.ref)}>
              Copy ref
            </MenuItem>
            {actions.includes("cancel") && (
              <>
                <MenuDivider />
                <MenuItem icon={Square} danger onSelect={() => setDialog("cancel")}>
                  Cancel task
                </MenuItem>
              </>
            )}
          </Popover>
        </div>
      </header>

      {t.stop_requested && (
        <Banner tone="info">
          A {t.stop_requested} was requested{t.stop_requested_by ? ` by ${t.stop_requested_by}` : ""}{" "}
          {relativeTime(t.stop_requested_at)}. The run is committing in-scope work and saving a checkpoint before it stops.
        </Banner>
      )}
      {t.state === "DISCOVERED" && (
        <Banner tone="info">
          This task was proposed and hasn't been accepted yet. Promote it from the CLI to make it runnable:{" "}
          <Code>pegasus task promote {t.ref} --project {project}</Code>
        </Banner>
      )}
      {adopted && (
        <Banner tone="info" icon={MessagesSquare}>
          Adopted from conversation {d.origin_thread} — no agent ran it. Its story is the commit on its branch, the
          checks and the review below.
          {t.state === "TEST_FAILURE" && " Hand it to an agent to fix what failed; the agent is told which checks failed."}
          {t.state === "VERIFYING" && " If the checks never finish (the machine restarted), re-run them."}
        </Banner>
      )}

      <div className="detail-tabs">
        <Tabs
          value={tab}
          onChange={setTab}
          options={[
            { value: "overview", label: "Overview", icon: LayoutList },
            { value: "activity", label: "Activity", icon: Activity },
            { value: "changes", label: "Changes", icon: FileDiff },
            { value: "checks", label: "Checks", icon: FlaskConical, count: failing, tone: "danger" },
            { value: "runs", label: "Runs", icon: History, count: d.runs.length },
            { value: "denials", label: "Scope denials", icon: ShieldX, count: d.denials.length, tone: "danger" },
            { value: "prompt", label: "Prompt", icon: ScrollText },
          ]}
          extra={<CatAnimation />}
        />
      </div>

      {tab === "overview" && <Overview d={d} project={project} detailKey={key} />}
      {tab === "activity" && <Feed project={project} taskRef={t.ref} adoptedFrom={adopted ? d.origin_thread : null} />}
      {tab === "changes" && <Changes project={project} taskRef={t.ref} />}
      {tab === "checks" && <Checks verifications={d.verifications} />}
      {tab === "runs" && <Runs runs={d.runs} />}
      {tab === "denials" && <Denials d={d} />}
      {tab === "prompt" && <PromptTab project={project} taskRef={t.ref} />}

      <ConfirmDialog
        open={dialog === "cancel"}
        onClose={() => setDialog(null)}
        danger
        title={`Cancel ${t.ref}?`}
        confirmLabel="Cancel task"
        onConfirm={() => act("cancel", () => api.cancelTask(project, t.ref), "Cancel requested")}
      >
        {["ASSIGNED", "RUNNING", "VERIFYING"].includes(t.state)
          ? "The running agent is stopped, in-scope work is committed and a checkpoint is saved. You can reopen the task later."
          : "The task will not be scheduled again. You can reopen it later."}
      </ConfirmDialog>
      <NotesDialog
        open={dialog === "approve"}
        onClose={() => setDialog(null)}
        title={`Approve ${t.ref}`}
        description="Approving merges the change into the integration branch and re-runs the checks there. It completes only if they still pass."
        label="Review notes"
        confirmLabel="Approve and integrate"
        onConfirm={(notes) => act("approve", () => api.approveTask(project, t.ref, notes || undefined), `${t.ref} approved`)}
      />
      <NotesDialog
        open={dialog === "reopen"}
        onClose={() => setDialog(null)}
        title={`Reopen ${t.ref}`}
        description="Reopening revokes the memory this task taught, with your reason attached. Nothing is deleted."
        label="Reason"
        confirmLabel="Reopen task"
        onConfirm={(reason) => act("reopen", () => api.reopenTask(project, t.ref, reason || undefined), `${t.ref} reopened`)}
      />
      <HandoffDialog open={dialog === "handoff"} onClose={() => setDialog(null)} project={project} taskRef={t.ref} />
    </Page>
  );
}

function BackLink({ base }: { base: string }) {
  return (
    <Link to={`${base}/tasks`} className="back-link">
      <ArrowLeft size={16} aria-hidden /> Tasks
    </Link>
  );
}

function DetailSkeleton({ base }: { base: string }) {
  return (
    <Page>
      <BackLink base={base} />
      <div className="detail-head">
        <div className="detail-head-main stack">
          <Skeleton w={220} h={24} />
          <Skeleton w="55%" h={30} />
          <Skeleton w="35%" />
        </div>
      </div>
      <div className="two-col" style={{ marginTop: 24 }}>
        <div className="card"><SkeletonRows rows={5} cols={2} /></div>
        <div className="card"><SkeletonRows rows={4} cols={2} /></div>
      </div>
    </Page>
  );
}

function NotesDialog({
  open, onClose, title, description, label, confirmLabel, onConfirm,
}: {
  open: boolean; onClose: () => void; title: string; description: string; label: string; confirmLabel: string;
  onConfirm: (text: string) => Promise<void>;
}) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  return (
    <Dialog
      open={open}
      onClose={() => !busy && onClose()}
      title={title}
      description={description}
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button
            variant="primary"
            loading={busy}
            onClick={async () => {
              setBusy(true);
              try {
                await onConfirm(text.trim());
                setText("");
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
      <Field label={label} optional>
        <Textarea value={text} onChange={(e) => setText(e.target.value)} rows={3} />
      </Field>
    </Dialog>
  );
}

function HandoffDialog({ open, onClose, project, taskRef }: { open: boolean; onClose: () => void; project: string; taskRef: string }) {
  // Building a handoff has a server-side effect, so it runs only once the dialog is open.
  const handoff = useResource(open ? `handoff:${project}:${taskRef}` : null, () => api.handoff(project, taskRef), { staleMs: 0 });
  return (
    <Dialog open={open} onClose={onClose} title={`Handoff package · ${taskRef}`} description="What a different agent receives to resume this task. It never includes conversation history." width={760}>
      {handoff.error ? (
        <ErrorState error={handoff.error} onRetry={handoff.reload} compact />
      ) : !handoff.data ? (
        <SkeletonRows rows={6} cols={1} />
      ) : (
        <div className="stack">
          <CodeBlock code={handoff.data.markdown} language="markdown" title="handoff.md" maxHeight={420} wrap />
        </div>
      )}
    </Dialog>
  );
}

/* ---------------- Overview ---------------- */

function Overview({ d, project, detailKey }: { d: TaskDetail; project: string; detailKey: string }) {
  const t = d.task;
  const cp = d.checkpoint;
  const write = d.scope.filter((s) => s.mode === "WRITE");
  const read = d.scope.filter((s) => s.mode === "READ");
  const deny = d.scope.filter((s) => s.mode === "DENY");
  const [glob, setGlob] = useState("");
  const [adding, setAdding] = useState(false);
  const [picking, setPicking] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const toast = useToast();

  const addScope = async () => {
    if (!glob.trim()) return;
    setErr(null);
    try {
      await api.addTaskScope(project, t.ref, glob.trim());
      setGlob("");
      setAdding(false);
      invalidate(detailKey);
      invalidate(`p:${project}:graph`);
    } catch (e) {
      setErr(errorText(e));
    }
  };

  return (
    <div className="two-col">
      <div className="stack-lg">
        <Card title="Objective" icon={Target}>
          {t.objective && t.objective !== t.title ? <Markdown text={t.objective} /> : <p className="muted">No objective beyond the title.</p>}
        </Card>

        <OutputCard detail={d} />

        {d.review && (
          <Card title="Review" icon={ClipboardCheck}>
            <div className="stack">
              <div className="row-wrap">
                <RiskBadge risk={d.review.risk_tier} />
                {d.review.required_human ? <Chip tone="violet">Human approval required</Chip> : <Chip tone="success">Auto-approvable</Chip>}
                {d.review.approved_at && (
                  <Chip tone="success" icon={CheckCheck}>
                    Approved by {d.review.approved_by ?? "someone"} {relativeTime(d.review.approved_at)}
                  </Chip>
                )}
              </div>
              {d.review.notes ? <p className="review-notes">{d.review.notes}</p> : <p className="muted">No notes.</p>}
            </div>
          </Card>
        )}

        <Card title="Checkpoint" icon={SaveIcon} actions={cp ? <span className="muted">{relativeTime(cp.created_at)}</span> : null}>
          {!cp ? (
            <EmptyState icon={SaveIcon} title="No checkpoint yet" compact>
              A checkpoint is folded from the run's event log whenever a run ends, so the next agent can resume.
            </EmptyState>
          ) : (
            <div className="stack">
              {cp.phase && <Chip tone="info">Phase: {cp.phase}</Chip>}
              {cp.summary && <p>{cp.summary}</p>}
              <div className="checklist-grid">
                <CheckList title="Done" items={cp.done} tone="success" />
                <CheckList title="Not done" items={cp.undone} tone="neutral" />
              </div>
              {cp.blockers.length > 0 && <CheckList title="Blockers" items={cp.blockers} tone="danger" />}
              {cp.files_changed.length > 0 && (
                <div>
                  <div className="mini-title">Files changed</div>
                  <div className="row-wrap">
                    {cp.files_changed.map((f) => <Chip key={f} mono tone="plain">{f}</Chip>)}
                  </div>
                </div>
              )}
            </div>
          )}
        </Card>

        <Card title="Decisions" icon={Lightbulb}>
          {d.decisions.length === 0 ? (
            <p className="muted">No decisions recorded. Agents record why they chose an approach with <Code>pegasus task decide</Code>; verified decisions become project memory.</p>
          ) : (
            <ul className="decision-list">
              {d.decisions.map((x) => (
                <li key={x.id}>
                  <div className="cell-title">{x.statement}</div>
                  {x.rationale && <div className="cell-sub">{x.rationale}</div>}
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>

      <div className="stack-lg">
        <Card
          title="Write scope"
          icon={FolderTree}
          actions={!adding ? <Button size="sm" variant="ghost" icon={Plus} onClick={() => setAdding(true)}>Add</Button> : null}
        >
          <div className="stack">
            {write.length ? (
              <div className="row-wrap">{write.map((s) => <Chip key={s.id} mono tone="plain">{s.path_glob}</Chip>)}</div>
            ) : (
              <p className="muted">Nothing. Every write this task attempts is refused.</p>
            )}
            {adding && (
              <form className="inline-form" onSubmit={(e) => { e.preventDefault(); void addScope(); }}>
                <Input mono autoFocus value={glob} onChange={(e) => setGlob(e.target.value)} placeholder="src/export/**" aria-label="Glob to allow" />
                <Button type="submit" variant="primary" size="sm">Allow</Button>
                <IconButton icon={X} label="Cancel" size="sm" onClick={() => { setAdding(false); setErr(null); }} />
              </form>
            )}
            {err && <div className="field-error">{err}</div>}
            {read.length > 0 && (
              <div>
                <div className="mini-title">Read</div>
                <div className="row-wrap">{read.map((s) => <Chip key={s.id} mono tone="plain">{s.path_glob}</Chip>)}</div>
              </div>
            )}
            {deny.length > 0 && (
              <div>
                <div className="mini-title">Denied</div>
                <div className="row-wrap">{deny.map((s) => <Chip key={s.id} mono tone="danger">{s.path_glob}</Chip>)}</div>
              </div>
            )}
            <p className="field-help">Scope can be widened, never narrowed here: the original prediction is kept as evidence of how the work was decomposed.</p>
          </div>
        </Card>

        <Card title="Context" icon={FileSymlink} actions={<Button size="sm" variant="ghost" icon={FolderPlus} onClick={() => setPicking(true)}>Attach</Button>}>
          {d.context.length === 0 ? (
            <p className="muted">Nothing attached. Attached files are handed to the agent; they do not grant a write.</p>
          ) : (
            <ul className="context-list">
              {d.context.map((c) => (
                <li key={c.path}>
                  <span className="mono truncate grow" title={c.path}>{c.display ?? c.path}</span>
                  {c.exists === false && <Chip tone="warn">missing</Chip>}
                  <IconButton
                    icon={X}
                    size="sm"
                    label={`Detach ${c.path}`}
                    onClick={async () => {
                      try {
                        await api.removeTaskContext(project, t.ref, c.path);
                        invalidate(detailKey);
                      } catch (e) {
                        toast.error("Couldn't detach", e);
                      }
                    }}
                  />
                </li>
              ))}
            </ul>
          )}
        </Card>

        <Card title="Relations" icon={Network}>
          {!d.depends_on.length && !d.unblocks.length && !d.conflicts_with.length ? (
            <p className="muted">No dependencies or file conflicts.</p>
          ) : (
            <div className="stack">
              <Relation title="Depends on" project={project} tasks={d.depends_on} />
              <Relation title="Unblocks" project={project} tasks={d.unblocks} />
              <Relation title="Conflicts with" project={project} tasks={d.conflicts_with} danger />
            </div>
          )}
        </Card>

        <Card title="Budget" icon={Gauge}>
          <KeyValues
            items={[
              ["Tokens per run", t.max_tokens ? num(t.max_tokens) : <span className="muted">Default</span>],
              ["Wall clock", t.max_wall_seconds ? duration(t.max_wall_seconds) : <span className="muted">Default</span>],
              ["Cost", t.max_cost !== null ? money(t.max_cost) : <span className="muted">Default</span>],
              ["Retries", t.max_retries],
              ["Spent so far", `${compact(d.runs.reduce((s, r) => s + r.input_tokens + r.output_tokens, 0))} tokens · ${money(d.runs.reduce((s, r) => s + r.cost, 0))}`],
            ]}
          />
        </Card>

        <Card title="Workspace" icon={HardDrive}>
          <KeyValues
            items={[
              ["Branch", t.branch ? <Code>{t.branch}</Code> : <span className="muted">Not created yet</span>],
              ["Base commit", t.base_commit ? <Code>{shortSha(t.base_commit)}</Code> : <span className="muted">—</span>],
              ...(d.workspace
                ? ([
                    [
                      "Worktree",
                      <span className="row">
                        <Code title={d.workspace.path}>{d.workspace.path}</Code>
                        <OpenInMenu target={{ project, ref: t.ref }} label="Open this worktree in…" />
                      </span>,
                    ],
                    ["State", d.workspace.state.toLowerCase().replace("_", " ")],
                    ["Disk", bytes(d.workspace.disk_bytes)],
                  ] as [string, React.ReactNode][])
                : []),
              ["Created", <span title={absoluteTime(t.created_at)}>{relativeTime(t.created_at)}</span>],
            ]}
          />
        </Card>
      </div>
      <PathPicker
        project={project}
        open={picking}
        onClose={() => setPicking(false)}
        already={d.context.map((c) => c.path)}
        onPick={async (paths) => {
          try {
            await api.addTaskContext(project, t.ref, paths);
            invalidate(detailKey);
          } catch (e) {
            toast.error("Couldn't attach", e);
            throw e;
          }
        }}
      />
    </div>
  );
}

/** The agent's final answer. For a report or review task this is the deliverable. */
function OutputCard({ detail }: { detail: TaskDetail }) {
  const out = detail.output;
  const latestAttempt = detail.runs.reduce((max, r) => Math.max(max, r.attempt), 0);
  return (
    <Card
      title="Output"
      icon={FileText}
      actions={
        out ? (
          <div className="row-wrap">
            <span className="muted">
              Attempt #{out.attempt}
              {out.agent ? ` · ${out.agent}` : ""}
              {out.ended_at ? ` · ${relativeTime(out.ended_at)}` : ""}
            </span>
            <IconButton icon={Copy} label="Copy output" onClick={() => navigator.clipboard?.writeText(out.markdown)} />
          </div>
        ) : null
      }
    >
      {!out ? (
        <EmptyState icon={FileText} title="No output yet" compact>
          {detail.runs.length === 0
            ? "The agent's final answer appears here once a run finishes."
            : "No attempt has finished with a final answer. A run that stops early records none."}
        </EmptyState>
      ) : (
        <div className="stack">
          {out.attempt < latestAttempt && (
            <p className="muted">From attempt #{out.attempt}; later attempts finished without a final answer.</p>
          )}
          <Markdown text={out.markdown} />
        </div>
      )}
    </Card>
  );
}

function CheckList({ title, items, tone }: { title: string; items: string[]; tone: "success" | "neutral" | "danger" }) {
  return (
    <div>
      <div className="mini-title">{title}</div>
      {items.length === 0 ? (
        <p className="muted">—</p>
      ) : (
        <ul className={`check-list check-${tone}`}>
          {items.map((i, n) => <li key={n}>{i}</li>)}
        </ul>
      )}
    </div>
  );
}

function Relation({ title, project, tasks, danger }: { title: string; project: string; tasks: TaskDetail["depends_on"]; danger?: boolean }) {
  if (!tasks.length) return null;
  return (
    <div>
      <div className={`mini-title${danger ? " danger-text" : ""}`}>{title}</div>
      <div className="stack relation-list">
        {tasks.map((x) => <TaskLink key={x.id} project={project} task={x} />)}
      </div>
    </div>
  );
}

/* ---------------- Activity ---------------- */

function Feed({ project, taskRef, adoptedFrom }: { project: string; taskRef: string; adoptedFrom?: string | null }) {
  const feed = useResource(`p:${project}:feed:${taskRef}`, () => api.feed(project, taskRef));
  if (feed.error) return <div className="card"><ErrorState error={feed.error} onRetry={feed.reload} /></div>;
  if (!feed.data) return <div className="card"><SkeletonRows rows={6} cols={2} /></div>;
  if (!feed.data.items.length) {
    return (
      <div className="card">
        {adoptedFrom ? (
          <EmptyState icon={Activity} title="No agent has run this task">
            Its change was adopted from conversation {adoptedFrom}. The Changes and Checks tabs show what it holds and how it
            was judged; events appear here if an agent is later handed the task.
          </EmptyState>
        ) : (
          <EmptyState icon={Activity} title="No runs yet">This task hasn't been run. Events appear here as its agent works.</EmptyState>
        )}
      </div>
    );
  }
  const attempts = new Map<number, typeof feed.data.items>();
  for (const i of feed.data.items) attempts.set(i.attempt, [...(attempts.get(i.attempt) ?? []), i]);
  return (
    <div className="stack-lg">
      {[...attempts.entries()].reverse().map(([attempt, items]) => (
        <Card key={attempt} padded={false} title={`Attempt ${attempt}`} icon={History} actions={<span className="muted">{items[0].agent ?? "unknown agent"}</span>}>
          <Timeline>
            {items.map((i) => <TimelineEvent key={`${i.run_id}-${i.seq}`} kind={i.kind} payload={i.payload} ts={i.ts} />)}
          </Timeline>
        </Card>
      ))}
    </div>
  );
}

/* ---------------- Changes ---------------- */

function Changes({ project, taskRef }: { project: string; taskRef: string }) {
  const diff = useResource(`p:${project}:diff:${taskRef}`, () => api.taskDiff(project, taskRef));
  if (diff.error) return <div className="card"><ErrorState error={diff.error} onRetry={diff.reload} /></div>;
  if (!diff.data) return <div className="card"><SkeletonRows rows={6} cols={2} /></div>;
  const x = diff.data;
  const out = x.files.filter((f) => f.in_scope === false).length;
  return (
    <div className="stack-lg">
      {x.available && x.files.length > 0 && (
        <div className="diff-summary">
          <span><strong className="tabular">{x.files.length}</strong> files</span>
          <span className="diff-plus tabular">+{x.insertions}</span>
          <span className="diff-minus tabular">−{x.deletions}</span>
          {x.base && <span className="muted">from <Code>{shortSha(x.base)}</Code> to <Code>{shortSha(x.head)}</Code></span>}
          {out > 0 && <Chip tone="danger" icon={ShieldX}>{pluralize(out, "file")} outside write scope</Chip>}
        </div>
      )}
      <DiffView diff={x} emptyTitle="No committed changes" />
    </div>
  );
}

/* ---------------- Checks ---------------- */

const VKIND: Record<string, string> = { TASK: "In the task's worktree", INTEGRATION: "On the integration branch", BASELINE: "Baseline" };

function Checks({ verifications }: { verifications: Verification[] }) {
  if (!verifications.length) {
    return (
      <div className="card">
        <EmptyState icon={FlaskConical} title="Not verified yet">
          After a run, the project's allowlisted checks run and are compared with the baseline. Only newly failing checks count against the task.
        </EmptyState>
      </div>
    );
  }
  return (
    <div className="stack-lg">
      {[...verifications].reverse().map((v) => (
        <Card
          key={v.id}
          title={VKIND[v.kind] ?? v.kind}
          icon={FlaskConical}
          actions={
            v.passed === null ? <Chip>No result</Chip> : v.passed ? <Chip tone="success">Passed</Chip> : <Chip tone="danger">Failed</Chip>
          }
        >
          <div className="row-wrap muted verif-meta">
            {v.commit_sha && <span>Commit <Code>{shortSha(v.commit_sha)}</Code></span>}
            {v.duration_seconds !== null && <span>· {duration(v.duration_seconds)}</span>}
            <span title={absoluteTime(v.created_at)}>· {relativeTime(v.created_at)}</span>
          </div>
          <div className="verif-grid">
            <TestList title="Newly failing" items={v.newly_failing} tone="danger" hint="These were passing at the baseline; they count against the task." />
            <TestList title="Flaky" items={v.flaky} tone="warn" hint="Failed, then passed unchanged on retry." />
            <TestList title="Still failing" items={v.still_failing} tone="neutral" hint="Already failing at the baseline; not this task's fault." />
            <TestList title="Newly passing" items={v.newly_passing} tone="success" hint="Fixed incidentally." />
          </div>
        </Card>
      ))}
    </div>
  );
}

function TestList({ title, items, tone, hint }: { title: string; items: string[]; tone: string; hint: string }) {
  return (
    <div className={`test-list test-${tone}`}>
      <div className="test-list-head">
        <span className="test-list-count tabular">{items.length}</span>
        <span>{title}</span>
      </div>
      <div className="field-help">{hint}</div>
      {items.length > 0 && (
        <ul>
          {items.map((i) => <li key={i} className="mono">{i}</li>)}
        </ul>
      )}
    </div>
  );
}

/* ---------------- Runs ---------------- */

function Runs({ runs }: { runs: Run[] }) {
  if (!runs.length) {
    return <div className="card"><EmptyState icon={History} title="No runs yet">Each attempt by an agent is a run; a task can have many.</EmptyState></div>;
  }
  return (
    <DataTable<Run>
      rows={[...runs].reverse()}
      rowKey={(r) => r.id}
      columns={[
        { key: "attempt", header: "Attempt", width: 100, primary: true, render: (r) => <span className="cell-title">#{r.attempt}{r.resumed_from ? <span className="cell-sub"> resumed</span> : null}</span> },
        { key: "agent", header: "Agent", render: (r) => r.agent ?? "—" },
        {
          key: "exit",
          header: "Outcome",
          render: (r) =>
            r.exit_class ? (
              <div>
                <Chip tone={EXIT_META[r.exit_class]?.tone ?? "neutral"}>{EXIT_META[r.exit_class]?.label ?? r.exit_class}</Chip>
                {r.exit_detail && <div className="cell-sub truncate" title={r.exit_detail} style={{ maxWidth: 320 }}>{r.exit_detail}</div>}
              </div>
            ) : (
              <Chip tone="accent">{r.state.toLowerCase()}</Chip>
            ),
        },
        { key: "started", header: "Started", hideBelow: "md", render: (r) => <span className="muted" title={absoluteTime(r.started_at)}>{relativeTime(r.started_at)}</span> },
        {
          key: "dur",
          header: "Duration",
          hideBelow: "lg",
          render: (r) => (r.ended_at ? duration((Date.parse(r.ended_at) - Date.parse(r.started_at)) / 1000) : <span className="muted">running</span>),
        },
        { key: "tokens", header: "Tokens", align: "right", render: (r) => <span className="tabular">{compact(r.input_tokens + r.output_tokens)}</span> },
        { key: "cost", header: "Cost", align: "right", render: (r) => <span className="tabular">{money(r.cost)}</span> },
      ]}
    />
  );
}

/* ---------------- Denials ---------------- */

function Denials({ d }: { d: TaskDetail }) {
  if (!d.denials.length) {
    return (
      <div className="card">
        <EmptyState icon={ShieldX} title="No scope denials">
          The latest run stayed inside its write scope. A denial here is the signal that the task was decomposed wrongly.
        </EmptyState>
      </div>
    );
  }
  return (
    <DataTable
      rows={d.denials}
      rowKey={(x) => `${x.run_id}-${x.ts}-${x.path}`}
      columns={[
        { key: "path", header: "Path", primary: true, render: (x) => <span className="mono">{x.path}</span> },
        { key: "intent", header: "Intent", width: 100, render: (x) => <Chip>{x.intent.toLowerCase()}</Chip> },
        { key: "reason", header: "Reason", render: (x) => <span className="muted">{x.reason}</span> },
        { key: "ts", header: "When", width: 120, hideBelow: "md", render: (x) => <span className="muted" title={absoluteTime(x.ts)}>{relativeTime(x.ts)}</span> },
      ]}
    />
  );
}

/* ---------------- Prompt ---------------- */

function PromptTab({ project, taskRef }: { project: string; taskRef: string }) {
  const prompt = useResource(`p:${project}:prompt:${taskRef}`, () => api.prompt(project, taskRef));
  if (prompt.error) return <div className="card"><ErrorState error={prompt.error} onRetry={prompt.reload} /></div>;
  if (!prompt.data) return <div className="card"><SkeletonRows rows={8} cols={1} /></div>;
  const x = prompt.data;
  return (
    <div className="stack-lg">
      <div className="row-wrap">
        {x.resumes_from_checkpoint ? <Chip tone="info">Resumes from checkpoint</Chip> : <Chip>Fresh start</Chip>}
        {x.provisioned ? <Chip tone="success">Workspace provisioned</Chip> : <Chip tone="warn">Workspace not provisioned yet</Chip>}
        {x.objective_is_title && <Chip tone="warn">Objective is just the title</Chip>}
      </div>
      {x.note && <Banner tone="info" icon={ListChecks}>{x.note}</Banner>}
      <CodeBlock code={x.instructions} language="markdown" title="What the agent is told" wrap maxHeight={640} />
    </div>
  );
}
