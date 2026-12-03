/**
 * The lifecycle action bar. One component, used by Task Detail and by Work rows,
 * so the rules about what a task affords live in exactly one place.
 *
 * Three things it is careful about:
 *
 * **It never changes lifecycle state locally.** A click posts an intent and then
 * re-reads. While the request is in flight the control says "Pausing…", which is
 * a statement about the *request*, not about the task - the task is still
 * whatever the server last said it was. That is what makes the UI survive a
 * refresh, a dropped socket or a backend restart mid-action: there was never any
 * state here to lose.
 *
 * **It reconciles on every outcome, including failure.** Success, refusal and
 * network loss all end in the same place: ask the server what is true now. A
 * request that failed is not evidence that nothing happened.
 *
 * **It tells the truth about what the backend can do.** An action whose endpoint
 * does not exist yet renders disabled with the reason, rather than as a button
 * that 404s or as a capability quietly hidden from the user.
 */

import { useEffect, useState } from "react";
import { ApiError, api, type TaskDetail,
  errorText,
} from "../api";
import { actionsFor, checkpointHasProgress, type ActionId, type ActionSpec } from "../lifecycle";
import { Icon } from "./Icon";
import { ConfirmDialog } from "./ConfirmDialog";

interface TaskActionsProps {
  project: string | null;
  taskRef: string;
  state: string;
  /** Present on Task Detail; absent in compact rows that have not loaded it. */
  checkpoint?: TaskDetail["checkpoint"];
  /** Re-read authoritative state. Called after every outcome, good or bad. */
  onReconcile: () => void | Promise<void>;
  /** Agents offered for resume/continue. Empty hides the picker. */
  agents?: { name: string; adapter: string; email?: string | null; configDir?: string | null }[];
  /** Compact mode drops hints and secondary actions - for table rows. */
  compact?: boolean;
  /** Developer mode exposes the scope-enforcement override. */
  developerMode?: boolean;
  /**
   * Suppress the action hint. The recovery card already explains, at length,
   * why the task stopped and what the button will do; repeating the one-line
   * hint underneath it is the same sentence twice.
   */
  hideHint?: boolean;
}

type Phase = { kind: "idle" } | { kind: "pending"; action: ActionSpec } | { kind: "confirm"; action: ActionSpec };

interface Notice {
  tone: "info" | "warn" | "error";
  text: string;
}

/** Actions that start a new attempt and therefore care which agent takes over. */
const AGENT_ACTIONS: ActionId[] = ["start", "resume", "continue", "rework"];

export function TaskActions({
  project,
  taskRef,
  state,
  checkpoint,
  onReconcile,
  agents = [],
  compact = false,
  developerMode = false,
  hideHint = false,
}: TaskActionsProps) {
  const [phase, setPhase] = useState<Phase>({ kind: "idle" });
  const [notice, setNotice] = useState<Notice | null>(null);
  const [selectedAgent, setSelectedAgent] = useState<string>("");
  const [unsafeNoScope, setUnsafeNoScope] = useState(false);

  useEffect(() => {
    if (agents.length > 0 && !agents.some((a) => a.name === selectedAgent)) {
      setSelectedAgent(agents[0].name);
    }
  }, [agents, selectedAgent]);

  // A state change from the server ends any pending phase: whatever we were
  // waiting for either happened or was overtaken, and either way the answer is
  // now on screen.
  useEffect(() => {
    setPhase({ kind: "idle" });
  }, [state]);

  const actions = actionsFor(state);
  if (actions.length === 0 && !notice) return null;

  const dispatch = async (action: ActionSpec) => {
    if (!project) return;
    setPhase({ kind: "pending", action });
    setNotice(null);

    const options = {
      ...(selectedAgent ? { agent: selectedAgent } : {}),
      ...(unsafeNoScope ? { unsafe_no_scope: true } : {}),
    };

    try {
      switch (action.id) {
        case "pause":
          await api.pauseTask(project, taskRef);
          setNotice({ tone: "info", text: "Pause requested. Waiting for the agent to wind down…" });
          break;
        case "resume":
        case "continue":
        case "rework":
          await api.continueTask(project, taskRef, options);
          break;
        case "start":
          await api.runTask(project, taskRef, options);
          break;
        case "cancel":
          await api.cancelTask(project, taskRef);
          break;
        case "approve":
          await api.approve(project, taskRef, "dashboard");
          break;
        case "reopen":
          await api.reopenTask(project, taskRef);
          break;
      }
    } catch (exc) {
      setNotice({ tone: "error", text: describeFailure(exc, action) });
    } finally {
      // Reconcile on every path. The server is the only thing that knows.
      setPhase({ kind: "idle" });
      await onReconcile();
    }
  };

  const activate = (action: ActionSpec) => {
    if (action.pendingContract) return;

    // Resuming a task with nothing saved is a restart, and the user has to know
    // that before it happens. The judgement comes from backend checkpoint data,
    // never from anything derived here.
    if (action.id === "resume" && checkpoint !== undefined && !checkpointHasProgress(checkpoint)) {
      setPhase({
        kind: "confirm",
        action: {
          ...action,
          confirm: {
            title: "No progress was saved",
            body:
              "This task has no checkpoint with recorded work, so resuming will " +
              "start it again from the beginning rather than continuing.",
            confirmLabel: "Start again from the beginning",
          },
        },
      });
      return;
    }

    if (action.confirm) {
      setPhase({ kind: "confirm", action });
      return;
    }
    void dispatch(action);
  };

  const pendingAction = phase.kind === "pending" ? phase.action : null;
  const busy = pendingAction !== null;
  // A compact row shows one action, and only one that can actually be taken -
  // a disabled control on every completed task would be noise standing in for
  // information. The full bar still explains what is missing and why.
  const visible = compact
    ? actions.filter((a) => !a.pendingContract).slice(0, 1)
    : actions;
  const needsAgent = !compact && agents.length > 0 && visible.some((a) => AGENT_ACTIONS.includes(a.id));

  return (
    <div className={`task-actions ${compact ? "is-compact" : ""}`}>
      {needsAgent && (
        <label className="task-actions-agent">
          <span className="task-actions-agent-label">Agent</span>
          <select
            value={selectedAgent}
            onChange={(event) => setSelectedAgent(event.target.value)}
            disabled={busy}
            aria-label="Agent to run this task"
          >
            {agents.map((agent) => {
              // Same adapter + account + config directory as another agent in
              // this list means the same signed-in identity under a different
              // name - said here because a native <select> has no room for a
              // badge, and this is the moment the choice is actually made.
              const identityKey = `${agent.adapter}|${agent.email ?? ""}|${agent.configDir ?? ""}`;
              const isDuplicate = agents.some(
                (other) =>
                  other.name !== agent.name &&
                  `${other.adapter}|${other.email ?? ""}|${other.configDir ?? ""}` === identityKey,
              );
              return (
                <option key={agent.name} value={agent.name}>
                  {agent.name} ({agent.adapter}{agent.email ? ` • ${agent.email}` : ""})
                  {isDuplicate ? " — same account as another agent" : ""}
                </option>
              );
            })}
          </select>
        </label>
      )}

      <div className="task-actions-row">
        {visible.map((action) => {
          const isPending = pendingAction?.id === action.id;
          const disabled = busy || Boolean(action.pendingContract);
          return (
            <button
              key={action.id}
              type="button"
              className={`act act-${action.tone}${isPending ? " act-pending" : ""}`}
              onClick={() => activate(action)}
              disabled={disabled}
              title={action.pendingContract ?? action.hint}
              aria-busy={isPending}
            >
              {isPending && <span className="act-spinner" aria-hidden="true" />}
              {isPending ? action.pendingLabel : action.label}
            </button>
          );
        })}
      </div>

      {!compact && (
        <>
          {visible
            .filter((a) => a.pendingContract)
            .map((a) => (
              <p key={a.id} className="task-actions-note">
                <strong>{a.label}</strong> is not available on this backend yet.{" "}
                <span className="mono faint">{a.pendingContract}</span>
              </p>
            ))}

          {!hideHint && visible[0]?.hint && !visible[0].pendingContract && (
            <p className="task-actions-hint">{visible[0].hint}</p>
          )}

          {developerMode && needsAgent && (
            <label className="task-actions-unsafe">
              <input
                type="checkbox"
                checked={unsafeNoScope}
                onChange={(event) => setUnsafeNoScope(event.target.checked)}
                disabled={busy}
              />
              <span>
                Launch without file-scope enforcement — the agent may write anywhere
                in the repository, including files other tasks own.
              </span>
            </label>
          )}
        </>
      )}

      {notice && (
        /* In a table cell the notice used to sit in flow, so a failed Start
           grew that one row and shunted every row below it - the list moving
           under the cursor at the moment somebody is trying to read what went
           wrong. Compact floats it over the row instead; the row keeps its
           height and the message is still beside the control that produced it. */
        <div
          className={`task-actions-notice ${notice.tone} ${compact ? "is-floating" : ""}`}
          role="status"
        >
          {notice.text}
          {compact && (
            <button
              type="button"
              className="task-actions-notice-close"
              aria-label="Dismiss"
              onClick={() => setNotice(null)}
            >
              <Icon name="close" size="xs" />
            </button>
          )}
        </div>
      )}

      {phase.kind === "confirm" && phase.action.confirm && (
        <ConfirmDialog
          title={phase.action.confirm.title}
          body={phase.action.confirm.body}
          confirmLabel={phase.action.confirm.confirmLabel}
          onCancel={() => setPhase({ kind: "idle" })}
          onConfirm={() => void dispatch(phase.action)}
        />
      )}
    </div>
  );
}

/**
 * Turn a failure into words that say what is now true, not what went wrong
 * internally. Each case needs a different next step from the user.
 */
function describeFailure(exc: unknown, action: ActionSpec): string {
  if (exc instanceof ApiError) {
    if (exc.offline) {
      return `${action.label} was requested but the connection dropped. We'll reconnect and show the task's real state — the request may still have been applied.`;
    }
    if (exc.notImplemented) {
      return `${action.label} is not available on this backend yet.`;
    }
    if (exc.conflict) {
      return `The task changed while this was pending, so ${action.label.toLowerCase()} no longer applies. ${exc.message}`;
    }
    return exc.message;
  }
  return errorText(exc);
}

