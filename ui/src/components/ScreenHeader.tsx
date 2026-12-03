/**
 * The title band every screen gets.
 *
 * The shell used to carry a header strip with the project name in it, and the
 * tab bar said which screen you were on. Both are gone - navigation lives in the
 * side panel now - so a screen that renders straight into a table says nothing
 * about what it is. Two of them did exactly that, and one hand-styled its own
 * heading inline, which is how three screens end up with three type scales.
 *
 * One component, so there is one answer.
 */

import type { ReactNode } from "react";

export function ScreenHeader({
  title,
  subtitle,
  actions,
}: {
  title: string;
  /** One line on what the screen answers. Optional, because a few screens are
   *  self-evident and a subtitle that restates the title is noise. */
  subtitle?: string;
  /** Controls that belong to the screen as a whole, right-aligned. */
  actions?: ReactNode;
}) {
  return (
    <header className="screen-head">
      <div className="screen-head-text">
        <h1 className="screen-title">{title}</h1>
        {subtitle && <p className="screen-subtitle">{subtitle}</p>}
      </div>
      {actions && <div className="screen-head-actions">{actions}</div>}
    </header>
  );
}
