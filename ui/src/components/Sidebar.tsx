/**
 * The app's side panel.
 *
 * Three things used to be spread across three places: a header band carrying
 * the project selector, a tab strip carrying the six surfaces, and a thread
 * rail that existed only while `/chat` was open. Navigating away from chat took
 * the conversation list off the screen, which is the wrong way round for a
 * product whose front door is the conversation - the thread you are reading is
 * the thing you come back to, and a tab strip is not where it lives.
 *
 * So the navigation moved *into* the rail. One column now answers the three
 * questions in the order they get asked: which project, which surface, which
 * conversation. It is mounted by the shell, not by a route, so the list is
 * present on Tasks and Graph exactly as it is on Chat.
 *
 * Every control here does the thing its label says. The plan rows are the CLI's
 * own figures through `/api/usage/plan`, the account line is what the agent
 * probe actually found on this machine, and the project rows switch the project
 * the whole shell is reading. Nothing is drawn for a capability that does not
 * exist, because a control that cannot act is how somebody learns not to trust
 * the ones that can.
 */

import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import { NavLink, useNavigate } from "react-router-dom";
import type { Project } from "../api";
import { Icon, type IconName } from "./Icon";
import { CommandPalette } from "./CommandPalette";
import { useThreads } from "../context/ThreadsContext";
import { usePlanUsage, usageTone, resetLabel } from "../usage";
import { usePanelState } from "../panelstate";

/**
 * The surfaces, as they were in the tab strip.
 *
 * Same paths, same order, same meaning - the strip is gone but every URL it
 * pointed at still resolves, because renaming them would break bookmarks to buy
 * nothing. Settings leaves the primary group and joins the footer, where a
 * preference belongs; the secondary group below holds the machinery.
 */
const PRIMARY: { path: string; label: string; icon: IconName; count?: "tasks" }[] = [
  { path: "/chat", label: "Chat", icon: "message" },
  { path: "/tasks", label: "Tasks", icon: "list-check", count: "tasks" },
  { path: "/activity", label: "Activity", icon: "activity" },
  { path: "/graph", label: "Graph", icon: "graph" },
  { path: "/memory", label: "Memory", icon: "database" },
];

/** Behind "More": the machinery. Present, reachable, and not in the way of the
 *  five surfaces somebody uses hourly. */
const SECONDARY: { path: string; label: string; icon: IconName; count?: "attention" }[] = [
  { path: "/attention", label: "Needs approval", icon: "alert-triangle", count: "attention" },
  { path: "/blocked", label: "Blocked", icon: "shield-off" },
  { path: "/agents", label: "Agents", icon: "plug" },
  { path: "/settings/system", label: "System", icon: "book" },
  { path: "/logs", label: "Logs", icon: "file-text" },
];

/** How many threads a project group shows before it asks. A conversation from
 *  three weeks ago is found through search, not by scrolling past it. */
const VISIBLE_THREADS = 12;

interface SidebarProps {
  projects: Project[];
  project: string | null;
  onSelectProject: (name: string) => void;
  onAddProject: () => void;
  repoPath?: string;
  taskCount: number;
  attentionCount: number;
  connected: boolean;
  /** What the agent probe found on this machine.
   *
   *  Three values, because there are three states and two of them used to
   *  render identically: `undefined` means the probe has not been read yet,
   *  `null` means it was read and found nothing, and an object is a real
   *  account. Collapsing the first two made every page load announce "No agent
   *  registered" for as long as the first fetch took. */
  account: { email: string | null; organization: string | null } | null | undefined;
  developerMode: boolean;
  onToggleDeveloperMode: () => void;
  collapsed: boolean;
  onToggleCollapsed: () => void;
}

export function Sidebar({
  projects,
  project,
  onSelectProject,
  onAddProject,
  repoPath,
  taskCount,
  attentionCount,
  connected,
  account,
  developerMode,
  onToggleDeveloperMode,
  collapsed,
  onToggleCollapsed,
}: SidebarProps) {
  const navigate = useNavigate();
  const { threads, active, setActive, startThread, pinned, isPinned, togglePin, renameThread, deleteThread } =
    useThreads();
  const [showMore, setShowMore] = useState(false);
  const [showAllThreads, setShowAllThreads] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [projectOpen, setProjectOpen] = useState(true);

  useEffect(() => setProjectOpen(true), [project]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen(true);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  /** Opening a conversation is two acts - select it, and be on the surface that
   *  shows it. Doing only the first from `/graph` selects a thread nobody can
   *  see. */
  const openThread = useCallback(
    (ref: string) => {
      setActive(ref);
      navigate("/chat");
    },
    [setActive, navigate],
  );

  const newThread = useCallback(async () => {
    const ref = await startThread();
    if (ref) navigate("/chat");
  }, [startThread, navigate]);

  const pinnedThreads = useMemo(
    () => threads.filter((row) => pinned.includes(row.ref)),
    [threads, pinned],
  );

  const recent = useMemo(
    () => threads.filter((row) => !pinned.includes(row.ref)),
    [threads, pinned],
  );

  const shown = showAllThreads ? recent : recent.slice(0, VISIBLE_THREADS);
  const others = projects.filter((row) => row.name !== project);

  return (
    <>
      <CommandPalette
        isOpen={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        threads={threads}
        onSelectThread={openThread}
        onNewConversation={newThread}
        onNavigate={(path) => navigate(path)}
        onRegisterProject={onAddProject}
      />

      <aside className={`side ${collapsed ? "is-collapsed" : ""}`}>
        {/* Window chrome, not navigation: collapse, search, and the two history
            steps a browser back button would give a native app. */}
        <div className="side-tools">
          {/* Pegasus brand logo */}
          <img
            src="/pegasus-logo.jpg"
            alt="Pegasus"
            className="side-logo"
          />

          <button
            type="button"
            className="side-tool"
            onClick={onToggleCollapsed}
            aria-label={collapsed ? "Expand side panel" : "Collapse side panel"}
            aria-expanded={!collapsed}
            title={collapsed ? "Expand side panel" : "Collapse side panel"}
          >
            <Icon name="menu" size="md" />
          </button>
          <button
            type="button"
            className="side-tool"
            onClick={() => setPaletteOpen(true)}
            aria-label="Search conversations"
            title="Search conversations (Ctrl+K)"
          >
            <Icon name="search" size="md" />
          </button>
          <button
            type="button"
            className="side-tool"
            onClick={() => navigate(-1)}
            aria-label="Back"
            title="Back"
          >
            <Icon name="arrow-left" size="md" />
          </button>
          <button
            type="button"
            className="side-tool"
            onClick={() => navigate(1)}
            aria-label="Forward"
            title="Forward"
          >
            <Icon name="arrow-right" size="md" />
          </button>

          <span className="side-tools-spacer" />

          {/* The developer switch, drawn as the pair it is: the conversation
              view, or the machinery underneath it. */}
          <div className="side-toggle" role="group" aria-label="View mode">
            <button
              type="button"
              className={`side-toggle-half ${developerMode ? "" : "is-on"}`}
              onClick={() => developerMode && onToggleDeveloperMode()}
              aria-pressed={!developerMode}
              title="Conversation view"
            >
              <Icon name="message" size="md" />
            </button>
            <button
              type="button"
              className={`side-toggle-half ${developerMode ? "is-on" : ""}`}
              onClick={() => !developerMode && onToggleDeveloperMode()}
              aria-pressed={developerMode}
              title="Developer view: run detail, diffs and the system log"
            >
              <Icon name="code" size="md" />
            </button>
          </div>
        </div>

        <div className="side-scroll">
          <button type="button" className="side-new" onClick={newThread}>
            <Icon name="plus" size="md" />
            <span className="side-link-label">New</span>
            <kbd className="side-kbd">⌘N</kbd>
          </button>

          {/* The navigation, moved here from the tab strip. */}
          <nav className="side-nav" aria-label="Main">
            {PRIMARY.map((item) => (
              <NavLink
                key={item.path}
                to={item.path}
                className={({ isActive }) => `side-link ${isActive ? "is-active" : ""}`}
                title={item.label}
              >
                <Icon name={item.icon} size="md" />
                <span className="side-link-label">{item.label}</span>
                {item.count === "tasks" && taskCount > 0 && (
                  <span className="side-count">{taskCount}</span>
                )}
              </NavLink>
            ))}

            <button
              type="button"
              className="side-link side-more"
              onClick={() => setShowMore((value) => !value)}
              aria-expanded={showMore}
            >
              <Icon name={showMore ? "chevron-down" : "chevron-right"} size="md" />
              <span className="side-link-label">More</span>
              {!showMore && attentionCount > 0 && (
                <span className="side-count is-warn">{attentionCount}</span>
              )}
            </button>

            {showMore &&
              SECONDARY.map((item) => (
                <NavLink
                  key={item.path}
                  to={item.path}
                  className={({ isActive }) =>
                    `side-link is-sub ${isActive ? "is-active" : ""}`
                  }
                  title={item.label}
                >
                  <Icon name={item.icon} size="md" />
                  <span className="side-link-label">{item.label}</span>
                  {item.count === "attention" && attentionCount > 0 && (
                    <span className="side-count is-warn">{attentionCount}</span>
                  )}
                </NavLink>
              ))}
          </nav>

          {pinnedThreads.length > 0 && (
            <section className="side-group">
              <div className="side-group-head">
                <span className="side-group-title">Pinned</span>
              </div>
              {pinnedThreads.map((thread) => (
                <ThreadRowButton
                  key={thread.ref}
                  threadRef={thread.ref}
                  label={thread.title || thread.ref}
                  active={thread.ref === active}
                  pinned
                  onOpen={() => openThread(thread.ref)}
                  onPin={() => togglePin(thread.ref)}
                  onRename={(title) => renameThread(thread.ref, title)}
                  onDelete={() => deleteThread(thread.ref)}
                />
              ))}
            </section>
          )}

          {/* This project's conversations. */}
          <section className="side-group">
            <div className="side-group-head">
              <button
                type="button"
                className="side-group-toggle"
                onClick={() => setProjectOpen((value) => !value)}
                aria-expanded={projectOpen}
                title={repoPath ?? project ?? ""}
              >
                <Icon name={projectOpen ? "chevron-down" : "chevron-right"} size="sm" />
                <span className="side-group-title">{project ?? "No project"}</span>
                {repoPath && <span className="side-group-path">· {repoPath}</span>}
              </button>
              <NavLink
                to="/settings"
                className="side-group-btn"
                aria-label="Project settings"
                title="Project settings"
              >
                <Icon name="sliders" size="sm" />
              </NavLink>
              <button
                type="button"
                className="side-group-btn"
                onClick={newThread}
                aria-label="New conversation in this project"
                title="New conversation"
              >
                <Icon name="plus" size="sm" />
              </button>
            </div>

            {projectOpen && (
              <>
                {shown.map((thread) => (
                  <ThreadRowButton
                    key={thread.ref}
                    threadRef={thread.ref}
                    label={thread.title || thread.ref}
                    active={thread.ref === active}
                    pinned={isPinned(thread.ref)}
                    onOpen={() => openThread(thread.ref)}
                    onPin={() => togglePin(thread.ref)}
                    onRename={(title) => renameThread(thread.ref, title)}
                    onDelete={() => deleteThread(thread.ref)}
                  />
                ))}
                {recent.length === 0 && (
                  <p className="side-empty">No conversations yet.</p>
                )}
                {recent.length > shown.length && (
                  <button
                    type="button"
                    className="side-showmore"
                    onClick={() => setShowAllThreads(true)}
                  >
                    Show {recent.length - shown.length} more
                  </button>
                )}
              </>
            )}
          </section>

          {/* The other registered repositories. Selecting one switches the whole
              shell to it - the threads, the tasks and the socket - because a
              project is the scope everything below is read against. */}
          {others.length > 0 && (
            <div className="side-group-head">
              <span className="side-group-title">Other projects</span>
            </div>
          )}
          {others.map((row) => (
            <button
              key={row.id}
              type="button"
              className="side-project"
              onClick={() => onSelectProject(row.name)}
              title={row.repo_path}
            >
              <Icon name="folder" size="sm" />
              <span className="side-project-name">{row.name}</span>
            </button>
          ))}

          <button type="button" className="side-add-project" onClick={onAddProject}>
            <Icon name="plus" size="sm" />
            <span className="side-link-label">Register repository</span>
          </button>
        </div>

        {/* One panel per CLI subscription. Both are always drawn, whichever
            model the composer happens to have selected: these are account
            limits, not a property of the current conversation, and a quota that
            disappears when you switch model is one somebody assumes they still
            have room under. Each reads its own CLI independently, so one being
            unsigned-in leaves the other showing real figures. */}
        <PlanRows provider="claude_code" vendor="Claude" />
        <PlanRows provider="gemini_cli" vendor="Gemini" />

        {/* Who and where, plus the one honest piece of live state: whether the
            event socket is attached. A dashboard that has silently stopped
            listening looks exactly like a quiet project. */}
        <AccountRow
          account={account}
          project={project}
          projects={projects}
          connected={connected}
          onSelectProject={onSelectProject}
          onAddProject={onAddProject}
        />
      </aside>
    </>
  );
}

/**
 * Plan consumption, two rows.
 *
 * The same figures the inspector shows, through the same reader: these are the
 * CLI's own percentages, not a ratio computed from tokens. When it cannot
 * answer, the block says so and stays - a limit that silently disappears is one
 * somebody assumes they still have room under.
 */
function PlanRows({ provider, vendor }: { provider: string; vendor: string }) {
  const [open, setOpen] = usePanelState(`pegasus.usage.${provider}`);
  // Collapsed panels read nothing: see `usePlanUsage`. Expanding fetches.
  const { usage, error, loading, reload } = usePlanUsage(provider, open);

  /* The vendor alone is the heading. It was "Your usage limits · Claude · pro",
     which wrapped onto three lines in a 240px rail and repeated the same four
     words above every panel - so the part that differed was the part pushed off
     the end. The plan tier stays, but only once the panel is open. */
  const head = (
    <header className="side-usage-head">
      <button
        type="button"
        className="side-usage-toggle"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        aria-label={`${open ? "Hide" : "Show"} ${vendor} usage limits`}
      >
        <Icon name={open ? "chevron-down" : "chevron-right"} size="sm" />
        <span className="side-usage-title">{vendor}</span>
        {open && usage?.plan && <span className="side-usage-plan">{usage.plan}</span>}
      </button>
      {open && (
        <button
          type="button"
          className="side-usage-refresh"
          onClick={() => void reload(true)}
          disabled={loading}
          aria-label={`Refresh ${vendor} plan usage`}
          title="Refresh"
        >
          <Icon name="refresh" size="sm" />
        </button>
      )}
    </header>
  );

  if (!open) {
    return (
      <section className="side-usage is-collapsed" aria-label={`${vendor} plan usage`}>
        {head}
      </section>
    );
  }

  if (!usage && loading) {
    return (
      <section className="side-usage" aria-label={`${vendor} plan usage`}>
        {head}
        <span className="side-usage-skeleton" />
        <span className="side-usage-skeleton" />
      </section>
    );
  }

  /* Both of the cases below used to `return null`, against what the comment
     above this function already said: a failed refresh emptied the block, and
     because the refresh control went with it there was no way back short of
     reloading the page. The block stays and reports what it knows - including
     that it knows nothing - and keeps the control that retries. */
  if (error) {
    return (
      <section className="side-usage" aria-label={`${vendor} plan usage`}>
        {head}
        <p className="side-usage-note">Could not read plan usage.</p>
        <p className="side-usage-note is-detail">{error}</p>
      </section>
    );
  }

  if (!usage?.available) {
    return (
      <section className="side-usage" aria-label={`${vendor} plan usage`}>
        {head}
        <p className="side-usage-note">Not connected.</p>
        {usage?.reason && <p className="side-usage-note is-detail">{usage.reason}</p>}
      </section>
    );
  }

  return (
    <section className="side-usage" aria-label={`${vendor} plan usage`}>
      {head}

      {usage.windows.map((w) => {
        const known = w.percent_used != null;
        const pct = w.percent_used ?? 0;
        return (
          <div className="side-usage-row" key={w.key}>
            <div className="side-usage-line">
              <span className="side-usage-label">{w.label}</span>
              {/* "Unavailable", never 0%: a percentage the CLI could not report
                  is not a percentage of zero. */}
              <span className={`side-usage-pct ${known ? "" : "is-unknown"}`}>
                {known ? `${Math.round(pct)}%` : "n/a"}
              </span>
            </div>
            <div
              className={`side-usage-bar is-${usageTone(w.percent_used)}`}
              role={known ? "meter" : undefined}
              aria-label={known ? `${w.label} consumed` : undefined}
              aria-valuenow={known ? Math.round(pct) : undefined}
              aria-valuemin={0}
              aria-valuemax={100}
            >
              {known && (
                <span
                  style={{
                    "--usage-progress": Math.max(pct, 1.5) / 100,
                  } as CSSProperties}
                />
              )}
            </div>
            <span className="side-usage-reset">{resetLabel(w.resets_at, w.resets_text)}</span>
          </div>
        );
      })}
    </section>
  );
}

/**
 * The account line and its menu.
 *
 * The name and organization are what `pegasus agent discover` actually found on
 * this machine - the same probe the Agents screen reads - so an unregistered
 * installation says "No agent registered" instead of showing a plausible
 * placeholder.
 */
function AccountRow({
  account,
  project,
  projects,
  connected,
  onSelectProject,
  onAddProject,
}: {
  account: { email: string | null; organization: string | null } | null | undefined;
  project: string | null;
  projects: Project[];
  connected: boolean;
  onSelectProject: (name: string) => void;
  onAddProject: () => void;
}) {
  const [open, setOpen] = useState(false);
  const wrap = useRef<HTMLDivElement>(null);

  // Same dismissal contract as every other menu here: click away, or Escape.
  useEffect(() => {
    if (!open) return;
    const away = (event: MouseEvent) => {
      if (wrap.current && !wrap.current.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);

  const known = account !== undefined;
  const name = known
    ? (account?.email?.split("@")[0] ?? "No agent registered")
    : "Checking…";
  const initials = (account?.email ?? project ?? "AI").slice(0, 2).toUpperCase();

  return (
    <div className="side-foot" ref={wrap}>
      <button
        type="button"
        className="side-account"
        onClick={() => setOpen((value) => !value)}
        aria-haspopup="menu"
        aria-expanded={open}
        title={account?.organization ? `${name} · ${account.organization}` : name}
      >
        <span className="side-avatar" aria-hidden="true">{initials}</span>
        <span className="side-foot-text">
          <span className={`side-foot-name ${known ? "" : "is-pending"}`}>{name}</span>
          <span className="side-foot-sub">
            {account?.organization ?? project ?? "no project"}
          </span>
        </span>
        <Icon name={open ? "chevron-up" : "chevron-down"} size="sm" />
      </button>

      <span
        className={`side-live ${connected ? "is-live" : ""}`}
        title={
          connected
            ? "Attached to the event log"
            : "Reconnecting to the event log - runs may be happening unseen"
        }
      >
        <span className="side-live-dot" aria-hidden="true" />
        <span className="visually-hidden">{connected ? "Live" : "Reconnecting"}</span>
      </span>

      {open && (
        <div className="side-menu" role="menu">
          <p className="side-menu-label">Projects</p>
          {projects.map((row) => (
            <button
              key={row.id}
              type="button"
              role="menuitemradio"
              aria-checked={row.name === project}
              className={`side-menu-item ${row.name === project ? "is-on" : ""}`}
              onClick={() => {
                onSelectProject(row.name);
                setOpen(false);
              }}
            >
              <Icon name="folder" size="sm" />
              <span>{row.name}</span>
              {row.name === project && <Icon name="check" size="sm" />}
            </button>
          ))}
          <div className="side-menu-sep" />
          <button
            type="button"
            role="menuitem"
            className="side-menu-item"
            onClick={() => {
              onAddProject();
              setOpen(false);
            }}
          >
            <Icon name="folder-plus" size="sm" />
            <span>Register repository…</span>
          </button>
          <NavLink to="/agents" role="menuitem" className="side-menu-item" onClick={() => setOpen(false)}>
            <Icon name="plug" size="sm" />
            <span>Agents &amp; providers</span>
          </NavLink>
          <NavLink to="/settings" role="menuitem" className="side-menu-item" onClick={() => setOpen(false)}>
            <Icon name="settings" size="sm" />
            <span>Settings</span>
          </NavLink>
        </div>
      )}
    </div>
  );
}

/**
 * One conversation.
 *
 * A single ⋮ button appears on hover and opens a small dropdown that holds
 * every action: Pin/Unpin, Rename, and Delete. Using one button instead of
 * two keeps the row within the sidebar's overflow-x bounds — the previous
 * two-button layout (pin + more) was wider than the visible rail.
 *
 * Rename commits on Enter or blur; Escape cancels. Delete shows a confirm
 * label on the first click and fires on the second, so a misclick cannot
 * remove a conversation.
 */
function ThreadRowButton({
  threadRef: _threadRef,
  label,
  active,
  pinned,
  onOpen,
  onPin,
  onRename,
  onDelete,
}: {
  threadRef?: string;
  label: string;
  active: boolean;
  pinned: boolean;
  onOpen: () => void;
  onPin: () => void;
  onRename?: (title: string) => Promise<void>;
  onDelete?: () => Promise<void>;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [renameValue, setRenameValue] = useState("");
  const [confirmDelete, setConfirmDelete] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);

  // Close menu on outside click or Escape.
  useEffect(() => {
    if (!menuOpen) return;
    const away = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuOpen(false);
        setConfirmDelete(false);
      }
    };
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setMenuOpen(false);
        setConfirmDelete(false);
      }
    };
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", escape);
    };
  }, [menuOpen]);

  // Focus + select-all when rename mode activates.
  useEffect(() => {
    if (renaming && inputRef.current) {
      inputRef.current.select();
    }
  }, [renaming]);

  const cancelledRef = useRef(false);

  const startRename = () => {
    cancelledRef.current = false;
    setRenameValue(label);
    setRenaming(true);
    setMenuOpen(false);
  };

  const commitRename = async () => {
    if (cancelledRef.current) {
      cancelledRef.current = false;
      return;
    }
    setRenaming(false);
    const trimmed = renameValue.trim();
    if (trimmed && trimmed !== label && onRename) {
      await onRename(trimmed);
    }
  };

  const cancelRename = () => {
    cancelledRef.current = true;
    setRenaming(false);
    setRenameValue("");
  };

  return (
    <div className={`side-thread ${active ? "is-active" : ""} ${pinned ? "is-pinned" : ""}`}>
      {renaming ? (
        <input
          ref={inputRef}
          className="side-thread-rename-input"
          value={renameValue}
          onChange={(e) => setRenameValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") { e.preventDefault(); void commitRename(); }
            if (e.key === "Escape") { e.preventDefault(); cancelRename(); }
          }}
          onBlur={() => void commitRename()}
          aria-label="Rename conversation"
        />
      ) : (
        <button type="button" className="side-thread-open" onClick={onOpen} title={label}>
          <span className="side-thread-dot" aria-hidden="true" />
          <span className="side-thread-title">{label}</span>
        </button>
      )}

      {/* Single ⋮ button replaces the old standalone pin button so only one
          icon ever needs to fit inside the row's clipped width. */}
      {!renaming && (
        <div className="side-thread-menu-wrap" ref={menuRef}>
          <button
            type="button"
            className="side-thread-more"
            onClick={() => { setMenuOpen((v) => !v); setConfirmDelete(false); }}
            aria-label="More options"
            title="More options"
            aria-expanded={menuOpen}
          >
            <Icon name="more" size="sm" />
          </button>

          {menuOpen && (
            <div className="side-thread-dropdown" role="menu">
              <button
                type="button"
                role="menuitem"
                className={`side-thread-dropdown-item ${pinned ? "is-on" : ""}`}
                onClick={() => { onPin(); setMenuOpen(false); }}
              >
                <Icon name="pin" size="sm" />
                <span>{pinned ? "Unpin" : "Pin"}</span>
              </button>

              {onRename && (
                <button
                  type="button"
                  role="menuitem"
                  className="side-thread-dropdown-item"
                  onClick={startRename}
                >
                  <Icon name="pencil" size="sm" />
                  <span>Rename</span>
                </button>
              )}

              {onDelete && (
                <button
                  type="button"
                  role="menuitem"
                  className={`side-thread-dropdown-item is-danger ${confirmDelete ? "is-confirm" : ""}`}
                  onClick={() => {
                    if (confirmDelete) {
                      setMenuOpen(false);
                      setConfirmDelete(false);
                      void onDelete();
                    } else {
                      setConfirmDelete(true);
                    }
                  }}
                >
                  <Icon name="trash" size="sm" />
                  <span>{confirmDelete ? "Confirm delete" : "Delete"}</span>
                </button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

