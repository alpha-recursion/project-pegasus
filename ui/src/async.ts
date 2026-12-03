/**
 * The three states a read can be in, so no screen has to guess.
 *
 * `Task[]` and `AttentionRow[]` could only say "empty". A project that has nine
 * tasks and a project whose fetch has not come back yet both arrived as `[]`,
 * and every screen drew the same "No work yet" over both - the UI asserting
 * something the backend had not established, which is the one thing this pass
 * exists to stop. `null` had the same problem one level up: it meant "not asked
 * yet" on first load and "asked and failed" after an error, and the routes that
 * wrote `graph ? <GraphScreen/> : null` rendered a blank column for both.
 *
 * Retry is deliberately *not* a member of the union. It is one function -
 * re-read the open project - owned by the shell, and copying it into seven
 * pieces of state would make every resource a new object identity on every
 * render for a closure they all share. It is passed beside the data instead.
 */

export type AsyncData<T> =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; value: T };

export const loading = <T,>(): AsyncData<T> => ({ status: "loading" });
export const ready = <T,>(value: T): AsyncData<T> => ({ status: "ready", value });
export const failed = <T,>(message: string): AsyncData<T> => ({ status: "error", message });

/**
 * The value, or null while it is not there.
 *
 * For the screens that have not yet been taught the three states. It collapses
 * loading and error back into one absence, which is exactly the defect above -
 * so it is a bridge, not a pattern, and every call site that uses it is one
 * that still owes a loading state.
 */
export function valueOf<T>(data: AsyncData<T>): T | null {
  return data.status === "ready" ? data.value : null;
}
