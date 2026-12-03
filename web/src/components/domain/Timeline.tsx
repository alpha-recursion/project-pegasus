import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { describeEvent } from "../../lib/events";
import { clockTime, relativeTime, absoluteTime } from "../../lib/format";

export function Timeline({ children }: { children: ReactNode }) {
  return <ol className="timeline">{children}</ol>;
}

export function TimelineEvent({
  kind,
  payload,
  ts,
  taskRef,
  taskHref,
  meta,
  relative,
}: {
  kind: string;
  payload: Record<string, unknown>;
  ts: string;
  taskRef?: string;
  taskHref?: string;
  meta?: ReactNode;
  relative?: boolean;
}) {
  const v = describeEvent(kind, payload);
  return (
    <li className={`tl-item tl-${v.tone}`}>
      <span className="tl-icon" aria-hidden>
        <v.icon size={15} strokeWidth={1.7} />
      </span>
      <div className="tl-body">
        <div className="tl-line">
          <span className="tl-label">{v.label}</span>
          {v.subject && <span className={`tl-subject${v.mono ? " mono" : ""}`}>{v.subject}</span>}
        </div>
        {v.detail && <div className="tl-detail">{v.detail}</div>}
        {(taskRef || meta) && (
          <div className="tl-meta">
            {taskRef &&
              (taskHref ? (
                <Link to={taskHref} className="tl-ref" onClick={(e) => e.stopPropagation()}>
                  {taskRef}
                </Link>
              ) : (
                <span className="tl-ref">{taskRef}</span>
              ))}
            {meta}
          </div>
        )}
      </div>
      <time className="tl-time" dateTime={ts} title={absoluteTime(ts)}>
        {relative ? relativeTime(ts) : clockTime(ts)}
      </time>
    </li>
  );
}
