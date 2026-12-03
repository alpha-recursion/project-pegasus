import type { ReactNode } from "react";
import type { LucideIcon } from "lucide-react";

/** Page title row: icon + title + one-line description, actions on the right. */
export function PageHeader({
  icon: Icon,
  title,
  description,
  actions,
  meta,
}: {
  icon: LucideIcon;
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  meta?: ReactNode;
}) {
  return (
    <header className="page-header">
      <div className="page-header-main">
        <h1 className="page-title">
          <Icon size={20} strokeWidth={1.6} aria-hidden className="page-title-icon" />
          <span className="truncate">{title}</span>
          {meta}
        </h1>
        {description && <p className="page-desc">{description}</p>}
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </header>
  );
}

export function Section({
  icon: Icon,
  title,
  description,
  actions,
  children,
  id,
}: {
  icon?: LucideIcon;
  title: ReactNode;
  description?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
  id?: string;
}) {
  return (
    <section className="section" id={id}>
      <div className="section-head">
        <div className="grow">
          <h2 className="section-title">
            {Icon && <Icon size={17} strokeWidth={1.6} aria-hidden />}
            {title}
          </h2>
          {description && <p className="section-desc">{description}</p>}
        </div>
        {actions && <div className="section-actions">{actions}</div>}
      </div>
      {children}
    </section>
  );
}

export function Card({
  children,
  className,
  padded = true,
  interactive,
  onClick,
  title,
  icon: Icon,
  actions,
}: {
  children: ReactNode;
  className?: string;
  padded?: boolean;
  interactive?: boolean;
  onClick?: () => void;
  title?: ReactNode;
  icon?: LucideIcon;
  actions?: ReactNode;
}) {
  const cls = `card${padded ? "" : " card-flush"}${interactive ? " card-interactive" : ""}${className ? ` ${className}` : ""}`;
  const head = title ? (
    <div className="card-head">
      <h3 className="card-title">
        {Icon && <Icon size={17} strokeWidth={1.6} aria-hidden />}
        {title}
      </h3>
      {actions && <div className="card-actions">{actions}</div>}
    </div>
  ) : null;
  if (interactive && onClick) {
    return (
      <button type="button" className={cls} onClick={onClick}>
        {head}
        {children}
      </button>
    );
  }
  return (
    <div className={cls}>
      {head}
      {children}
    </div>
  );
}

/** The value is the thing people scan for, so it is the largest element. */
export function StatCard({
  label,
  value,
  sub,
  icon: Icon,
  tone,
  onClick,
}: {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  icon?: LucideIcon;
  tone?: "accent" | "danger" | "success" | "warn";
  onClick?: () => void;
}) {
  const body = (
    <>
      <div className="stat-top">
        <span className="stat-label">{label}</span>
        {Icon && (
          <span className={`stat-icon${tone ? ` stat-icon-${tone}` : ""}`}>
            <Icon size={16} strokeWidth={1.7} aria-hidden />
          </span>
        )}
      </div>
      <div className="stat-value tabular">{value}</div>
      {sub && <div className="stat-sub">{sub}</div>}
    </>
  );
  return onClick ? (
    <button type="button" className="card stat card-interactive" onClick={onClick}>
      {body}
    </button>
  ) : (
    <div className="card stat">{body}</div>
  );
}

/** Label/value pairs; values carry the weight. */
export function KeyValues({ items }: { items: [ReactNode, ReactNode][] }) {
  return (
    <dl className="kv">
      {items.map(([k, v], i) => (
        <div className="kv-row" key={i}>
          <dt>{k}</dt>
          <dd>{v}</dd>
        </div>
      ))}
    </dl>
  );
}
