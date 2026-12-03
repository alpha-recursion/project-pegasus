/**
 * The demoted breaker notice.
 *
 * This used to be a full-width alarm reading "Scheduling is halted - 5
 * consecutive failed runs", and it was the first thing on the first screen. The
 * problem was proportion, not accuracy: a safety limit doing exactly its job
 * made the entire application look broken, and a person's first read of Pegasus
 * was of something in trouble rather than something with work in it.
 *
 * So it stays - the fact matters and hiding it would be worse - but as one line
 * that names what happened in the user's terms and links to where it can be
 * dealt with. It is `role="status"`, not `role="alert"`: nothing is on fire, and
 * a screen reader should not interrupt for it.
 */

import { Link } from "react-router-dom";
import type { Overview } from "../api";
import { Icon } from "./Icon";

export function StatusStrip({ overview }: { overview: Overview | null }) {
  if (!overview?.budget.scheduling_halted) return null;
  const { consecutive_failures: failures } = overview.budget;

  return (
    <div className="status-strip" role="status">
      <Icon name="alert-triangle" className="status-strip-icon" size="md" />

      <span className="status-strip-text">
        <strong>
          {failures} task{failures === 1 ? "" : "s"} failed in a row
        </strong>
        {" — nothing new starts until a run succeeds or you clear the breaker."}
      </span>

      <span className="spacer" />
      <Link className="status-strip-link" to="/settings">
        Review
      </Link>
    </div>
  );
}

