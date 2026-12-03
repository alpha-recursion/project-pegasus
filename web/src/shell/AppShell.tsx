import { useCallback, useEffect, useState } from "react";
import { Outlet, useLocation, useNavigate, useParams } from "react-router-dom";
import { ProjectProvider } from "./ProjectContext";
import { FixesProvider } from "./Fixes";
import { TopBar } from "./TopBar";
import { Sidebar } from "./Sidebar";
import { GlobalBanners } from "./GlobalBanners";
import { CommandPalette } from "./CommandPalette";
import { RegisterProjectDialog } from "./RegisterProjectDialog";
import { useSidebar, useTheme } from "./layout";
import { useAnyLoading } from "../api/resource";

export function AppShell() {
  const { project = "" } = useParams();
  return (
    <ProjectProvider project={project}>
      <FixesProvider>
        <Shell project={project} />
      </FixesProvider>
    </ProjectProvider>
  );
}

function Shell({ project }: { project: string }) {
  const sidebar = useSidebar();
  const [theme, toggleTheme] = useTheme();
  const [palette, setPalette] = useState(false);
  const [registering, setRegistering] = useState(false);
  const navigate = useNavigate();
  const location = useLocation();
  const loading = useAnyLoading();
  const bleed = /\/(chat|settings)(\/|$)/.test(location.pathname);

  // A new chat is Home's composer: nothing is stored until a first message is
  // sent, so pressing New chat repeatedly leaves no empty chats behind.
  const newChat = useCallback(() => {
    navigate(`/p/${encodeURIComponent(project)}/home`);
    window.requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>(".composer-input")?.focus());
  }, [project, navigate]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPalette((o) => !o);
      }
      if ((e.ctrlKey || e.metaKey) && e.key === "\\") {
        e.preventDefault();
        sidebar.toggle();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [sidebar]);

  // Close the mobile drawer on navigation.
  useEffect(() => sidebar.setDrawerOpen(false), [location.pathname]); // eslint-disable-line react-hooks/exhaustive-deps

  return (
    <div className={`app sidebar-is-${sidebar.mode}`}>
      <div className={`top-progress${loading ? " is-active" : ""}`} aria-hidden />
      <TopBar
        onToggleSidebar={sidebar.toggle}
        theme={theme}
        onToggleTheme={toggleTheme}
        onOpenPalette={() => setPalette(true)}
        onRegisterProject={() => setRegistering(true)}
        onNewChat={newChat}
      />
      <div className="app-body">
        <Sidebar
          mode={sidebar.mode}
          open={sidebar.drawerOpen}
          onNavigate={() => sidebar.setDrawerOpen(false)}
          onNewChat={newChat}
        />
        <main className={`content${bleed ? " content-bleed" : ""}`} id="main">
          <GlobalBanners />
          <Outlet context={{ newChat, toggleSidebar: sidebar.toggle, sidebarMode: sidebar.mode }} />
        </main>
      </div>
      <CommandPalette open={palette} onClose={() => setPalette(false)} onToggleTheme={toggleTheme} onNewChat={newChat} />
      <RegisterProjectDialog open={registering} onClose={() => setRegistering(false)} />
    </div>
  );
}
