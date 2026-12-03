/**
 * The one place loading and failure are drawn.
 *
 * Five screens modelled a single data state and drew the other two as an empty
 * table: switching to a project with nine tasks said "No work yet" until the
 * fetch landed, and a failed read said the same thing with a banner somewhere
 * else. Both are the UI asserting something the backend never established.
 *
 * The switch lives at the route boundary rather than inside each screen, so a
 * screen's props keep meaning "this is loaded" and there is one answer to what
 * waiting looks like instead of five. The header is rendered here too, because
 * a screen that loses its title while it loads is a frame that moves under the
 * person reading it - the thing this whole pass is trying to stop.
 *
 * Phase 2 replaces the two bodies below with the shared state primitives. What
 * it must not replace is where the decision is made.
 */

import type { ReactNode } from "react";
import type { AsyncData } from "../async";
import { ScreenHeader } from "./ScreenHeader";
import { LoadingState, ErrorState } from "./StateViews";

export function Async<T>({
  data,
  onRetry,
  title,
  subtitle,
  loadingLabel,
  children,
}: {
  data: AsyncData<T>;
  /** Re-read. One function, owned by the shell; see [async.ts](../async.ts). */
  onRetry?: () => void;
  /** The screen's own header, so the frame is identical in all three states.
   *  Omitted for a screen that draws its own. */
  title?: string;
  subtitle?: string;
  /** What is being waited on, named. "Loading…" on six screens tells nobody
   *  which read is slow when one of them is. */
  loadingLabel?: string;
  children: (value: T) => ReactNode;
}) {
  if (data.status === "ready") return <>{children(data.value)}</>;

  const header = title ? <ScreenHeader title={title} subtitle={subtitle} /> : null;

  if (data.status === "loading") {
    return (
      <>
        {header}
        <LoadingState label={loadingLabel} />
      </>
    );
  }

  /* A failure gets a way out. The banner that shipped could only be read: it
     stated the problem over a blank screen with nothing to press, so the only
     recovery anybody found was reloading the page. */
  return (
    <>
      {header}
      <ErrorState message={data.message} onRetry={onRetry} />
    </>
  );
}
