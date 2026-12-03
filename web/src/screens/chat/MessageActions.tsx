import { useState } from "react";
import { Check, Copy, Pencil, RotateCcw } from "lucide-react";
import type { Message } from "../../api/types";

/** What the transcript's message actions call back into. */
export interface TranscriptActions {
  /** A turn is running: nothing may start another. */
  busy: boolean;
  /** Send the person's prompt behind this answer again. */
  onRetry?: (m: Message) => void;
  /** Rewrite this message in a new chat that continues from just before it. */
  onEdit?: (m: Message) => void;
  /** Return the chat to the model a usage-limit fallback left (phase 7). */
  onSwitchBack?: (modelKey: string) => void;
  /** The chat's current model, so "Switch back" is offered only while it is elsewhere. */
  currentModel?: string | null;
}

/** The text a person would expect to copy: what was said, not tool calls or reasoning. */
export function messageText(m: Message): string {
  return m.content
    .filter((b) => b.kind === "TEXT" || b.kind === "CODE")
    .map((b) => (b.kind === "CODE" ? "```" + (b.language ?? "") + "\n" + (b.text ?? "") + "\n```" : b.text ?? ""))
    .join("\n\n")
    .trim();
}

/** Quiet buttons under a message, shown on hover or focus (like Claude Code's). */
export function MessageActions({
  m,
  actions,
  retry,
  edit,
}: {
  m: Message;
  actions?: TranscriptActions;
  retry?: boolean;
  edit?: boolean;
}) {
  const [copied, setCopied] = useState(false);
  const text = messageText(m);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      /* the clipboard can be refused; nothing to undo */
    }
  };
  const canRetry = retry && actions?.onRetry && !actions.busy;
  const canEdit = edit && actions?.onEdit && !actions.busy;
  if (!text && !canRetry && !canEdit) return null;
  return (
    <div className="msg-actions">
      {text && (
        <button type="button" className="msg-action" onClick={() => void copy()} aria-label="Copy message" data-tip={copied ? "Copied" : "Copy"} data-tip-side="top">
          {copied ? <Check size={14} aria-hidden /> : <Copy size={14} aria-hidden />}
        </button>
      )}
      {canEdit && (
        <button
          type="button"
          className="msg-action"
          onClick={() => actions!.onEdit!(m)}
          aria-label="Edit and resend in a new chat"
          data-tip="Edit · continues in a new chat"
          data-tip-side="top"
        >
          <Pencil size={14} aria-hidden />
        </button>
      )}
      {canRetry && (
        <button
          type="button"
          className="msg-action"
          onClick={() => actions!.onRetry!(m)}
          aria-label="Retry: send the same message again"
          data-tip="Retry"
          data-tip-side="top"
        >
          <RotateCcw size={14} aria-hidden />
        </button>
      )}
    </div>
  );
}
