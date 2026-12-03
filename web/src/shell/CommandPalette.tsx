import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useNavigate } from "react-router-dom";
import type { LucideIcon } from "lucide-react";
import { CornerDownLeft, FolderGit2, ListChecks, ListPlus, MessageSquare, MessageSquarePlus, Moon, Search } from "lucide-react";
import { api } from "../api/client";
import { useResource } from "../api/resource";
import { navItems } from "./nav";
import { useProject } from "./ProjectContext";
import { useShowOrchestration } from "./layout";
import { StateBadge } from "../components/ui/Badge";
import type { TaskState } from "../api/types";

interface Cmd {
  id: string;
  group: string;
  label: string;
  sub?: string;
  icon: LucideIcon;
  run: () => void;
  state?: TaskState;
}

export function CommandPalette({
  open,
  onClose,
  onToggleTheme,
  onNewChat,
}: {
  open: boolean;
  onClose: () => void;
  onToggleTheme: () => void;
  onNewChat: () => void;
}) {
  const { project, projects } = useProject();
  const navigate = useNavigate();
  const [q, setQ] = useState("");
  const [index, setIndex] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const orchestration = useShowOrchestration();
  const tasks = useResource(open && orchestration ? `p:${project}:tasks:all` : null, () => api.tasks(project));
  const threads = useResource(open ? `p:${project}:threads:false` : null, () => api.threads(project, false));
  const base = `/p/${encodeURIComponent(project)}`;

  useEffect(() => {
    if (open) {
      setQ("");
      setIndex(0);
      window.setTimeout(() => input.current?.focus(), 10);
    }
  }, [open]);

  const commands = useMemo<Cmd[]>(() => {
    const go = (path: string) => () => navigate(path);
    const out: Cmd[] = [
      { id: "new-chat", group: "Actions", label: "New chat", icon: MessageSquarePlus, run: onNewChat },
      ...(orchestration ? [{ id: "new-task", group: "Actions", label: "New task", icon: ListPlus, run: go(`${base}/tasks?new=1`) }] : []),
      { id: "theme", group: "Actions", label: "Toggle dark theme", icon: Moon, run: onToggleTheme },
      ...navItems(orchestration).map((n) => ({ id: `nav-${n.key}`, group: "Go to", label: n.label, sub: n.description, icon: n.icon, run: go(`${base}/${n.path}`) })),
      ...(orchestration ? tasks.data ?? [] : []).map((t) => ({
        id: `task-${t.ref}`,
        group: "Tasks",
        label: `${t.ref} · ${t.title}`,
        icon: ListChecks,
        state: t.state,
        run: go(`${base}/tasks/${encodeURIComponent(t.ref)}`),
      })),
      ...[...(threads.data ?? [])].sort((a, b) => b.updated_at.localeCompare(a.updated_at)).map((t) => ({
        id: `thread-${t.ref}`,
        group: "Chats",
        label: t.title || "Untitled chat",
        sub: t.ref,
        icon: MessageSquare,
        run: go(`${base}/chat/${encodeURIComponent(t.ref)}`),
      })),
      ...(projects ?? [])
        .filter((p) => p.name !== project)
        .map((p) => ({ id: `proj-${p.id}`, group: "Projects", label: p.name, sub: p.repo_path, icon: FolderGit2, run: go(`/p/${encodeURIComponent(p.name)}/home`) })),
    ];
    const needle = q.trim().toLowerCase();
    // With nothing typed, the most recent chats are what somebody is likely to want.
    if (!needle) {
      const recentChats = out
        .filter((c) => c.group === "Chats")
        .slice(0, 5);
      return out.filter((c) => c.group !== "Tasks" && c.group !== "Chats").concat(recentChats, out.filter((c) => c.group === "Tasks").slice(0, 5));
    }
    return out.filter((c) => `${c.label} ${c.sub ?? ""}`.toLowerCase().includes(needle)).slice(0, 40);
  }, [q, tasks.data, threads.data, projects, project, base, navigate, onNewChat, onToggleTheme, orchestration]);

  useEffect(() => setIndex(0), [q]);
  useEffect(() => {
    list.current?.querySelector(`[data-index="${index}"]`)?.scrollIntoView({ block: "nearest" });
  }, [index]);

  if (!open) return null;

  const pick = (c: Cmd | undefined) => {
    if (!c) return;
    onClose();
    c.run();
  };

  let lastGroup = "";
  return createPortal(
    <div className="scrim scrim-palette" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="palette" role="dialog" aria-modal="true" aria-label="Command palette">
        <div className="palette-input">
          <Search size={18} strokeWidth={1.6} aria-hidden className="faint" />
          <input
            ref={input}
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder={orchestration ? "Search chats, screens, tasks and projects" : "Search chats, screens and projects"}
            aria-label="Search"
            onKeyDown={(e) => {
              if (e.key === "Escape") onClose();
              else if (e.key === "ArrowDown") {
                e.preventDefault();
                setIndex((i) => Math.min(commands.length - 1, i + 1));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setIndex((i) => Math.max(0, i - 1));
              } else if (e.key === "Enter") {
                e.preventDefault();
                pick(commands[index]);
              }
            }}
          />
        </div>
        <div className="palette-list" ref={list} role="listbox">
          {commands.length === 0 && <div className="palette-empty">No matches for “{q}”.</div>}
          {commands.map((c, i) => {
            const header = c.group !== lastGroup ? c.group : null;
            lastGroup = c.group;
            return (
              <div key={c.id}>
                {header && <div className="palette-group">{header}</div>}
                <button
                  type="button"
                  role="option"
                  aria-selected={i === index}
                  data-index={i}
                  className={`palette-item${i === index ? " is-active" : ""}`}
                  onMouseMove={() => setIndex(i)}
                  onClick={() => pick(c)}
                >
                  <c.icon size={17} strokeWidth={1.6} aria-hidden className="palette-icon" />
                  <span className="grow truncate">
                    {c.label}
                    {c.sub && <span className="palette-sub"> {c.sub}</span>}
                  </span>
                  {c.state && <StateBadge state={c.state} />}
                  {i === index && <CornerDownLeft size={14} className="faint" aria-hidden />}
                </button>
              </div>
            );
          })}
        </div>
      </div>
    </div>,
    document.body,
  );
}
