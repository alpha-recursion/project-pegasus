/**
 * The task-state chip. No screen defines its own state styling.
 *
 * It shows the human label by default and keeps the raw state name in the
 * tooltip, which is the compromise the whole UI runs on: the orchestrator's
 * twenty-three states all stay distinct, but an enum name is never the first
 * thing a person has to read. Pass `raw` where the exact value matters more than
 * the sentence - a filter chip, or a developer-mode listing.
 */

import { presentation } from "../lifecycle";

interface StateChipProps {
  state: string;
  /** Show the enum name instead of the human label. */
  raw?: boolean;
}

export function StateChip({ state, raw = false }: StateChipProps) {
  const { label, tone } = presentation(state);
  return (
    <span
      className={`state-chip tone-${tone} ${state.toLowerCase()}`}
      title={raw ? label : state}
    >
      {raw ? state : label}
    </span>
  );
}
