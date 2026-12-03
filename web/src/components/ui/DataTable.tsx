import { useState, type ReactNode } from "react";
import { SlidersHorizontal } from "lucide-react";
import { Button } from "./Button";
import { useMedia } from "../../shell/layout";

export interface Column<T> {
  key: string;
  header: ReactNode;
  render: (row: T) => ReactNode;
  width?: number | string;
  align?: "left" | "right";
  /** Hidden below this width; the column is secondary. */
  hideBelow?: "md" | "lg";
  /** Shown as the card title on phones. */
  primary?: boolean;
}

/**
 * A table on wide screens, stacked cards on phones. Rows are links when
 * `onRowClick` is given, and reachable by keyboard.
 */
export function DataTable<T>({
  columns,
  rows,
  rowKey,
  onRowClick,
  empty,
  dense,
  rowClassName,
}: {
  columns: Column<T>[];
  rows: T[];
  rowKey: (row: T) => string | number;
  onRowClick?: (row: T) => void;
  empty?: ReactNode;
  dense?: boolean;
  rowClassName?: (row: T) => string | undefined;
}) {
  if (!rows.length && empty) return <>{empty}</>;
  return (
    <div className="table-wrap">
      <table className={`table${dense ? " table-dense" : ""}${onRowClick ? " table-clickable" : ""}`}>
        <thead>
          <tr>
            {columns.map((c) => (
              <th
                key={c.key}
                style={{ width: c.width, textAlign: c.align }}
                className={c.hideBelow ? `hide-below-${c.hideBelow}` : undefined}
              >
                {c.header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr
              key={rowKey(row)}
              className={rowClassName?.(row)}
              onClick={onRowClick ? () => onRowClick(row) : undefined}
              onKeyDown={
                onRowClick
                  ? (e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        onRowClick(row);
                      }
                    }
                  : undefined
              }
              tabIndex={onRowClick ? 0 : undefined}
            >
              {columns.map((c) => (
                <td
                  key={c.key}
                  style={{ textAlign: c.align }}
                  data-label={typeof c.header === "string" ? c.header : undefined}
                  className={[c.hideBelow ? `hide-below-${c.hideBelow}` : "", c.primary ? "td-primary" : ""].join(" ").trim() || undefined}
                >
                  {c.render(row)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/**
 * A left facet panel, like the reference's Visibility / Deployment cards.
 * Below 1024px it collapses behind a "Filters" button so the list stays in view.
 */
export function FilterPanel({ children, active = 0 }: { children: ReactNode; active?: number }) {
  const narrow = useMedia("(max-width: 1023px)");
  const [open, setOpen] = useState(false);
  if (!narrow) return <aside className="filters">{children}</aside>;
  return (
    <div className="filters-narrow">
      <Button icon={SlidersHorizontal} onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        Filters{active ? ` · ${active}` : ""}
      </Button>
      {open && <aside className="filters">{children}</aside>}
    </div>
  );
}

export function FilterGroup({ title, children, action }: { title: string; children: ReactNode; action?: ReactNode }) {
  return (
    <div className="filter-group">
      <div className="filter-group-head">
        <span>{title}</span>
        {action}
      </div>
      {children}
    </div>
  );
}
