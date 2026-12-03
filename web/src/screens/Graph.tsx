import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Network, TriangleAlert, Minus, Plus, Maximize2 } from "lucide-react";
import { Page } from "../components/ui/Page";
import { PageHeader } from "../components/ui/Layout";
import { Banner, EmptyState, ErrorState, Skeleton } from "../components/ui/Feedback";
import { Toggle } from "../components/ui/Form";
import { IconButton } from "../components/ui/Button";
import { taskHref } from "../components/domain/TaskBits";
import { useProject } from "../shell/ProjectContext";
import { api } from "../api/client";
import { useResource } from "../api/resource";
import { STATE_META } from "../lib/states";
import type { GraphView, TaskState } from "../api/types";

const NODE_W = 232;
const NODE_H = 68;
const COL_GAP = 96;
const ROW_GAP = 22;
const PAD = 24;

const TONE_VAR: Record<string, string> = {
  neutral: "var(--text-faint)",
  info: "var(--info)",
  accent: "var(--accent)",
  success: "var(--success)",
  warn: "var(--warn-border)",
  danger: "var(--danger)",
  violet: "var(--violet)",
};

const DONE: TaskState[] = ["COMPLETED", "CANCELLED", "SUPERSEDED"];

/**
 * Prerequisites on the left, dependents to the right. A layer is one more than
 * the deepest prerequisite, so every dependency arrow points rightwards.
 */
function layout(g: GraphView, hideDone: boolean) {
  const nodes = g.nodes.filter((n) => !hideDone || !DONE.includes(n.state));
  const keep = new Set(nodes.map((n) => n.ref));
  const edges = g.edges.filter((e) => keep.has(e.from) && keep.has(e.to));
  const prereqs = new Map<string, string[]>();
  for (const e of edges) if (e.kind === "DEPENDS_ON") prereqs.set(e.from, [...(prereqs.get(e.from) ?? []), e.to]);
  const layer = new Map<string, number>();
  const visiting = new Set<string>();
  const depth = (ref: string): number => {
    if (layer.has(ref)) return layer.get(ref)!;
    if (visiting.has(ref)) return 0; // cycle: the banner explains it
    visiting.add(ref);
    const d = Math.max(-1, ...(prereqs.get(ref) ?? []).map(depth)) + 1;
    visiting.delete(ref);
    layer.set(ref, d);
    return d;
  };
  nodes.forEach((n) => depth(n.ref));
  // Connected tasks first, so the structure sits together at the top.
  const linked = new Set(edges.flatMap((e) => [e.from, e.to]));
  const ordered = [...nodes].sort((x, y) => Number(linked.has(y.ref)) - Number(linked.has(x.ref)));
  const cols: string[][] = [];
  for (const n of ordered) {
    const l = layer.get(n.ref) ?? 0;
    (cols[l] ??= []).push(n.ref);
  }
  const pos = new Map<string, { x: number; y: number }>();
  cols.forEach((col, ci) =>
    col.forEach((ref, ri) => pos.set(ref, { x: PAD + ci * (NODE_W + COL_GAP), y: PAD + ri * (NODE_H + ROW_GAP) })),
  );
  const width = PAD * 2 + Math.max(1, cols.length) * NODE_W + Math.max(0, cols.length - 1) * COL_GAP;
  const height = PAD * 2 + Math.max(1, ...cols.map((c) => c.length)) * (NODE_H + ROW_GAP) - ROW_GAP;
  return { nodes, edges, pos, width, height };
}

export default function Graph() {
  const { project } = useProject();
  const graph = useResource(`p:${project}:graph`, () => api.graph(project));
  const [hideDone, setHideDone] = useState(false);
  const [zoom, setZoom] = useState(1);
  const [hover, setHover] = useState<string | null>(null);
  const navigate = useNavigate();
  const L = useMemo(() => (graph.data ? layout(graph.data, hideDone) : null), [graph.data, hideDone]);
  const cycle = new Set(graph.data?.cycle ?? []);

  return (
    <Page wide>
      <PageHeader
        icon={Network}
        title="Graph"
        description="Dependencies and predicted file conflicts as one structure. Conflicting tasks never run at the same time."
        actions={
          <div className="row">
            <Toggle checked={hideDone} onChange={setHideDone} label="Hide finished" />
          </div>
        }
      />
      {graph.data?.cycle && (
        <Banner tone="danger" icon={TriangleAlert}>
          <strong>Dependency cycle:</strong> <span className="mono">{graph.data.cycle.join(" → ")}</span>. Remove one of these edges; none of these tasks can
          start until then.
        </Banner>
      )}
      <div className="graph-legend">
        <span><i className="lg-line" /> depends on</span>
        <span><i className="lg-line lg-conflict" /> file conflict</span>
        <span><i className="lg-line lg-other" /> spawned / supersedes / reopens</span>
        <span className="spacer" />
        <IconButton icon={Minus} label="Zoom out" size="sm" onClick={() => setZoom((z) => Math.max(0.5, z - 0.1))} />
        <span className="tabular muted zoom-val">{Math.round(zoom * 100)}%</span>
        <IconButton icon={Plus} label="Zoom in" size="sm" onClick={() => setZoom((z) => Math.min(1.6, z + 0.1))} />
        <IconButton icon={Maximize2} label="Reset zoom" size="sm" onClick={() => setZoom(1)} />
      </div>
      <div className="graph-canvas">
        {graph.error ? (
          <ErrorState error={graph.error} onRetry={graph.reload} />
        ) : !L ? (
          <div className="graph-skel">
            {Array.from({ length: 6 }).map((_, i) => <Skeleton key={i} w={NODE_W} h={NODE_H} r={10} />)}
          </div>
        ) : L.nodes.length === 0 ? (
          <EmptyState icon={Network} title={hideDone ? "Everything here is finished" : "No tasks yet"}>
            Tasks and the edges between them appear here as work is planned.
          </EmptyState>
        ) : (
          <svg
            width={L.width * zoom}
            height={L.height * zoom}
            viewBox={`0 0 ${L.width} ${L.height}`}
            role="img"
            aria-label={`Task graph with ${L.nodes.length} tasks and ${L.edges.length} edges`}
          >
            <defs>
              <marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                <path d="M0,0 L10,5 L0,10 z" fill="var(--border-strong)" />
              </marker>
              <marker id="arrow-hot" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                <path d="M0,0 L10,5 L0,10 z" fill="var(--accent)" />
              </marker>
            </defs>
            {L.edges.map((e, i) => {
              const a = L.pos.get(e.to)!; // prerequisite / target
              const b = L.pos.get(e.from)!;
              if (!a || !b) return null;
              const hot = hover === e.from || hover === e.to;
              if (e.kind === "CONFLICTS_WITH") {
                // Same column: loop out past the right edge so the curve isn't hidden under the nodes.
                const sameCol = Math.abs(a.x - b.x) < 1;
                const y1 = a.y + NODE_H / 2, y2 = b.y + NODE_H / 2;
                const d = sameCol
                  ? `M${a.x + NODE_W},${y1} C${a.x + NODE_W + 44},${y1} ${b.x + NODE_W + 44},${y2} ${b.x + NODE_W},${y2}`
                  : `M${a.x + NODE_W / 2},${y1} Q${(a.x + b.x + NODE_W) / 2},${Math.min(y1, y2) - 40} ${b.x + NODE_W / 2},${y2}`;
                return (
                  <path key={i} d={d} fill="none" stroke="var(--danger)" strokeWidth={hot ? 2 : 1.4}
                    strokeDasharray="5 5" opacity={hot ? 1 : 0.55}>
                    <title>{`${e.from} and ${e.to} predict writes to the same files${e.reason ? `: ${e.reason}` : ""}`}</title>
                  </path>
                );
              }
              const x1 = a.x + NODE_W, y1 = a.y + NODE_H / 2, x2 = b.x, y2 = b.y + NODE_H / 2;
              const inCycle = cycle.has(e.from) && cycle.has(e.to);
              const dx = Math.max(40, (x2 - x1) / 2);
              return (
                <path key={i} d={`M${x1},${y1} C${x1 + dx},${y1} ${x2 - dx},${y2} ${x2 - 2},${y2}`} fill="none"
                  stroke={inCycle ? "var(--danger)" : hot ? "var(--accent)" : e.kind === "DEPENDS_ON" ? "var(--border-strong)" : "var(--info)"}
                  strokeWidth={hot || inCycle ? 2 : 1.4} strokeDasharray={e.kind === "DEPENDS_ON" ? undefined : "2 4"}
                  markerEnd={hot ? "url(#arrow-hot)" : "url(#arrow)"}>
                  <title>{`${e.from} ${e.kind.toLowerCase().replace("_", " ")} ${e.to}${e.reason ? `: ${e.reason}` : ""}`}</title>
                </path>
              );
            })}
            {L.nodes.map((n) => {
              const p = L.pos.get(n.ref)!;
              const meta = STATE_META[n.state];
              const color = TONE_VAR[meta?.tone ?? "neutral"];
              return (
                <g
                  key={n.ref}
                  transform={`translate(${p.x},${p.y})`}
                  className={`gnode${hover === n.ref ? " is-hot" : ""}${cycle.has(n.ref) ? " in-cycle" : ""}`}
                  onMouseEnter={() => setHover(n.ref)}
                  onMouseLeave={() => setHover(null)}
                  onClick={() => navigate(taskHref(project, n.ref))}
                  onKeyDown={(e) => e.key === "Enter" && navigate(taskHref(project, n.ref))}
                  tabIndex={0}
                  role="link"
                  aria-label={`${n.ref} ${n.title}, ${meta?.label ?? n.state}`}
                >
                  <rect width={NODE_W} height={NODE_H} rx={10} className="gnode-box" />
                  <rect width={4} height={NODE_H - 16} x={0} y={8} rx={2} fill={color} />
                  <text x={16} y={24} className="gnode-ref">{n.ref}</text>
                  <circle cx={NODE_W - 16} cy={20} r={4.5} fill={color} />
                  <text x={NODE_W - 26} y={24} textAnchor="end" className="gnode-state">{meta?.label ?? n.state}</text>
                  <text x={16} y={48} className="gnode-title">{n.title.length > 30 ? `${n.title.slice(0, 29)}…` : n.title}</text>
                  <title>{n.title}</title>
                </g>
              );
            })}
          </svg>
        )}
      </div>
    </Page>
  );
}
