/**
 * The one confirmation dialog.
 *
 * Extracted from TaskActions, which had the only complete implementation -
 * Escape, click-outside and focus on the *safe* button - while AgentsScreen
 * carried a second, near-identical modal with none of them. Two copies of a
 * dialog is two chances to forget the keyboard, and the stylesheet had already
 * grown a rule whose only job was reconciling their markup.
 *
 * `busy` exists because a confirmed action is not instant. While the request is
 * in flight the dialog stays open, says so, and stops answering Escape or a
 * backdrop click: dismissing the dialog would not cancel the request, so it
 * would only hide an action that is still happening.
 */

import { useEffect, type ReactNode } from "react";

export function ConfirmDialog({
  title,
  body,
  confirmLabel,
  busyLabel,
  cancelLabel = "Keep as it is",
  busy = false,
  onCancel,
  onConfirm,
}: {
  title: string;
  body: ReactNode;
  confirmLabel: string;
  /** Shown on the confirm button while `busy`. Defaults to `confirmLabel`. */
  busyLabel?: string;
  cancelLabel?: string;
  busy?: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  useEffect(() => {
    if (busy) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onCancel, busy]);

  return (
    <div className="modal-backdrop" onClick={busy ? undefined : onCancel}>
      <div
        className="modal confirm-modal"
        onClick={(event) => event.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label={title}
      >
        <h2 className="confirm-title">{title}</h2>
        <div className="confirm-body">{body}</div>
        <div className="confirm-actions">
          <button
            type="button"
            className="act act-neutral"
            onClick={onCancel}
            disabled={busy}
            autoFocus
          >
            {cancelLabel}
          </button>
          <button
            type="button"
            className="act act-danger"
            onClick={onConfirm}
            disabled={busy}
            aria-busy={busy}
          >
            {busy ? busyLabel ?? confirmLabel : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
