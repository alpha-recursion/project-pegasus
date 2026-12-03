import { useEffect, useRef, useState } from "react";
import { Sparkles, X, ChevronDown, ChevronRight } from "lucide-react";
import { api } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import type { CoachAnswer, CoachQuestion, CoachReview, CoachStatus } from "../../api/types";
import { Button, IconButton } from "../../components/ui/Button";
import { Spinner } from "../../components/ui/Feedback";
import { useToast } from "../../components/ui/Toast";

/**
 * The Gemini prompt coach (docs/PLAN-CHAT-FIRST.md §7).
 *
 * The page decides nothing about prompts: whether a draft is weak, whether the
 * coach may run here, and what the refined prompt says are all the backend's
 * (`pegasus/coach.py`). What the page owns is the conversation with the person:
 * the wait, the questions, and never losing a message. Every failure sends the
 * message as written.
 */

export interface CoachLink {
  review_id: number;
  outcome: "sent_improved" | "sent_original" | "skipped" | "timed_out";
}

type Phase =
  | { kind: "reviewing"; draft: string; trigger: "auto" | "manual"; token: number }
  | { kind: "questions"; review: CoachReview }
  | { kind: "clear"; review: CoachReview };

export function coachKey(project: string, threadRef: string, modelKey: string | null | undefined) {
  return `p:${project}:coach:${threadRef}:${modelKey ?? ""}`;
}

export function useCoach({
  project,
  threadRef,
  modelKey,
  onSend,
  setDraft,
}: {
  project: string;
  threadRef: string;
  modelKey: string | null | undefined;
  /** Send this text now, linked to a review (or not). */
  onSend: (text: string, link: CoachLink | null) => void;
  setDraft: (text: string) => void;
}) {
  const toast = useToast();
  const status = useResource<CoachStatus>(
    modelKey ? coachKey(project, threadRef, modelKey) : null,
    () => api.coachStatus(project, threadRef),
    { staleMs: 30000 },
  );
  const [phase, setPhase] = useState<Phase | null>(null);
  // A refined prompt placed in the composer: the next send carries its review.
  const [link, setLink] = useState<CoachLink | null>(null);
  const token = useRef(0);

  useEffect(() => {
    token.current += 1;
    setPhase(null);
    setLink(null);
  }, [threadRef]);

  const finish = () => {
    token.current += 1;
    setPhase(null);
  };

  const review = async (draft: string, trigger: "auto" | "manual") => {
    const mine = ++token.current;
    setPhase({ kind: "reviewing", draft, trigger, token: mine });
    let result;
    try {
      result = await api.coachReview(project, threadRef, draft, trigger);
    } catch (e) {
      if (token.current !== mine) return;
      setPhase(null);
      // The coach never blocks a message.
      if (trigger === "auto") onSend(draft, null);
      else toast.error("Gemini couldn't review this prompt", e);
      return;
    }
    if (token.current !== mine) return; // skipped or cancelled meanwhile
    if (result.status !== "reviewed") {
      setPhase(null);
      if (trigger === "auto") onSend(draft, null);
      else if (result.status === "unavailable") toast.info(result.reason);
      return;
    }
    const r = result.review;
    if (r.verdict === "needs_context" && r.questions.length) {
      setPhase({ kind: "questions", review: r });
      return;
    }
    if (trigger === "manual" && r.verdict === "clear") {
      setPhase({ kind: "clear", review: r });
      return;
    }
    setPhase(null);
    if (trigger === "manual") {
      toast.info(r.verdict === "timed_out" ? "Gemini took too long to answer. Your prompt is unchanged." : "Gemini couldn't review this prompt. Your prompt is unchanged.");
      return;
    }
    if (r.verdict === "timed_out") {
      toast.info("Coach timed out — sent as written");
      onSend(draft, { review_id: r.id, outcome: "timed_out" });
    } else {
      onSend(draft, { review_id: r.id, outcome: "sent_original" });
    }
  };

  /** "Send as written" while Gemini is still reading: the backend marks the review skipped. */
  const skipWait = () => {
    if (phase?.kind !== "reviewing") return;
    const draft = phase.draft;
    finish();
    onSend(draft, null);
  };

  const applyAnswers = async (r: CoachReview, answers: Record<string, CoachAnswer>) => {
    const { final } = await api.coachFinalize(project, threadRef, r.id, answers);
    finish();
    setDraft(final);
    setLink({ review_id: r.id, outcome: "sent_improved" });
  };

  const sendOriginal = (r: CoachReview, outcome: CoachLink["outcome"]) => {
    finish();
    onSend(r.original, { review_id: r.id, outcome });
  };

  const setAuto = async (on: boolean) => {
    try {
      await api.updateThread(project, threadRef, { coach: on ? "" : "off" });
      invalidate(`p:${project}:coach:${threadRef}`);
      invalidate(`p:${project}:thread:${threadRef}`);
      toast.success(on ? "Gemini will review weak prompts in this chat" : "Automatic prompt review is off for this chat");
    } catch (e) {
      toast.error("Couldn't change the prompt coach", e);
    }
  };

  return {
    status: status.data,
    phase,
    busy: phase?.kind === "reviewing",
    open: phase !== null,
    link,
    clearLink: () => setLink(null),
    review,
    skipWait,
    cancel: finish,
    applyAnswers,
    sendOriginal,
    setAuto,
  };
}

export type Coach = ReturnType<typeof useCoach>;

/** The button beside Send. Hidden on chats the coach does not serve. */
export function ImproveButton({ coach, draft, disabled }: { coach: Coach; draft: string; disabled: boolean }) {
  const s = coach.status;
  if (!s || s.mode === "off") return null;
  if (!s.available && s.reason.includes("another model")) return null;
  const tip = !s.available ? s.reason : "Improve prompt with Gemini";
  return (
    <button
      type="button"
      className="composer-coach"
      aria-label="Improve prompt with Gemini"
      data-tip={tip}
      data-tip-side="top"
      disabled={disabled || !s.available || coach.open || !draft.trim()}
      onClick={() => void coach.review(draft.trim(), "manual")}
    >
      <Sparkles size={15} strokeWidth={1.8} aria-hidden />
    </button>
  );
}

/** Above the composer while the coach has something to say. */
export function CoachCard({ coach }: { coach: Coach }) {
  const phase = coach.phase;
  if (!phase) return null;
  if (phase.kind === "reviewing") {
    return (
      <div className="coach-card is-waiting" role="status" aria-live="polite">
        <Spinner size={14} />
        <span className="grow">Gemini is reviewing your prompt…</span>
        <Button size="sm" variant="ghost" onClick={coach.skipWait}>
          {phase.trigger === "auto" ? "Send as written" : "Cancel"}
        </Button>
      </div>
    );
  }
  if (phase.kind === "clear") {
    const r = phase.review;
    return (
      <div className="coach-card" role="region" aria-label="Prompt coach">
        <div className="coach-head">
          <Sparkles size={15} aria-hidden />
          <span className="grow">
            Gemini thinks this prompt is clear{r.score !== null ? ` (${r.score}/100)` : ""}.
          </span>
          <IconButton icon={X} size="sm" label="Close" onClick={coach.cancel} />
        </div>
        {r.issues.length > 0 && (
          <ul className="coach-issues">
            {r.issues.map((i) => <li key={i}>{i}</li>)}
          </ul>
        )}
        <div className="coach-actions">
          <Button size="sm" variant="primary" onClick={() => coach.sendOriginal(r, "sent_original")}>Send</Button>
          <Button size="sm" variant="ghost" onClick={coach.cancel}>Keep editing</Button>
        </div>
      </div>
    );
  }
  return <Questions key={phase.review.id} coach={coach} review={phase.review} />;
}

function Questions({ coach, review }: { coach: Coach; review: CoachReview }) {
  const [answers, setAnswers] = useState<Record<string, CoachAnswer>>({});
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const answered = review.questions.some((q) => {
    const a = answers[q.id];
    return a && (a.choices.length > 0 || a.other.trim());
  });

  const pick = (q: CoachQuestion, option: string) =>
    setAnswers((all) => {
      const cur = all[q.id] ?? { choices: [], other: "" };
      const has = cur.choices.includes(option);
      const choices = q.multi
        ? has ? cur.choices.filter((c) => c !== option) : [...cur.choices, option]
        : has ? [] : [option];
      return { ...all, [q.id]: { ...cur, choices } };
    });
  const other = (q: CoachQuestion, text: string) =>
    setAnswers((all) => ({ ...all, [q.id]: { choices: all[q.id]?.choices ?? [], other: text } }));

  return (
    <div className="coach-card" role="region" aria-label="Prompt coach">
      <div className="coach-head">
        <Sparkles size={15} aria-hidden />
        <span className="grow">Gemini has a few questions before this goes to Claude</span>
        <IconButton icon={X} size="sm" label="Close and keep editing" onClick={coach.cancel} />
      </div>
      <div className="coach-questions">
        {review.questions.map((q) => {
          const a = answers[q.id];
          return (
            <fieldset key={q.id} className="coach-q">
              <legend>
                {q.text}
                {q.multi && <span className="coach-multi"> · pick any</span>}
              </legend>
              <div className="coach-options">
                {q.options.map((o) => {
                  const on = !!a?.choices.includes(o);
                  return (
                    <button
                      key={o}
                      type="button"
                      className={`coach-option${on ? " is-on" : ""}`}
                      aria-pressed={on}
                      onClick={() => pick(q, o)}
                    >
                      {o}
                    </button>
                  );
                })}
              </div>
              <input
                className="input coach-other"
                placeholder="Other…"
                aria-label={`Other answer: ${q.text}`}
                value={a?.other ?? ""}
                onChange={(e) => other(q, e.target.value)}
              />
            </fieldset>
          );
        })}
      </div>
      <div className="coach-actions">
        <Button
          size="sm"
          variant="primary"
          loading={busy}
          disabled={!answered}
          onClick={async () => {
            setBusy(true);
            try {
              await coach.applyAnswers(review, answers);
            } catch (e) {
              toast.error("Couldn't build the improved prompt", e);
            } finally {
              setBusy(false);
            }
          }}
        >
          Use answers
        </Button>
        <Button size="sm" variant="ghost" onClick={() => coach.sendOriginal(review, "skipped")}>Skip and send as written</Button>
      </div>
    </div>
  );
}

/** Under a user message that Gemini helped refine: what was asked and answered. */
export function RefinedMarker({ review }: { review: CoachReview }) {
  const [open, setOpen] = useState(false);
  const Icon = open ? ChevronDown : ChevronRight;
  return (
    <div className="coach-marker">
      <button type="button" className="coach-marker-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
        <Sparkles size={12} aria-hidden /> Refined by Gemini <Icon size={12} aria-hidden />
      </button>
      {open && (
        <div className="coach-marker-body">
          <div className="coach-marker-label">You wrote</div>
          <p className="coach-marker-original">{review.original}</p>
          {review.questions.map((q) => {
            const a = review.answers[q.id];
            if (!a) return null;
            const parts = [...a.choices, ...(a.other ? [a.other] : [])];
            return (
              <div key={q.id} className="coach-marker-qa">
                <span className="coach-marker-label">{q.text}</span> {parts.join("; ")}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
