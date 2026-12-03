import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { api, wsUrl } from "../api/client";
import { invalidate, useResource } from "../api/resource";
import type { ActivityEvent, AttentionItem, Overview, Project, ProjectEvent } from "../api/types";

export type LiveStatus = "connecting" | "live" | "reconnecting" | "error";

interface ProjectCtx {
  project: string;
  projects: Project[] | undefined;
  current: Project | undefined;
  overview: Overview | undefined;
  attention: AttentionItem[] | undefined;
  live: LiveStatus;
  liveError: string | null;
  /** Newest first; the socket's tail, not a full history. */
  recentEvents: ActivityEvent[];
}

const Ctx = createContext<ProjectCtx | null>(null);

/**
 * Owns the project socket. `tick` replaces the overview; `events` means other
 * processes changed durable state, so every project resource is invalidated
 * (throttled) and re-read - nothing is patched locally.
 */
export function ProjectProvider({ project, children }: { project: string; children: ReactNode }) {
  const projects = useResource("projects", api.projects);
  const polledOverview = useResource(`p:${project}:overview`, () => api.overview(project), { interval: 15000 });
  const attention = useResource(`p:${project}:attention`, () => api.attention(project));
  const [liveOverview, setLiveOverview] = useState<Overview | undefined>();
  const [live, setLive] = useState<LiveStatus>("connecting");
  const [liveError, setLiveError] = useState<string | null>(null);
  const [recentEvents, setRecentEvents] = useState<ActivityEvent[]>([]);
  const lastInvalidate = useRef(0);
  const pending = useRef<number | null>(null);

  useEffect(() => {
    setLiveOverview(undefined);
    setRecentEvents([]);
    let socket: WebSocket | null = null;
    let closed = false;
    let attempt = 0;
    let retry: number | null = null;

    const scheduleInvalidate = () => {
      const since = Date.now() - lastInvalidate.current;
      if (since > 1500) {
        lastInvalidate.current = Date.now();
        invalidate(`p:${project}:`);
      } else if (pending.current === null) {
        pending.current = window.setTimeout(() => {
          pending.current = null;
          lastInvalidate.current = Date.now();
          invalidate(`p:${project}:`);
        }, 1500 - since);
      }
    };

    const connect = () => {
      socket = new WebSocket(wsUrl(`/api/ws/${encodeURIComponent(project)}`));
      socket.onopen = () => {
        attempt = 0;
        setLive("live");
        setLiveError(null);
      };
      socket.onmessage = (msg) => {
        let data: ProjectEvent;
        try {
          data = JSON.parse(msg.data);
        } catch {
          return;
        }
        if (data.type === "snapshot") {
          setLiveOverview(data.overview);
          setRecentEvents([...data.events].reverse());
        } else if (data.type === "tick") {
          setLiveOverview(data.overview);
        } else if (data.type === "events") {
          setRecentEvents((all) => [...[...data.events].reverse(), ...all].slice(0, 100));
          scheduleInvalidate();
        } else if (data.type === "error") {
          setLiveError(data.detail);
          setLive("error");
          closed = true;
        }
      };
      socket.onclose = () => {
        if (closed) return;
        setLive("reconnecting");
        const delay = Math.min(15000, 800 * 2 ** attempt++);
        retry = window.setTimeout(connect, delay);
      };
    };
    connect();
    return () => {
      closed = true;
      if (retry) window.clearTimeout(retry);
      if (pending.current) window.clearTimeout(pending.current);
      pending.current = null;
      socket?.close();
    };
  }, [project]);

  const current = projects.data?.find((p) => p.name === project);
  return (
    <Ctx.Provider
      value={{
        project,
        projects: projects.data,
        current,
        overview: liveOverview ?? polledOverview.data,
        attention: attention.data,
        live,
        liveError,
        recentEvents,
      }}
    >
      {children}
    </Ctx.Provider>
  );
}

export function useProject(): ProjectCtx {
  const ctx = useContext(Ctx);
  if (!ctx) throw new Error("useProject outside ProjectProvider");
  return ctx;
}
