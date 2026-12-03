/**
 * The three things a screen can be, drawn one way each.
 *
 * `EmptyState` already existed and was used on four screens; the other two
 * states had no component at all, so every screen invented its own - or, far
 * more often, drew nothing and let loading look identical to empty. Phase 0
 * gave the data three states; this is what those three states look like.
 *
 * They live together because the decision between them is one decision. A file
 * per state would let the next person add a fourth presentation for "loading,
 * but slowly" without noticing there were already three.
 */

export function LoadingState({ label }: { label?: string }) {
  return (
    /* `role="status"` and `aria-live="polite"` rather than a bare spinner: a
       screen reader otherwise announces nothing at all between the click and
       the content, which is exactly the interval this exists to describe. */
    <div className="async-state" role="status" aria-live="polite">
      <span className="act-spinner" aria-hidden="true" />
      <span className="async-state-text">{label ?? "Loading…"}</span>
    </div>
  );
}

export function ErrorState({
  message,
  onRetry,
}: {
  message: string;
  /** Omitted only where nothing can be retried. A failure with no way out is
   *  the banner this codebase already shipped once and had to fix. */
  onRetry?: () => void;
}) {
  return (
    <div className="async-state is-error" role="alert">
      <p className="async-state-text">{message}</p>
      {onRetry && (
        <button type="button" className="async-state-retry" onClick={onRetry}>
          Retry
        </button>
      )}
    </div>
  );
}
