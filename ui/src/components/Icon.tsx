/**
 * The icon set.
 *
 * There was no icon system before this: the dashboard used emoji characters as
 * icons, which look different on every platform, cannot inherit colour, sit on
 * an unpredictable baseline, and are read aloud by screen readers as their
 * Unicode names ("envelope", "file folder") in the middle of a sentence.
 *
 * These are drawn on a 16x16 grid with a 1.4 stroke, matching the weight of the
 * text they sit beside, and they take `currentColor` so a badge or a button
 * colours its icon by colouring itself. They are decorative by default -
 * `aria-hidden` - because in every current use the adjacent text already says
 * what the icon means. Pass a `title` only where an icon stands alone.
 *
 * Geometry follows Lucide's conventions so a real dependency can replace this
 * file later without every call site changing shape.
 */

export type IconName =
  | "mail"
  | "folder"
  | "folder-open"
  | "file"
  | "file-text"
  | "alert-triangle"
  | "check"
  | "shield"
  | "shield-off"
  | "refresh"
  | "pencil"
  | "more"
  | "arrow-up"
  | "close"
  | "search"
  | "plus"
  | "chevron-left"
  | "chevron-right"
  | "chevron-down"
  | "panel-collapse"
  | "message"
  | "sparkle"
  | "circle"
  | "spinner"
  | "corner-down-left"
  | "square"
  | "panel-right"
  | "menu"
  | "arrow-left"
  | "arrow-right"
  | "pin"
  | "settings"
  | "activity"
  | "graph"
  | "database"
  | "layers"
  | "code"
  | "book"
  | "sliders"
  | "plug"
  | "upload"
  | "globe"
  | "paperclip"
  | "folder-plus"
  | "terminal"
  | "git-branch"
  | "monitor"
  | "gauge"
  | "list-check"
  | "user"
  | "chevron-up"
  | "archive"
  | "trash"
  | "copy"
  | "expand"
  | "lightbulb";

const PATHS: Record<IconName, React.ReactNode> = {
  mail: (
    <>
      <rect x="1.5" y="3.5" width="13" height="9" rx="1.5" />
      <path d="m2 4.5 6 4.5 6-4.5" />
    </>
  ),
  folder: <path d="M1.75 4.25h4l1.5 2h6.5a1 1 0 0 1 1 1v5.5a1 1 0 0 1-1 1H2.75a1 1 0 0 1-1-1V4.25Z" />,
  "folder-open": (
    <>
      <path d="M1.75 12.75V4.25h4l1.5 2h5.5a1 1 0 0 1 1 1v1" />
      <path d="M1.75 12.75 3.9 8.5h11.35l-2.15 4.25H1.75Z" strokeLinejoin="round" />
    </>
  ),
  file: <path d="M4 1.75h5L12.25 5v9.25h-8.5V1.75Z" strokeLinejoin="round" />,
  "file-text": (
    <>
      <path d="M4 1.75h5L12.25 5v9.25h-8.5V1.75Z" strokeLinejoin="round" />
      <path d="M5.75 8h4.5M5.75 10.5h4.5" />
    </>
  ),
  "alert-triangle": (
    <>
      <path d="M8 1.75 15 14H1L8 1.75Z" strokeLinejoin="round" />
      <path d="M8 6v3.5" />
      <circle cx="8" cy="11.6" r="0.85" fill="currentColor" stroke="none" />
    </>
  ),
  check: <path d="m3 8.5 3.5 3.5L13 5" />,
  shield: <path d="M8 1.75l5 1.75v4.2c0 3-2.1 5.2-5 6.55-2.9-1.35-5-3.55-5-6.55V3.5L8 1.75Z" strokeLinejoin="round" />,
  "shield-off": (
    <>
      <path d="M8 1.75l5 1.75v4.2c0 3-2.1 5.2-5 6.55-2.9-1.35-5-3.55-5-6.55V3.5L8 1.75Z" strokeLinejoin="round" />
      <path d="M2.5 2.5l11 11" />
    </>
  ),
  refresh: (
    <>
      <path d="M13.5 7a5.5 5.5 0 1 0-1.4 4.3" />
      <path d="M13.75 3.25v3.5h-3.5" strokeLinejoin="round" />
    </>
  ),
  pencil: (
    <>
      <path d="M11.4 2.6a1.4 1.4 0 0 1 2 2L5.6 12.4l-2.85.85.85-2.85 7.8-7.8Z" strokeLinejoin="round" />
    </>
  ),
  more: (
    <>
      <circle cx="3.25" cy="8" r="1.1" fill="currentColor" stroke="none" />
      <circle cx="8" cy="8" r="1.1" fill="currentColor" stroke="none" />
      <circle cx="12.75" cy="8" r="1.1" fill="currentColor" stroke="none" />
    </>
  ),
  copy: (
    <>
      <rect x="5.25" y="5.25" width="8.5" height="8.5" rx="1.6" />
      <path d="M10.75 5.25V3.85c0-.88-.72-1.6-1.6-1.6H3.85c-.88 0-1.6.72-1.6 1.6v5.3c0 .88.72 1.6 1.6 1.6h1.4" />
    </>
  ),
  lightbulb: (
    <>
      <path d="M5.9 11.2c0-1.3-2.15-2.3-2.15-4.95a4.25 4.25 0 0 1 8.5 0c0 2.65-2.15 3.65-2.15 4.95" strokeLinejoin="round" />
      <path d="M6 13.25h4M6.6 11.2h2.8" />
    </>
  ),
  expand: (
    <>
      <path d="M9.5 2.5h4v4M13.5 2.5l-5 5M6.5 13.5h-4v-4M2.5 13.5l5-5" strokeLinejoin="round" />
    </>
  ),
  "arrow-up": <path d="M8 13V3m0 0L4 7m4-4 4 4" strokeLinejoin="round" />,
  close: <path d="M4 4l8 8M12 4l-8 8" />,
  search: (
    <>
      <circle cx="7" cy="7" r="4.4" />
      <path d="m10.4 10.4 3.1 3.1" />
    </>
  ),
  plus: <path d="M8 3.2v9.6M3.2 8h9.6" />,
  "chevron-left": <path d="M9.5 4 5.5 8l4 4" strokeLinejoin="round" />,
  "chevron-right": <path d="M6.5 4l4 4-4 4" strokeLinejoin="round" />,
  "chevron-down": <path d="M4 6.5 8 10.5l4-4" strokeLinejoin="round" />,
  /* A chevron against a bar: "fold this panel away", not "go back". */
  "panel-collapse": (
    <>
      <path d="M9.5 4 5.5 8l4 4" />
      <path d="M12.5 3v10" />
    </>
  ),
  message: <path d="M13.75 9.5a1.5 1.5 0 0 1-1.5 1.5H5.5L2.25 13.5V4a1.5 1.5 0 0 1 1.5-1.5h8.5a1.5 1.5 0 0 1 1.5 1.5v5.5Z" strokeLinejoin="round" />,
  sparkle: <path d="M8 2.25 9.4 6.6 13.75 8 9.4 9.4 8 13.75 6.6 9.4 2.25 8 6.6 6.6 8 2.25Z" strokeLinejoin="round" />,
  circle: <circle cx="8" cy="8" r="4" />,
  /* An open arc, so a CSS rotation reads as motion. */
  spinner: <path d="M8 1.6a6.4 6.4 0 1 1-6.4 6.4" />,
  "corner-down-left": (
    <>
      <path d="M13 3v4.5a2 2 0 0 1-2 2H3.5" />
      <path d="M6.5 6.5 3.5 9.5l3 3" strokeLinejoin="round" />
    </>
  ),
  square: <rect x="4" y="4" width="8" height="8" rx="1.5" />,
  /* A frame with its right column partitioned off: "the panel on that side",
     which is what the control toggles. */
  "panel-right": (
    <>
      <rect x="1.75" y="2.75" width="12.5" height="10.5" rx="1.5" />
      <path d="M10 2.75v10.5" />
    </>
  ),
  /* ── Sidebar chrome ──────────────────────────────────────────────────────
     Added for the persistent side panel: its toolbar, its nav rows and the
     pin affordance. Same 16x16 grid and 1.4 stroke as everything above, so a
     nav row's icon weighs the same as the label beside it. */
  menu: <path d="M2.25 4.25h11.5M2.25 8h8.5M2.25 11.75h11.5" />,
  "arrow-left": <path d="M13 8H3m0 0 4-4M3 8l4 4" strokeLinejoin="round" />,
  "arrow-right": <path d="M3 8h10m0 0-4-4m4 4-4 4" strokeLinejoin="round" />,
  pin: (
    <>
      <path d="M9.9 1.9 14.1 6.1l-2.2.6-1 1 .5 3-1.3.5-5.2-5.2.5-1.3 3 .5 1-1 .5-2.3Z" strokeLinejoin="round" />
      <path d="M5.9 10.1 2.3 13.7" />
    </>
  ),
  settings: (
    <>
      <circle cx="8" cy="8" r="2.1" />
      <path d="M8 1.75v1.6M8 12.65v1.6M14.25 8h-1.6M3.35 8h-1.6M12.42 3.58l-1.13 1.13M4.71 11.29l-1.13 1.13M12.42 12.42l-1.13-1.13M4.71 4.71 3.58 3.58" />
    </>
  ),
  activity: <path d="M1.75 8h3l2-4.75L9.5 12.5l1.9-4.5h2.85" strokeLinejoin="round" />,
  graph: (
    <>
      <circle cx="4" cy="4" r="2" />
      <circle cx="12" cy="7" r="2" />
      <circle cx="5.5" cy="12.25" r="2" />
      <path d="M5.8 5.1 10.2 6.2M10.9 8.7 7 11.1" />
    </>
  ),
  database: (
    <>
      <ellipse cx="8" cy="3.75" rx="5.25" ry="2" />
      <path d="M2.75 3.75v8.5c0 1.1 2.35 2 5.25 2s5.25-.9 5.25-2v-8.5" />
      <path d="M2.75 8c0 1.1 2.35 2 5.25 2s5.25-.9 5.25-2" />
    </>
  ),
  layers: (
    <>
      <path d="M8 1.75 14.25 5 8 8.25 1.75 5 8 1.75Z" strokeLinejoin="round" />
      <path d="m1.75 8 6.25 3.25L14.25 8M1.75 11l6.25 3.25L14.25 11" strokeLinejoin="round" />
    </>
  ),
  code: <path d="m5.5 5-3 3 3 3M10.5 5l3 3-3 3" strokeLinejoin="round" />,
  book: (
    <>
      <path d="M2.25 3.25A1.5 1.5 0 0 1 3.75 1.75H13v10.5H3.75a1.5 1.5 0 0 0-1.5 1.5v-10.5Z" strokeLinejoin="round" />
      <path d="M2.25 13.75a1.5 1.5 0 0 1 1.5-1.5H13" />
    </>
  ),
  /* ── Composer, account and status ────────────────────────────────────────
     Each of these names a capability that exists: an attachment that really
     attaches, a branch read from git, a plan window read from the CLI. An icon
     for something the product cannot do would be the worst kind of decoration,
     so there is none here. */
  sliders: (
    <>
      <path d="M3 2.75v3.5M3 9.75v3.5M8 2.75v6.5M8 12.75v.5M13 2.75v1.5M13 7.75v5.5" />
      <circle cx="3" cy="8" r="1.5" />
      <circle cx="8" cy="11" r="1.5" />
      <circle cx="13" cy="6" r="1.5" />
    </>
  ),
  plug: (
    <>
      <path d="M6 1.75v3.5M10 1.75v3.5" />
      <path d="M3.75 5.25h8.5v2.5a4.25 4.25 0 0 1-4.25 4.25 4.25 4.25 0 0 1-4.25-4.25v-2.5Z" strokeLinejoin="round" />
      <path d="M8 12v2.25" />
    </>
  ),
  upload: <path d="M8 12V3m0 0L4.75 6.25M8 3l3.25 3.25M2.75 13.25h10.5" strokeLinejoin="round" />,
  globe: (
    <>
      <circle cx="8" cy="8" r="6.25" />
      <path d="M1.9 8h12.2M8 1.75c1.6 1.8 2.5 4 2.5 6.25S9.6 12.45 8 14.25C6.4 12.45 5.5 10.25 5.5 8s.9-4.45 2.5-6.25Z" />
    </>
  ),
  paperclip: (
    <path
      d="M12.75 7.5 7.6 12.65a3 3 0 0 1-4.25-4.25l5.5-5.5a2 2 0 0 1 2.83 2.83l-5.4 5.4a1 1 0 0 1-1.42-1.42l4.9-4.9"
      strokeLinejoin="round"
    />
  ),
  "folder-plus": (
    <>
      <path d="M1.75 4.25h4l1.5 2h6.5a1 1 0 0 1 1 1v5.5a1 1 0 0 1-1 1H2.75a1 1 0 0 1-1-1V4.25Z" strokeLinejoin="round" />
      <path d="M8 8.75v3.5M6.25 10.5h3.5" />
    </>
  ),
  terminal: <path d="M3.25 4.5 6.5 8l-3.25 3.5M8.25 11.5h4.5" strokeLinejoin="round" />,
  "git-branch": (
    <>
      <circle cx="4.5" cy="3.75" r="1.75" />
      <circle cx="4.5" cy="12.25" r="1.75" />
      <circle cx="11.5" cy="5.75" r="1.75" />
      <path d="M4.5 5.5v5M11.5 7.5c0 2-1.4 3-3.5 3.25" />
    </>
  ),
  monitor: (
    <>
      <rect x="1.75" y="2.75" width="12.5" height="8.5" rx="1.25" />
      <path d="M5.5 14h5M8 11.25V14" />
    </>
  ),
  gauge: (
    <>
      <path d="M2.25 11.5a6.25 6.25 0 1 1 11.5 0" strokeLinejoin="round" />
      <path d="M8 11.25 10.75 6.5" />
    </>
  ),
  "list-check": (
    <>
      <path d="m1.9 4.5 1.35 1.35L5.6 3.5M1.9 11l1.35 1.35L5.6 10" strokeLinejoin="round" />
      <path d="M7.75 5h6.5M7.75 11.5h6.5" />
    </>
  ),
  user: (
    <>
      <circle cx="8" cy="5.5" r="2.5" />
      <path d="M3 13.5a5 5 0 0 1 10 0" strokeLinejoin="round" />
    </>
  ),
  "chevron-up": <path d="M4 9.5 8 5.5l4 4" strokeLinejoin="round" />,
  archive: (
    <>
      <rect x="1.75" y="2.75" width="12.5" height="3" rx="0.75" />
      <path d="M3 5.75v6.5a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1v-6.5" />
      <path d="M6.5 8.75h3" />
    </>
  ),
  trash: (
    <>
      <path d="M2.75 4.25h10.5M6.25 4.25V2.75h3.5v1.5" strokeLinejoin="round" />
      <path d="M4.25 4.25 4.9 13a1 1 0 0 0 1 .95h4.2a1 1 0 0 0 1-.95l.65-8.75" strokeLinejoin="round" />
    </>
  ),
};

/**
 * The icon scale.
 *
 * Call sites used to pass integers, and there were ten of them - 9, 10, 11, 12,
 * 13, 14, 15, 16, 17 and 22 - which is not a scale, it is whatever each icon
 * happened to need beside whatever text it happened to sit next to. Five steps
 * now, named, so an icon in a chip and an icon in a button are the same size
 * because they are the same step rather than because two people picked 13.
 *
 * `xs` is for a dense badge, `sm` beside body text, `md` beside a control's
 * label, `lg` for an icon that stands alone, `xl` for display type.
 */
export type IconSize = "xs" | "sm" | "md" | "lg" | "xl";

const SIZES: Record<IconSize, number> = {
  xs: 11,
  sm: 13,
  md: 15,
  lg: 18,
  xl: 22,
};

interface IconProps {
  name: IconName;
  /** A step on the scale. Omitted, the icon is 1em and scales with its text -
   *  which is the right answer more often than a number is. A raw number is
   *  still accepted for the rare icon that has to match a measured box. */
  size?: IconSize | number;
  className?: string;
  /** Supplying a title makes the icon meaningful to assistive tech, not decorative. */
  title?: string;
}

export function Icon({ name, size, className, title }: IconProps) {
  const px = typeof size === "string" ? SIZES[size] : size;
  return (
    <svg
      className={`icon ${className ?? ""}`.trim()}
      width={px ?? "1em"}
      height={px ?? "1em"}
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.4"
      strokeLinecap="round"
      role={title ? "img" : undefined}
      aria-hidden={title ? undefined : true}
      focusable="false"
    >
      {title && <title>{title}</title>}
      {PATHS[name]}
    </svg>
  );
}
