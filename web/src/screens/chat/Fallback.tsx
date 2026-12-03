import { useState } from "react";
import type { ModelInfo } from "../../api/types";
import { api } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import { Dialog } from "../../components/ui/Dialog";
import { Button } from "../../components/ui/Button";
import { Field, Select, Toggle } from "../../components/ui/Form";
import { Banner, Spinner, errorText } from "../../components/ui/Feedback";

const VENDOR: Record<string, string> = { claude_code: "Claude", gemini_cli: "Gemini" };
const OTHER: Record<string, string> = { claude_code: "gemini_cli", gemini_cli: "claude_code" };

export const fallbackKey = (project: string, ref: string) => `p:${project}:fallback:${ref}`;

/**
 * Automatic fallback on a usage limit, for one chat (plan phase 7). Off by
 * default. Everything it shows is the backend's: whether it can work here
 * (never in Work projects, which have no Gemini), and which model each
 * direction continues on. It switches models, never accounts.
 */
export function FallbackDialog({
  project,
  threadRef,
  model,
  open,
  onClose,
}: {
  project: string;
  threadRef: string;
  /** The chat's current model: its vendor decides which choice is shown. */
  model: ModelInfo | undefined;
  open: boolean;
  onClose: () => void;
}) {
  const key = fallbackKey(project, threadRef);
  const view = useResource(key, () => api.fallback(project, threadRef));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const v = view.data;
  const from = model?.provider && OTHER[model.provider] ? model.provider : "claude_code";
  const to = OTHER[from];
  const choices = v?.choices?.[to] ?? [];
  const target = v?.targets?.[from];
  // The chat's own choice applies only to the direction whose vendor it belongs to.
  const own = v?.fallback_model && choices.some((c) => c.key === v.fallback_model) ? v.fallback_model : "";

  const save = async (body: { on?: boolean; fallback_model?: string | null }) => {
    setBusy(true);
    setError(null);
    try {
      await api.setFallback(project, threadRef, body);
      invalidate(key);
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="Continue on another model at a usage limit"
      description="When this chat's model reaches its usage limit, Pegasus switches the chat to the other AI, notes it in the transcript, and sends your message again. Once per message. It never switches accounts."
      footer={<Button variant="primary" onClick={onClose}>Done</Button>}
    >
      {!v ? (
        view.error ? <Banner tone="danger">{errorText(view.error)}</Banner> : <Spinner />
      ) : !v.available ? (
        <Banner tone="info">{v.reason}</Banner>
      ) : (
        <div className="stack">
          {error && <Banner tone="danger">{error}</Banner>}
          <Toggle
            checked={v.on}
            disabled={busy}
            onChange={(on) => void save({ on })}
            label="Fall back automatically in this chat"
            description="Off by default. The chat stays on the other model afterwards; the note in the transcript offers to switch back."
          />
          <Field
            label={`If ${VENDOR[from]} hits its limit, continue on`}
            help="The other direction uses Settings → Chat, where you can also change the default for every chat."
          >
            <Select
              value={own}
              disabled={busy}
              onChange={(e) => void save({ fallback_model: e.target.value || null })}
              aria-label={`Fallback model when ${VENDOR[from]} hits its limit`}
            >
              <option value="">Follow the setting{target && !own ? ` (${target.display_name})` : ""}</option>
              {choices.map((c) => (
                <option key={c.key} value={c.key}>{c.display_name}</option>
              ))}
            </Select>
          </Field>
        </div>
      )}
    </Dialog>
  );
}
