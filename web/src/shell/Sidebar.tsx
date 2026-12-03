import { NavLink, useMatch } from "react-router-dom";
import { MessageSquarePlus } from "lucide-react";
import { api } from "../api/client";
import { useResource } from "../api/resource";
import { ThreadList } from "../screens/chat/ThreadList";
import { NAV_CHATS, NAV_FOOTER, NAV_ORCHESTRATION, NAV_TOP, type NavItem } from "./nav";
import { useProject } from "./ProjectContext";
import { useShowOrchestration, type SidebarMode } from "./layout";
import { TierSwitch } from "./TierSwitch";

/*
 * Chat-first, like Claude Code Desktop: New chat and Home at the top, the
 * chats themselves filling the middle, and a short footer. The rail cannot fit
 * a list of titles, so it shows a Chats icon in the list's place.
 */
export function Sidebar({
  mode,
  open,
  onNavigate,
  onNewChat,
}: {
  mode: SidebarMode;
  open: boolean;
  onNavigate: () => void;
  onNewChat: () => void;
}) {
  const { project, attention } = useProject();
  const orchestration = useShowOrchestration();
  const memory = useResource(`p:${project}:memory-badge`, () => api.memory(project), { interval: 30000, staleMs: 10000 });
  const thread = useMatch("/p/:project/chat/:thread")?.params.thread;
  const badges: Record<string, number> = {
    attention: orchestration ? attention?.length ?? 0 : 0,
    proposals: memory.data?.proposals.length ?? 0,
  };
  const rail = mode === "rail";
  const base = `/p/${encodeURIComponent(project)}`;

  const item = (n: NavItem) => {
    const count = n.badge ? badges[n.badge] : 0;
    return (
      <NavLink
        key={n.key}
        to={`${base}/${n.path}`}
        end={n.key === "chat" ? false : undefined}
        className={({ isActive }) => `nav-item${isActive ? " is-active" : ""}`}
        onClick={onNavigate}
        data-tip={rail ? n.label : undefined}
        data-tip-side="right"
        aria-label={rail ? `${n.label}${count ? `, ${count} pending` : ""}` : undefined}
      >
        <n.icon size={17} strokeWidth={1.7} aria-hidden className="nav-icon" />
        {!rail && <span className="nav-label">{n.label}</span>}
        {count > 0 &&
          (rail ? (
            <span className="nav-dot" aria-hidden />
          ) : (
            <span className={`nav-badge${n.badge === "attention" ? " is-hot" : ""}`}>{count}</span>
          ))}
      </NavLink>
    );
  };

  return (
    <>
      {mode === "drawer" && open && <div className="scrim scrim-nav" onClick={onNavigate} />}
      <nav
        className={`sidebar sidebar-${mode}${mode === "drawer" && open ? " is-open" : ""}`}
        aria-label="Primary"
        aria-hidden={mode === "drawer" && !open ? true : undefined}
      >
        <div className="sidebar-top">
          <TierSwitch rail={rail} />
          <button
            type="button"
            className="nav-item nav-new-chat"
            onClick={() => {
              onNavigate();
              onNewChat();
            }}
            data-tip={rail ? "New chat" : undefined}
            data-tip-side="right"
            aria-label={rail ? "New chat" : undefined}
          >
            <MessageSquarePlus size={17} strokeWidth={1.7} aria-hidden className="nav-icon" />
            {!rail && <span className="nav-label">New chat</span>}
          </button>
          {NAV_TOP.map(item)}
          {rail && item(NAV_CHATS)}
        </div>

        {rail ? (
          <div className="sidebar-spacer" />
        ) : (
          <div className="sidebar-chats">
            <div className="nav-group-label">Chats</div>
            <ThreadList project={project} activeRef={thread} onNew={onNewChat} onNavigate={onNavigate} variant="sidebar" />
          </div>
        )}

        {orchestration && (
          <div className="sidebar-orch nav-group">
            {rail ? <div className="nav-group-rule" aria-hidden /> : <div className="nav-group-label">{NAV_ORCHESTRATION.label}</div>}
            {NAV_ORCHESTRATION.items.map(item)}
          </div>
        )}

        <div className="sidebar-foot">{NAV_FOOTER.map(item)}</div>
      </nav>
    </>
  );
}
