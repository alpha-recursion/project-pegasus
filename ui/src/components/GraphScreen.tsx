/**
 * Graph — "Why are tasks constrained?"
 *
 * Artboards 1k (Graph) and 1l (Dependency cycle detected).
 * Renders the dependency DAG with DAGRE layout and SVG edge connectors,
 * plus the edges causality explanation list on the right.
 */

import { useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import dagre from "dagre";
import type { GraphView } from "../api";
import { StateChip } from "./StateChip";
import { RiskChip } from "./RiskChip";
import { stateTone } from "../lifecycle";
import { ScreenHeader } from "./ScreenHeader";
import { EmptyState } from "./EmptyState";

interface GraphScreenProps {
  view: GraphView;
}

interface NodePosition {
  ref: string;
  x: number;
  y: number;
  width: number;
  height: number;
}

export function GraphScreen({ view }: GraphScreenProps) {
  const navigate = useNavigate();
  const [hoveredNode, setHoveredNode] = useState<string | null>(null);

  const { nodes, edges, cycle } = view;

  // Compute DAG layout with dagre
  const { nodePositions, graphWidth, graphHeight } = useMemo(() => {
    if (nodes.length === 0) {
      return { nodePositions: new Map<string, NodePosition>(), graphWidth: 800, graphHeight: 500 };
    }

    const g = new dagre.graphlib.Graph();
    g.setGraph({
      rankdir: "LR",
      nodesep: 40,
      ranksep: 120,
      marginx: 40,
      marginy: 40,
    });
    g.setDefaultEdgeLabel(() => ({}));

    const NODE_WIDTH = 260;
    const NODE_HEIGHT = 74;

    nodes.forEach((n) => {
      g.setNode(n.ref, { width: NODE_WIDTH, height: NODE_HEIGHT });
    });

    // Only set DEPENDS_ON edges in dagre to ensure no undirected conflicts create false hierarchies
    edges.forEach((e) => {
      if (e.kind === "DEPENDS_ON" && g.hasNode(e.from) && g.hasNode(e.to)) {
        // Arrow points to the task that waits (e.to waits for e.from, or e.from waits for e.to)
        try {
          g.setEdge(e.from, e.to);
        } catch {
          // ignore layout cycle error
        }
      }
    });

    try {
      dagre.layout(g);
    } catch {
      // If cycle in dagre, fallback to grid layout
      const posMap = new Map<string, NodePosition>();
      nodes.forEach((n, idx) => {
        posMap.set(n.ref, {
          ref: n.ref,
          x: 40 + (idx % 3) * 300 + NODE_WIDTH / 2,
          y: 40 + Math.floor(idx / 3) * 110 + NODE_HEIGHT / 2,
          width: NODE_WIDTH,
          height: NODE_HEIGHT,
        });
      });
      return { nodePositions: posMap, graphWidth: 960, graphHeight: 600 };
    }

    const posMap = new Map<string, NodePosition>();
    nodes.forEach((n) => {
      const nodeInfo = g.node(n.ref);
      if (nodeInfo) {
        posMap.set(n.ref, {
          ref: n.ref,
          x: nodeInfo.x,
          y: nodeInfo.y,
          width: nodeInfo.width,
          height: nodeInfo.height,
        });
      }
    });

    const gInfo = g.graph();
    const w = Math.max((gInfo.width || 800) + 80, 820);
    const h = Math.max((gInfo.height || 500) + 80, 560);

    return { nodePositions: posMap, graphWidth: w, graphHeight: h };
  }, [nodes, edges]);

  /* The header stays when the graph is empty. A screen that renders straight
     into an empty state gives no clue which surface you are looking at, and
     these two were the only ones that did. */
  if (nodes.length === 0) {
    return (
      <>
        <ScreenHeader
          title="Graph"
          subtitle="What depends on what, and which tasks cannot run together"
        />
        <EmptyState
          title="No tasks in the graph"
          description="Dependencies and file conflicts appear here once tasks exist."
          linkText="View tasks"
          linkTo="/tasks"
        />
      </>
    );
  }

  const dependsOnCount = edges.filter((e) => e.kind === "DEPENDS_ON").length;
  const conflictsCount = edges.filter((e) => e.kind === "CONFLICTS_WITH").length;

  return (
    <div className="graph-screen">
      <ScreenHeader
        title="Graph"
        subtitle="What depends on what, and which tasks cannot run together"
      />
      {/* ── A cycle, if there is one ─────────────────────────────────── */}
      {cycle && cycle.length > 0 && (
        <div className="graph-cycle" role="alert">
          <div className="graph-cycle-head">
            <span className="graph-cycle-dot" aria-hidden="true" />
            <span className="graph-cycle-title">
              Dependency cycle — {cycle.length} task{cycle.length !== 1 ? "s" : ""} can never start
            </span>
          </div>
          <div className="graph-cycle-path">
            {cycle.map((ref, idx) => (
              <span key={idx} className="graph-cycle-step">
                <Link to={`/tasks/${ref}`} className="graph-cycle-link">
                  {ref}
                </Link>
                {idx < cycle.length - 1 && (
                  <span className="graph-cycle-arrow" aria-hidden="true">→</span>
                )}
              </span>
            ))}
          </div>
          <div className="graph-cycle-note">
            The scheduler will keep returning nothing for all tasks in the cycle.
            Breaking the loop means deleting one DEPENDS_ON edge.
          </div>
        </div>
      )}

      <div className="graph-layout">
        {/* ── The DAG ────────────────────────────────────────────────── */}
        <div className="graph-canvas">
          <div className="graph-legend">
            <span className="graph-legend-count">
              {nodes.length} tasks · {dependsOnCount} dependenc{dependsOnCount !== 1 ? "ies" : "y"} · {conflictsCount} conflict{conflictsCount !== 1 ? "s" : ""}
            </span>
            <span className="graph-legend-item">
              <span className="graph-legend-rule" aria-hidden="true" />
              DEPENDS_ON
            </span>
            <span className="graph-legend-item is-conflict">
              <span className="graph-legend-rule is-conflict" aria-hidden="true" />
              CONFLICTS_WITH
            </span>
            <span className={`graph-legend-cycle ${cycle ? "is-detected" : ""}`}>
              cycle: {cycle ? "detected" : "none"}
            </span>
          </div>

          {/* The stage's size is measured, so it stays inline. */}
          <div className="graph-stage" style={{ width: graphWidth, height: graphHeight }}>
            <svg width={graphWidth} height={graphHeight} className="graph-edges">
              <defs>
                <marker id="arrow" markerWidth="9" markerHeight="9" refX="7" refY="3.2" orient="auto">
                  <path d="M0,0 L7,3.2 L0,6.4 z" fill="var(--dim)" />
                </marker>
                <marker id="arrow-active" markerWidth="9" markerHeight="9" refX="7" refY="3.2" orient="auto">
                  <path d="M0,0 L7,3.2 L0,6.4 z" fill="var(--accent)" />
                </marker>
              </defs>

              {/* Render edges */}
              {edges.map((edge, idx) => {
                const source = nodePositions.get(edge.from);
                const target = nodePositions.get(edge.to);
                if (!source || !target) return null;

                const isConflict = edge.kind === "CONFLICTS_WITH";
                const isRelevant = hoveredNode && (edge.from === hoveredNode || edge.to === hoveredNode);

                const x1 = source.x + source.width / 2;
                const y1 = source.y;
                const x2 = target.x - target.width / 2;
                const y2 = target.y;

                // Smooth cubic bezier path
                const dx = Math.abs(x2 - x1) * 0.5;
                const pathD = `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;

                return (
                  <path
                    key={idx}
                    d={pathD}
                    fill="none"
                    stroke={
                      isConflict
                        ? "var(--warn)"
                        : isRelevant
                        ? "var(--accent)"
                        : "var(--dim)"
                    }
                    strokeWidth={isRelevant ? 2 : 1.4}
                    strokeDasharray={isConflict ? "5 4" : undefined}
                    markerEnd={isConflict ? undefined : isRelevant ? "url(#arrow-active)" : "url(#arrow)"}
                    opacity={hoveredNode && !isRelevant ? 0.3 : 1}
                  />
                );
              })}
            </svg>

            {/* Render Nodes */}
            {nodes.map((n) => {
              const pos = nodePositions.get(n.ref);
              if (!pos) return null;

              const isHovered = hoveredNode === n.ref;

              return (
                <div
                  key={n.ref}
                  /* The colour comes from the shared lifecycle helper. This
                     screen used to branch on RUNNING / REVIEWING / NEEDS_HUMAN
                     / BLOCKED / COMPLETED itself, which is a second copy of the
                     lifecycle's opinion living where nobody would look for it -
                     and it disagreed, having never heard of PAUSED. */
                  className={`graph-node tone-${stateTone(n.state)} ${isHovered ? "is-hovered" : ""}`}
                  onMouseEnter={() => setHoveredNode(n.ref)}
                  onMouseLeave={() => setHoveredNode(null)}
                  onClick={() => navigate(`/tasks/${n.ref}`)}
                  /* Computed by dagre at runtime; there is no class for a
                     position nothing knows until the layout has run. */
                  style={{
                    left: pos.x - pos.width / 2,
                    top: pos.y - pos.height / 2,
                    width: pos.width,
                  }}
                >
                  <div className="graph-node-head">
                    <span className="graph-node-ref">{n.ref}</span>
                    <StateChip state={n.state} />
                    {n.risk && n.risk !== "LOW" && <RiskChip risk={n.risk} />}
                  </div>
                  <div className="graph-node-title">{n.title}</div>
                </div>
              );
            })}
          </div>
        </div>

        {/* ── Edges and ordering constraints ─────────────────────────── */}
        <div className="graph-side">
          <div className="graph-side-head">Edges &amp; ordering constraints</div>

          <div className="graph-side-list">
            {edges.map((e, index) => {
              const isConflict = e.kind === "CONFLICTS_WITH";
              const isRelevant = hoveredNode && (e.from === hoveredNode || e.to === hoveredNode);

              return (
                <div
                  key={index}
                  className={`graph-edge ${isConflict ? "is-conflict" : ""} ${isRelevant ? "is-relevant" : ""}`}
                  onMouseEnter={() => setHoveredNode(e.from)}
                  onMouseLeave={() => setHoveredNode(null)}
                >
                  <div className="graph-edge-row">
                    <Link to={`/tasks/${e.from}`}>{e.from}</Link>
                    <span className={`graph-edge-kind ${isConflict ? "is-conflict" : ""}`}>
                      {e.kind}
                    </span>
                    <Link to={`/tasks/${e.to}`}>{e.to}</Link>
                  </div>

                  {e.reason ? <div className="graph-edge-reason">{e.reason}</div> : null}

                  <div className="graph-edge-note">
                    {isConflict
                      ? "Undirected conflict — tasks contend for common file scope and cannot run concurrently. Order is a human decision."
                      : `Strict ordering — ${e.to} cannot start execution until ${e.from} completes.`}
                  </div>
                </div>
              );
            })}

            {edges.length === 0 && (
              <div className="graph-side-empty">No edges or dependencies defined.</div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
