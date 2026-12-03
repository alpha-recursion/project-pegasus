/**
 * The composer — "What do you want to build?"
 *
 * This is the piece the dashboard was missing. Every other surface answered a
 * question about work that already existed; nothing invited any. A developer
 * arriving at Pegasus should be able to say what they want in the first thing
 * they see, which is the interaction model Claude Code and Codex both lead with.
 *
 * It no longer carries its own page-sized heading. The screen says what it is
 * once, in the screen header above; a second H1 under it made the Tasks screen
 * read as two pages stacked.
 *
 * It deliberately does *not* create the task. Scope, context, risk and budgets
 * are what make a task runnable, and inventing them from one sentence would
 * produce a task that cannot start - or worse, one scoped wider than the person
 * meant. So this carries the sentence to the composer that owns those fields.
 * Progressive disclosure: one input here, the full form one step later.
 */

import { useState } from "react";
import { useNavigate } from "react-router-dom";

export function WorkComposer({ project }: { project: string | null }) {
  const navigate = useNavigate();
  const [draft, setDraft] = useState("");

  function submit() {
    const objective = draft.trim();
    navigate(objective ? `/tasks/new?objective=${encodeURIComponent(objective)}` : "/tasks/new");
  }

  return (
    <section className="composer" aria-label="Describe new work">
      <div className="composer-box">
        <label className="sr-only" htmlFor="composer-input">
          Describe the work you want done
        </label>
        <textarea
          id="composer-input"
          className="composer-input"
          value={draft}
          placeholder="Ask your agents to build, fix, review…"
          rows={2}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={(event) => {
            // Ctrl/Cmd+Enter submits. Plain Enter inserts a newline, because an
            // objective is often more than one line and losing it to a stray
            // keypress is the more annoying failure.
            if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
              event.preventDefault();
              submit();
            }
          }}
        />

        <div className="composer-foot">
          <span className="small muted">
            Next you'll choose which files it may change.
          </span>
          <span className="spacer" />
          <button
            type="button"
            className="act act-primary"
            onClick={submit}
            disabled={!project}
            title={project ? undefined : "Register a project first"}
          >
            Continue
          </button>
        </div>
      </div>
    </section>
  );
}

