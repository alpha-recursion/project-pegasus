/** Reusable empty state — communicates system health, not merely empty data. */

import { Link } from "react-router-dom";

interface EmptyStateProps {
  title: string;
  description?: string;
  linkText?: string;
  linkTo?: string;
  meta?: string;
}

export function EmptyState({ title, description, linkText, linkTo, meta }: EmptyStateProps) {
  return (
    <div className="empty-state">
      <div className="empty-title">{title}</div>
      {description && <div className="empty-description">{description}</div>}
      <div className="empty-meta">
        {meta && <span>{meta}</span>}
        {linkText && linkTo && (
          <>
            {meta && <span>·</span>}
            <Link to={linkTo}>{linkText}</Link>
          </>
        )}
      </div>
    </div>
  );
}
