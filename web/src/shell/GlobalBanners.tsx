import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Banner } from "../components/ui/Feedback";
import { Button } from "../components/ui/Button";
import { api } from "../api/client";
import { useResource } from "../api/resource";
import { useProject } from "./ProjectContext";
import { useFixes } from "./Fixes";
import { useShowOrchestration } from "./layout";
import { FolderSearch } from "lucide-react";

/**
 * Conditions that change what a person can do anywhere in the app. Each one
 * says what is wrong and offers the one action that fixes it.
 */
export function GlobalBanners() {
  const { project, current, overview, live, liveError } = useProject();
  const navigate = useNavigate();
  const fixes = useFixes();
  const base = `/p/${encodeURIComponent(project)}`;
  // The breaker and agent registration concern tasks only; with the
  // orchestration screens hidden they would point at screens nobody is shown.
  const orchestration = useShowOrchestration();
  const agents = useResource(orchestration ? `p:${project}:agents` : null, () => api.agents(project));

  // A socket blip under a few seconds is not worth a banner.
  const [showOffline, setShowOffline] = useState(false);
  useEffect(() => {
    if (live === "live" || live === "connecting") {
      setShowOffline(false);
      return;
    }
    const t = window.setTimeout(() => setShowOffline(true), 3000);
    return () => window.clearTimeout(t);
  }, [live]);

  const budget = overview?.budget;
  const exhausted = budget?.providers.filter((p) => p.exhausted) ?? [];
  const noAgents = orchestration && agents.data !== undefined && agents.data.length === 0;

  return (
    <div className="banners">
      {current && !current.folder_exists && (
        <Banner
          tone="danger"
          action={
            <Button variant="primary" size="sm" icon={FolderSearch} onClick={() => fixes.locateFolder(current)}>
              Locate folder…
            </Button>
          }
        >
          <strong>This project's folder is missing.</strong> Pegasus can't find <span className="mono">{current.repo_path}</span>, so
          chats and tasks here can't run. Point it at the new location, or hide the project.
        </Banner>
      )}
      {showOffline && (
        <Banner tone="info">
          {live === "error" ? (
            <>
              Live updates are unavailable{liveError ? `: ${liveError}` : ""}. The page still loads, but won't refresh by itself.
            </>
          ) : (
            <>Live updates paused. Reconnecting to the backend…</>
          )}
        </Banner>
      )}
      {orchestration && budget?.scheduling_halted && (
        <Banner
          tone="danger"
          action={
            <Button variant="primary" size="sm" onClick={() => navigate(`${base}/schedule`)}>
              Review breaker
            </Button>
          }
        >
          <strong>Scheduling is halted.</strong> {budget.halt_reason ?? "The failure breaker tripped."}
        </Banner>
      )}
      {exhausted.length > 0 && !(orchestration && budget?.scheduling_halted) && (
        <Banner
          tone="warn"
          action={
            <Button size="sm" onClick={() => navigate(`${base}/insights`)}>
              View insights
            </Button>
          }
        >
          Daily budget reached for <span className="mono">{exhausted.map((p) => p.name).join(", ")}</span>. Work on other accounts
          continues.
        </Banner>
      )}
      {noAgents && (
        <Banner
          tone="warn"
          action={
            <Button variant="primary" size="sm" onClick={() => navigate(`${base}/agents?register=1`)}>
              Register an agent
            </Button>
          }
        >
          No coding agents are registered, so tasks can't run yet. Chat still works.
        </Banner>
      )}
    </div>
  );
}
