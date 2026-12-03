import { useEffect, useRef, useState, type ReactNode } from "react";
import { CornerDownLeft, Square, X } from "lucide-react";
import { Spinner } from "../../components/ui/Feedback";
import { hasFiles, imageFilesFrom, type DraftImage } from "./images";
import type { SocketState } from "./useTurn";
import { droppedPaths } from "../../lib/desktop";

/**
 * Like Claude Code's: one compact row in the box (`lead`, the input, send) and
 * the quieter controls on a row underneath it, outside the box. The controls
 * are passed in so the composer stays a layout: it knows nothing about models,
 * scope or usage.
 */
export function Composer({
  value,
  onChange,
  onSend,
  onStop,
  running,
  sending,
  socket,
  disabledReason,
  images,
  onAddImages,
  onRemoveImage,
  onDropPaths,
  above,
  lead,
  beforeSend,
  locked,
  sendHeld,
  onQueue,
  onRecall,
  onKeyIntercept,
  controls,
  trailing,
}: {
  /** Inside the box, just left of Send: the Improve prompt button. */
  beforeSend?: ReactNode;
  /** The input is read-only for now (the prompt coach is reading it). */
  locked?: boolean;
  /** Send waits: the prompt coach's card is open and decides how the message goes. */
  sendHeld?: boolean;
  /** Enter while a turn runs: hold the text and send it when the turn ends. */
  onQueue?: () => void;
  /** Up/Down at the edge of the input: an earlier prompt, or null for none. */
  onRecall?: (direction: -1 | 1) => string | null;
  /** Asked first on every key (the slash menu); true means it was handled. */
  onKeyIntercept?: (e: React.KeyboardEvent<HTMLTextAreaElement>) => boolean;
  value: string;
  onChange: (v: string) => void;
  onSend: () => void;
  onStop: () => void;
  running: boolean;
  sending: boolean;
  socket: SocketState;
  disabledReason: string | null;
  images: DraftImage[];
  onAddImages: (files: File[]) => void;
  onRemoveImage: (id: string) => void;
  /** Files dropped from Explorer, by their real paths (desktop app only). */
  onDropPaths?: (paths: string[]) => void;
  above?: ReactNode;
  /** Inside the box, left of the input: the + menu. */
  lead?: ReactNode;
  /** Under the box: model, effort, mode. */
  controls?: ReactNode;
  trailing?: ReactNode;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 240)}px`;
  }, [value]);

  const offline = socket !== "open";
  const blocked = !!disabledReason || offline;
  const canSend = !blocked && !running && !sending && !locked && !sendHeld && (value.trim().length > 0 || images.length > 0);
  const canQueue = !!onQueue && running && !blocked && !locked && value.trim().length > 0;
  const [dragging, setDragging] = useState(false);

  return (
    <div className="composer-wrap">
      <form
        className={`composer${blocked ? " is-blocked" : ""}${dragging ? " is-dropping" : ""}`}
        onSubmit={(e) => {
          e.preventDefault();
          if (canSend) onSend();
        }}
        onDragOver={(e) => {
          if (!hasFiles(e.dataTransfer)) return;
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragging(false);
        }}
        onDrop={(e) => {
          setDragging(false);
          const images = imageFilesFrom(e.dataTransfer);
          // Anything else dropped is attached *by path* - only possible in the
          // desktop app, which can say where a dropped file lives. In a browser
          // the list is empty and a non-image drop does nothing, as before.
          const others = Array.from(e.dataTransfer?.files ?? []).filter((f) => !f.type.startsWith("image/"));
          const paths = onDropPaths ? droppedPaths(others) : [];
          if (images.length === 0 && paths.length === 0) return;
          e.preventDefault();
          if (images.length) onAddImages(images);
          if (paths.length) onDropPaths?.(paths);
        }}
      >
        {above}
        {images.length > 0 && (
          <div className="composer-images" aria-label="Images to send">
            {images.map((img) => (
              <div key={img.id} className="composer-thumb" title={img.name}>
                <img src={img.preview} alt={img.name} />
                <button type="button" className="composer-thumb-x" onClick={() => onRemoveImage(img.id)} aria-label={`Remove ${img.name}`}>
                  <X size={12} strokeWidth={2.4} aria-hidden />
                </button>
              </div>
            ))}
          </div>
        )}
        <div className="composer-row">
        {lead && <div className="composer-lead">{lead}</div>}
        <textarea
          ref={ref}
          className="composer-input"
          value={value}
          rows={1}
          placeholder={disabledReason ?? (offline ? "Connecting…" : running && onQueue ? "Type the next message · it sends when this turn ends" : "Describe a task or ask a question · ↑ for earlier prompts")}
          aria-label="Message"
          aria-keyshortcuts="Enter"
          disabled={!!disabledReason || sending || locked}
          onChange={(e) => onChange(e.target.value)}
          onPaste={(e) => {
            // Only when the clipboard holds a picture: pasted text falls through to the browser.
            const files = imageFilesFrom(e.clipboardData);
            if (files.length === 0) return;
            e.preventDefault();
            onAddImages(files);
          }}
          onKeyDown={(e) => {
            if (onKeyIntercept?.(e)) return;
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              if (canSend) onSend();
              else if (canQueue) onQueue?.();
              return;
            }
            // A one-line draft recalls on every Up/Down, like a shell; a multi-line
            // one only at its edges, so the arrows still move between its lines.
            const el = e.currentTarget;
            const oneLine = !el.value.includes("\n");
            const atStart = oneLine || (el.selectionStart === 0 && el.selectionEnd === 0);
            const atEnd = oneLine || (el.selectionStart === el.value.length && el.selectionEnd === el.value.length);
            if (onRecall && !e.shiftKey && !e.altKey && !e.ctrlKey && !e.metaKey &&
                ((e.key === "ArrowUp" && atStart) || (e.key === "ArrowDown" && atEnd))) {
              const text = onRecall(e.key === "ArrowUp" ? -1 : 1);
              if (text !== null) {
                e.preventDefault();
                onChange(text);
              }
            }
          }}
        />
          {(sending || (offline && !disabledReason)) && (
            <span className="composer-hint">
              <Spinner size={12} /> {sending ? "Sending…" : "Reconnecting"}
            </span>
          )}
          {!running && beforeSend}
          {running ? (
            <button type="button" className="composer-send is-stop" onClick={onStop} aria-label="Stop the turn" data-tip="Stop" data-tip-side="top">
              <Square size={12} fill="currentColor" />
            </button>
          ) : (
            <button type="submit" className="composer-send" disabled={!canSend} aria-label="Send" data-tip="Send · Shift Enter for a new line" data-tip-side="top">
              <CornerDownLeft size={17} strokeWidth={2} />
            </button>
          )}
        </div>
      </form>
      {(controls || trailing) && (
        <div className="composer-meta">
          <div className="composer-controls">{controls}</div>
          {trailing}
        </div>
      )}
    </div>
  );
}
