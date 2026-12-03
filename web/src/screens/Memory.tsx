import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import type { LucideIcon } from "lucide-react";
import {
  Brain, Check, Trash2, Lightbulb, Lock, TriangleAlert, Ruler, Landmark, GitCommitHorizontal, FileCode2, ListChecks,
  ChevronDown, ChevronRight, Scale, Ban, Sparkles,
} from "lucide-react";
import { Page } from "../components/ui/Page";
import { PageHeader } from "../components/ui/Layout";
import { Button } from "../components/ui/Button";
import { Chip } from "../components/ui/Badge";
import { EmptyState, ErrorState, Meter, SkeletonCards } from "../components/ui/Feedback";
import { SearchInput, Tabs } from "../components/ui/Form";
import { ConfirmDialog } from "../components/ui/Dialog";
import { Code } from "../components/ui/CodeBlock";
import { taskHref } from "../components/domain/TaskBits";
import { useToast } from "../components/ui/Toast";
import { useProject } from "../shell/ProjectContext";
import { api } from "../api/client";
import { invalidate, useResource } from "../api/resource";
import { absoluteTime, relativeTime, shortSha } from "../lib/format";
import type { Memory as MemoryRow, MemoryKind } from "../api/types";

const KIND: Record<MemoryKind, { icon: LucideIcon; label: string; tone: "violet" | "danger" | "warn" | "info" | "neutral" }> = {
  DECISION: { icon: Lightbulb, label: "Decision", tone: "violet" },
  CONSTRAINT: { icon: Lock, label: "Constraint", tone: "danger" },
  GOTCHA: { icon: TriangleAlert, label: "Gotcha", tone: "warn" },
  CONVENTION: { icon: Ruler, label: "Convention", tone: "info" },
  ARCHITECTURE: { icon: Landmark, label: "Architecture", tone: "neutral" },
};

type TabKey = "live" | "proposals" | "revoked" | "conflicts";

function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = window.setTimeout(() => setV(value), ms);
    return () => window.clearTimeout(t);
  }, [value, ms]);
  return v;
}

export default function Memory() {
  const { project } = useProject();
  const [q, setQ] = useState("");
  const query = useDebounced(q.trim(), 300);
  const memory = useResource(`p:${project}:memory:${query}`, () => api.memory(project, query || undefined));
  const tasks = useResource(`p:${project}:tasks:all`, () => api.tasks(project));
  const [tab, setTab] = useState<TabKey>("live");
  const [discarding, setDiscarding] = useState<MemoryRow | null>(null);
  const toast = useToast();
  const refById = useMemo(() => new Map((tasks.data ?? []).map((t) => [t.id, t.ref])), [tasks.data]);

  const m = memory.data;
  const live = m?.entries.filter((e) => !e.invalidated_at && e.confirmed_at) ?? [];
  const revoked = m?.entries.filter((e) => e.invalidated_at) ?? [];
  const proposals = m?.proposals ?? [];
  const conflicts = m?.conflicts ?? [];

  const confirm = async (e: MemoryRow) => {
    try {
      await api.confirmMemory(project, e.id);
      toast.success("Confirmed", "It will now be offered to agents and chats when relevant.");
      invalidate(`p:${project}:memory`);
    } catch (err) {
      toast.error("Couldn't confirm", err);
    }
  };

  const list = tab === "live" ? live : tab === "proposals" ? proposals : tab === "revoked" ? revoked : [];

  return (
    <Page narrow>
      <PageHeader
        icon={Brain}
        title="Memory"
        description="What the project has learned that the code can't tell you: decisions, constraints and gotchas. The current code always outranks a note."
      />
      <div className="toolbar">
        <SearchInput value={q} onChange={setQ} placeholder="Search statements and details" />
      </div>
      <div className="detail-tabs">
        <Tabs
          value={tab}
          onChange={setTab}
          options={[
            { value: "live", label: "Live", count: live.length },
            { value: "proposals", label: "Proposals", count: proposals.length, tone: "danger" },
            { value: "revoked", label: "Revoked", count: revoked.length },
            { value: "conflicts", label: "Conflicts", count: conflicts.length, tone: "danger" },
          ]}
        />
      </div>

      {tab === "proposals" && proposals.length > 0 && (
        <p className="muted tab-intro">
          Suggested by a chat and not yet believed by anyone. A proposal never reaches a prompt until someone confirms it.
        </p>
      )}

      {memory.error ? (
        <div className="card"><ErrorState error={memory.error} onRetry={memory.reload} /></div>
      ) : !m ? (
        <SkeletonCards count={3} height={110} />
      ) : tab === "conflicts" ? (
        conflicts.length === 0 ? (
          <div className="card">
            <EmptyState icon={Scale} title="No contradictions" compact>
              When two live entries disagree they're linked and shown here side by side. Pegasus never guesses which is right.
            </EmptyState>
          </div>
        ) : (
          <div className="stack-lg">
            {conflicts.map((c, i) => (
              <div className="conflict-pair" key={i}>
                <MemoryCard e={c.left} refById={refById} project={project} />
                <span className="conflict-vs" aria-hidden>vs</span>
                <MemoryCard e={c.right} refById={refById} project={project} />
              </div>
            ))}
          </div>
        )
      ) : list.length === 0 ? (
        <div className="card">
          <EmptyState
            icon={tab === "revoked" ? Ban : tab === "proposals" ? Sparkles : Brain}
            title={query ? "Nothing matches" : tab === "live" ? "Nothing learned yet" : tab === "proposals" ? "No proposals" : "Nothing revoked"}
            compact
          >
            {query
              ? "Try different words; search covers statements and details."
              : tab === "live"
                ? "Decisions recorded by agents become memory once their task completes and its checks pass. You can also add entries with pegasus memory add."
                : tab === "proposals"
                  ? "When a chat suggests something worth remembering, it waits here for you."
                  : "Reopening a task revokes what it taught, with the reason kept."}
          </EmptyState>
        </div>
      ) : (
        <div className="stack">
          {list.map((e) => (
            <MemoryCard
              key={e.id}
              e={e}
              refById={refById}
              project={project}
              actions={
                tab === "proposals" ? (
                  <>
                    <Button size="sm" variant="ghost" icon={Trash2} onClick={() => setDiscarding(e)}>Discard</Button>
                    <Button size="sm" variant="primary" icon={Check} onClick={() => confirm(e)}>Confirm</Button>
                  </>
                ) : null
              }
            />
          ))}
        </div>
      )}

      <ConfirmDialog
        open={!!discarding}
        onClose={() => setDiscarding(null)}
        danger
        title="Discard this proposal?"
        confirmLabel="Discard"
        onConfirm={async () => {
          if (!discarding) return;
          try {
            await api.discardMemory(project, discarding.id);
            toast.success("Proposal discarded");
            invalidate(`p:${project}:memory`);
          } catch (err) {
            toast.error("Couldn't discard", err);
          }
        }}
      >
        Nobody confirmed it, so there's nothing to keep a record of. Confirmed memory is only ever revoked, never deleted.
      </ConfirmDialog>
    </Page>
  );
}

function MemoryCard({
  e,
  refById,
  project,
  actions,
}: {
  e: MemoryRow;
  refById: Map<number, string>;
  project: string;
  actions?: React.ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const k = KIND[e.kind] ?? KIND.ARCHITECTURE;
  const sourceRef = e.source_task_id ? refById.get(e.source_task_id) : undefined;
  return (
    <article className={`card mem${e.invalidated_at ? " is-revoked" : ""}`}>
      <div className="mem-head">
        <span className={`mem-icon mem-${k.tone}`}>
          <k.icon size={16} strokeWidth={1.7} aria-hidden />
        </span>
        <div className="grow">
          <div className="row-wrap mem-meta">
            <span className="mem-kind">{k.label}</span>
            <span className="faint">·</span>
            <span className="muted" title={absoluteTime(e.created_at)}>{relativeTime(e.created_at)}</span>
            {e.confirmed_by && <span className="muted">· confirmed by {e.confirmed_by}</span>}
            {!e.confirmed_at && e.proposed_by && <span className="muted">· proposed by {e.proposed_by}</span>}
          </div>
          <p className="mem-statement">{e.statement}</p>
          {e.detail && <p className="mem-detail">{e.detail}</p>}
          {e.invalidated_at && (
            <p className="mem-revoked">
              <Ban size={13} aria-hidden /> Revoked {relativeTime(e.invalidated_at)}
              {e.invalidated_reason ? `: ${e.invalidated_reason}` : ""}
            </p>
          )}
        </div>
        <div className="mem-confidence" title={`Confidence ${Math.round(e.confidence * 100)}%`}>
          <span className="tabular">{Math.round(e.confidence * 100)}%</span>
          <Meter value={e.confidence * 100} max={100} tone="accent" label="Confidence" />
        </div>
      </div>
      <div className="mem-foot">
        <button type="button" className="disclosure" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
          {open ? <ChevronDown size={15} /> : <ChevronRight size={15} />} Provenance
        </button>
        <span className="spacer" />
        {actions}
      </div>
      {open && (
        <div className="mem-prov">
          <div className="row-wrap">
            <ListChecks size={14} aria-hidden className="faint" />
            {sourceRef ? <Link to={taskHref(project, sourceRef)} className="mono link-mono">{sourceRef}</Link> : <span className="muted">No source task (added by a person or a chat)</span>}
            {e.source_run_id && <span className="muted">· run {e.source_run_id}</span>}
          </div>
          {e.source_commit && (
            <div className="row-wrap">
              <GitCommitHorizontal size={14} aria-hidden className="faint" /> <Code title={e.source_commit}>{shortSha(e.source_commit)}</Code>
            </div>
          )}
          {e.source_paths.length > 0 && (
            <div className="row-wrap">
              <FileCode2 size={14} aria-hidden className="faint" />
              {e.source_paths.map((p) => <Chip key={p} mono tone="plain">{p}</Chip>)}
            </div>
          )}
        </div>
      )}
    </article>
  );
}
