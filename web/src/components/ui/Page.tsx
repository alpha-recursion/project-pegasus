import type { ReactNode } from "react";

/** The standard content column: centred, capped width, page gutter. */
export function Page({ children, wide, narrow }: { children: ReactNode; wide?: boolean; narrow?: boolean }) {
  return <div className={`page${wide ? " page-wide" : ""}${narrow ? " page-narrow" : ""}`}>{children}</div>;
}
