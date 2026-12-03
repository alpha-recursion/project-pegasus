import { Link } from "react-router-dom";
import { ChevronDown, Play, RotateCcw, Bot } from "lucide-react";
import type { Task } from "../../api/types";
import { StateBadge } from "../ui/Badge";
import { Button } from "../ui/Button";
import { Popover, MenuItem, MenuLabel } from "../ui/Popover";
import { api } from "../../api/client";
import { useResource } from "../../api/resource";

export function taskHref(project: string, ref: string) {
  return `/p/${encodeURIComponent(project)}/tasks/${encodeURIComponent(ref)}`;
}

/** A compact, linked mention of another task. */
export function TaskLink({ project, task, showState = true }: { project: string; task: Task; showState?: boolean }) {
  return (
    <Link to={taskHref(project, task.ref)} className="task-link">
      <span className="cell-ref">{task.ref}</span>
      <span className="task-link-title truncate">{task.title}</span>
      {showState && <StateBadge state={task.state} stop={task.stop_requested} />}
    </Link>
  );
}

/**
 * Run / Continue. With one enabled agent it is one click; with several it
 * asks which one, because the agent is the only choice a run takes.
 */
export function StartButton({
  project,
  kind,
  onStart,
  busy,
  size = "md",
  label: labelOverride,
}: {
  project: string;
  kind: "run" | "continue";
  onStart: (agent?: string) => void;
  busy?: boolean;
  size?: "sm" | "md";
  /** Says what starting means here, e.g. "Hand to an agent" for a failed task. */
  label?: string;
}) {
  const agents = useResource(`p:${project}:agents`, () => api.agents(project));
  const enabled = (agents.data ?? []).filter((a) => a.agent.enabled);
  const label = labelOverride ?? (kind === "run" ? "Run" : "Continue");
  const icon = kind === "run" ? Play : RotateCcw;
  if (agents.data && enabled.length === 0) {
    return (
      <Button variant="primary" icon={icon} size={size} disabled title="No enabled agent is registered">
        {label}
      </Button>
    );
  }
  if (enabled.length <= 1) {
    return (
      <Button variant="primary" icon={icon} size={size} loading={busy} onClick={() => onStart(enabled[0]?.agent.name)}>
        {label}
        {enabled[0] ? <span className="btn-sub"> on {enabled[0].agent.name}</span> : null}
      </Button>
    );
  }
  return (
    <Popover
      align="end"
      width={260}
      trigger={
        <Button variant="primary" icon={icon} iconRight={ChevronDown} size={size} loading={busy}>
          {label}
        </Button>
      }
    >
      <MenuLabel>{kind === "run" ? "Run on" : "Continue on"}</MenuLabel>
      {enabled.map((a) => (
        <MenuItem
          key={a.agent.id}
          icon={Bot}
          onSelect={() => onStart(a.agent.name)}
          hint={a.busy ? "busy" : `${a.provider.name}/${a.provider.account_label}`}
        >
          {a.agent.name}
        </MenuItem>
      ))}
    </Popover>
  );
}
