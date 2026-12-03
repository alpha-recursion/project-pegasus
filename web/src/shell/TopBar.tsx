import { useNavigate } from "react-router-dom";
import {
  ChevronsUpDown, Code2, FolderGit2, FolderOpen, FolderPlus, ListPlus, Menu, MessageSquarePlus, Moon, Plus, ScrollText,
  Search, Settings, SquareTerminal, Sun, Laptop, Keyboard,
} from "lucide-react";
import { desktop } from "../lib/desktop";
import { useOpenIn } from "../components/domain/OpenIn";
import { Eye, FolderX, Trash2 } from "lucide-react";
import { useFixes } from "./Fixes";
import { api } from "../api/client";
import { invalidate } from "../api/resource";
import { useToast } from "../components/ui/Toast";
import { Popover, MenuItem, MenuLabel, MenuDivider } from "../components/ui/Popover";
import { IconButton } from "../components/ui/Button";
import { DayNightToggle } from "../components/ui/DayNightToggle";
import { Kbd } from "../components/ui/Badge";
import { useProject } from "./ProjectContext";
import { useShowOrchestration, type Theme } from "./layout";

export function TopBar({
  onToggleSidebar,
  theme,
  onToggleTheme,
  onOpenPalette,
  onRegisterProject,
  onNewChat,
}: {
  onToggleSidebar: () => void;
  theme: Theme;
  onToggleTheme: () => void;
  onOpenPalette: () => void;
  onRegisterProject: () => void;
  onNewChat: () => void;
}) {
  const { project, projects, current, live, overview } = useProject();
  // The same figure the Home screen's "Active" card shows; read, never derived.
  const orchestration = useShowOrchestration();
  const active = orchestration ? overview?.tasks.active ?? 0 : 0;
  const navigate = useNavigate();
  const openIn = useOpenIn();
  const toast = useToast();
  const base = `/p/${encodeURIComponent(project)}`;
  // The project being viewed always shows, even if hidden, so the menu never
  // hides where you are.
  const visible = (projects ?? []).filter((p) => !p.hidden || p.name === project);
  const hidden = (projects ?? []).filter((p) => p.hidden && p.name !== project);
  // Hidden ones included: a missing folder is missing whether or not it is in sight.
  const missing = (projects ?? []).filter((p) => !p.folder_exists);
  const fixes = useFixes();

  const liveLabel =
    live === "live" ? "Live updates connected" : live === "error" ? "Live updates unavailable" : "Reconnecting to live updates…";

  return (
    <header className="topbar">
      <IconButton icon={Menu} label="Toggle sidebar" onClick={onToggleSidebar} className="topbar-toggle" />
      <a
        href={`${base}/home`}
        className="brand"
        onClick={(e) => {
          e.preventDefault();
          navigate(`${base}/home`);
        }}
      >
        <img src="/pegasus-logo.jpg" alt="" width={24} height={24} className="brand-logo" />
        <span className="brand-name">Pegasus</span>
      </a>

      <Popover
        width={320}
        trigger={
          <button type="button" className="project-switcher" aria-label={`Project: ${project}. Switch project`}>
            <span className="project-switcher-name truncate">{project}</span>
            <ChevronsUpDown size={15} strokeWidth={1.7} aria-hidden className="faint" />
          </button>
        }
      >
        <MenuLabel>Projects</MenuLabel>
        {visible.map((p) => (
          <MenuItem
            key={p.id}
            icon={p.folder_exists ? FolderGit2 : FolderX}
            checked={p.name === project}
            hint={
              !p.folder_exists ? (
                <span className="menu-missing">Folder missing</span>
              ) : p.name === project ? undefined : (
                <span className="mono truncate menu-path">{p.default_branch}</span>
              )
            }
            onSelect={() => navigate(`/p/${encodeURIComponent(p.name)}/home`)}
          >
            <span className="menu-two-line">
              <span>{p.name}</span>
              <span className="menu-sub mono truncate" title={p.repo_path}>
                {p.repo_path}
              </span>
            </span>
          </MenuItem>
        ))}
        {hidden.length > 0 && (
          <>
            <MenuDivider />
            <MenuLabel>Hidden</MenuLabel>
            {hidden.map((p) => (
              <MenuItem
                key={p.id}
                icon={Eye}
                hint={<span className="menu-sub">Show</span>}
                onSelect={async () => {
                  try {
                    await api.unhideProject(p.name);
                    invalidate("projects");
                    toast.success(`“${p.name}” is back in the list`);
                  } catch (e) {
                    toast.error("Couldn't show it again", e);
                  }
                }}
              >
                <span className="menu-two-line">
                  <span>{p.name}</span>
                  <span className="menu-sub mono truncate" title={p.repo_path}>{p.repo_path}</span>
                </span>
              </MenuItem>
            ))}
          </>
        )}
        <MenuDivider />
        <MenuItem icon={FolderPlus} onSelect={onRegisterProject}>
          Register a repository
        </MenuItem>
        {current && (
          <MenuItem icon={Trash2} onSelect={() => fixes.removeProjects([current])}>
            Remove “{current.name}”…
          </MenuItem>
        )}
        {missing.length > 0 && (
          <MenuItem icon={FolderX} onSelect={() => fixes.removeProjects(missing, true)}>
            Remove all missing ({missing.length})…
          </MenuItem>
        )}
      </Popover>

      <div className="spacer" />

      <button type="button" className="topbar-search" onClick={onOpenPalette} aria-label="Search and jump (Ctrl K)">
        <Search size={16} strokeWidth={1.6} aria-hidden />
        <span className="topbar-search-text">Search or jump to…</span>
        <Kbd>Ctrl K</Kbd>
      </button>
      <IconButton icon={Search} label="Search (Ctrl K)" onClick={onOpenPalette} className="topbar-search-icon" />

      <Popover
        align="end"
        width={240}
        trigger={<IconButton icon={Plus} label="Create" />}
      >
        <MenuLabel>Create</MenuLabel>
        <MenuItem icon={MessageSquarePlus} onSelect={onNewChat}>
          New chat
        </MenuItem>
        {orchestration && (
          <MenuItem icon={ListPlus} onSelect={() => navigate(`${base}/tasks?new=1`)}>
            New task
          </MenuItem>
        )}
        <MenuDivider />
        <MenuItem icon={FolderPlus} onSelect={onRegisterProject}>
          Register repository
        </MenuItem>
      </Popover>

      <DayNightToggle
        theme={theme}
        onToggle={onToggleTheme}
        className="hide-sm"
      />

      {active > 0 && (
        <button
          type="button"
          className="topbar-running"
          onClick={() => navigate(`${base}/tasks`)}
          aria-label={`${active} active task${active === 1 ? "" : "s"}. Open tasks`}
        >
          <span className="topbar-running-dot" aria-hidden />
          {active} active
        </button>
      )}

      <span className={`live-dot live-${live}`} data-tip={liveLabel} role="status" aria-label={liveLabel} tabIndex={0} />

      <Popover
        align="end"
        width={280}
        trigger={
          <button type="button" className="avatar" aria-label="Workspace menu">
            <Laptop size={17} strokeWidth={1.7} aria-hidden />
          </button>
        }
      >
        <div className="menu-profile">
          <span className="avatar avatar-lg" aria-hidden>
            <Laptop size={19} strokeWidth={1.7} />
          </span>
          <div className="grow">
            <div className="menu-profile-name">Local workspace</div>
            <div className="menu-sub">localhost · no account needed</div>
          </div>
        </div>
        <MenuDivider />
        {current && (
          <MenuItem icon={FolderGit2} onSelect={() => navigate(`${base}/settings/repository`)}>
            <span className="menu-two-line">
              <span>{current.name}</span>
              <span className="menu-sub mono truncate">{current.repo_path}</span>
            </span>
          </MenuItem>
        )}
        {current && desktop?.open && (
          <>
            <MenuItem icon={Code2} onSelect={() => void openIn({ project }, "editor")}>
              Open repository in editor
            </MenuItem>
            <MenuItem icon={FolderOpen} onSelect={() => void openIn({ project }, "folder")}>
              Open repository folder
            </MenuItem>
            <MenuItem icon={SquareTerminal} onSelect={() => void openIn({ project }, "terminal")}>
              Open terminal in repository
            </MenuItem>
          </>
        )}
        <MenuItem icon={Settings} onSelect={() => navigate(`${base}/settings`)}>
          Settings
        </MenuItem>
        <MenuItem icon={ScrollText} onSelect={() => navigate(`${base}/logs`)}>
          Logs
        </MenuItem>
        <MenuItem icon={Keyboard} onSelect={onOpenPalette} hint={<Kbd>Ctrl K</Kbd>}>
          Command palette
        </MenuItem>
        <MenuDivider />
        <MenuItem icon={theme === "dark" ? Sun : Moon} onSelect={onToggleTheme}>
          {theme === "dark" ? "Light theme" : "Dark theme"}
        </MenuItem>
      </Popover>
    </header>
  );
}

