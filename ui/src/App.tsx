/**
 * The dashboard shell.
 *
 * One websocket keeps the shell and the status tab live; the screens themselves
 * refetch when the socket says something happened. That is deliberately simpler
 * than pushing every view over the socket: the expensive part is the *decision*
 * to refetch, and the event log already carries it.
 *
 * The shell is now two columns rather than three stacked bands. The header
 * strip and the tab strip are gone and their contents live in
 * [Sidebar](./components/Sidebar.tsx): navigation, the project selector, the
 * live indicator and the conversation list, which used to disappear the moment
 * somebody left `/chat`. Every route below is unchanged and every URL still
 * resolves - what moved is where you press, not what happens when you do.
 */

import { useCallback, useEffect, useMemo, useState } from "react";
import { Routes, Route, Navigate, useNavigate } from "react-router-dom";
import {
  api,
  connect,
  type Activity,
  type AgentRow,
  type AttentionRow,
  type BlockedView,
  type GraphView,
  type Overview,
  type Project,
  type Task,
  errorText,
} from "./api";
import { type AsyncData, loading, ready, failed, valueOf } from "./async";
import { Async } from "./components/Async";
import { OverviewScreen } from "./components/OverviewScreen";
import { TasksScreen } from "./components/TasksScreen";
import { TaskDetailScreen } from "./components/TaskDetailScreen";
import { AttentionScreen } from "./components/AttentionScreen";
import { BlockedScreen } from "./components/BlockedScreen";
import { AgentsScreen } from "./components/AgentsScreen";
import { ActivityScreen } from "./components/ActivityScreen";
import { GraphScreen } from "./components/GraphScreen";
import { SettingsScreen } from "./components/SettingsScreen";
import { TaskComposerScreen } from "./components/TaskComposerScreen";
import { LogsScreen } from "./components/LogsScreen";
import { RegisterProjectModal } from "./components/RegisterProjectModal";
import { ChatScreen } from "./components/ChatScreen";
import { MemoryScreen } from "./components/MemoryScreen";
import { Sidebar } from "./components/Sidebar";
import { ThreadsProvider } from "./context/ThreadsContext";

/** Where the open project is remembered, so a reload keeps it. */
const PROJECT_KEY = "pegasus.project";

export default function App() {
  const navigate = useNavigate();
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectsLoaded, setProjectsLoaded] = useState(false);
  const [project, setProject] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Bumped whenever the durable event log reports activity. Routed screens
  // watch it and re-read, so a run that ends in another process updates this
  // tab without anybody refreshing - and a reconnect reconciles the same way.
  const [revision, setRevision] = useState(0);

  /* Each read carries its own three states. They used to be a bare value with
     `null` or `[]` for absence, which conflated "not asked yet" with "asked and
     failed" and with "genuinely empty" - so switching to a project with nine
     tasks drew "No work yet" until the fetch landed, and a failed read drew the
     same thing. See [async.ts](./async.ts). */
  const [overview, setOverview] = useState<AsyncData<Overview>>(loading);
  const [tasks, setTasks] = useState<AsyncData<Task[]>>(loading);
  const [graph, setGraph] = useState<AsyncData<GraphView>>(loading);
  const [agents, setAgents] = useState<AsyncData<AgentRow[]>>(loading);
  const [blocked, setBlocked] = useState<AsyncData<BlockedView>>(loading);
  const [activity, setActivity] = useState<AsyncData<Activity>>(loading);
  const [attention, setAttention] = useState<AsyncData<AttentionRow[]>>(loading);
  const [developerMode, setDeveloperMode] = useState(() => {
    try {
      return window.localStorage.getItem("pegasus.developerMode") === "1";
    } catch {
      return false;
    }
  });

  // The side panel remembers whether it is collapsed, the way the inspector and
  // the currency preference do. A panel that springs back open on every reload
  // is one somebody has to close again every time.
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => {
    try {
      return window.localStorage.getItem("pegasus.sidebarCollapsed") === "1";
    } catch {
      return false;
    }
  });

  const toggleSidebar = useCallback(() => {
    setSidebarCollapsed((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem("pegasus.sidebarCollapsed", next ? "1" : "0");
      } catch {
        // ignore
      }
      return next;
    });
  }, []);

  const toggleDeveloperMode = useCallback(() => {
    setDeveloperMode((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem("pegasus.developerMode", next ? "1" : "0");
      } catch {
        // ignore
      }
      return next;
    });
  }, []);

  const [showAddProject, setShowAddProject] = useState(false);

  /**
   * Switch project, and remember it.
   *
   * The dependent reads all belong to the project that was open, so they are
   * cleared here rather than left to be overwritten when the new ones land.
   * Leaving them meant the new project's name sat above the old project's
   * tasks, threads and repository path for as long as the fetch took - a screen
   * that was wrong rather than merely incomplete.
   */
  const selectProject = useCallback((name: string) => {
    setProject((current) => {
      if (current === name) return current;
      /* Back to loading, not to empty. The old project's rows are gone the
         moment the name above them changes - but so is any claim about the new
         one, and until its read lands the honest state is "asking". */
      setOverview(loading);
      setTasks(loading);
      setGraph(loading);
      setAgents(loading);
      setBlocked(loading);
      setActivity(loading);
      setAttention(loading);
      setError(null);
      return name;
    });
    try {
      window.localStorage.setItem(PROJECT_KEY, name);
    } catch {
      // ignore
    }
  }, []);

  useEffect(() => {
    api.projects()
      .then((rows) => {
        setProjects(rows);
        if (rows.length === 0) return;
        /* A reload used to drop back to the first project, so every deep link
           into another one - a task, a thread - resolved against the wrong
           repository and answered "no task T-001 in project 3". The remembered
           name is only honoured if it is still registered. */
        let remembered: string | null = null;
        try {
          remembered = window.localStorage.getItem(PROJECT_KEY);
        } catch {
          // ignore
        }
        const known = rows.some((row) => row.name === remembered);
        setProject(known && remembered ? remembered : rows[0].name);
      })
      .catch((exc) => setError(errorText(exc)))
      .finally(() => setProjectsLoaded(true));
  }, []);

  /**
   * Re-read every screen's data for one project.
   *
   * `allSettled`, not `all`. Seven independent endpoints were racing under a
   * single `catch`, so one of them failing discarded the six that had
   * succeeded: a broken graph blanked Tasks, Activity and Agents too, and the
   * only thing on screen was one banner naming a screen the person was not
   * looking at. Each read now lands - or fails - on its own, and the screen that
   * failed is the screen that says so.
   *
   * Nothing here is a mutation, so a partial result is not a partial write. It
   * is six answers and one question still open.
   */
  const refresh = useCallback(async (name: string) => {
    const settle = <T,>(
      outcome: PromiseSettledResult<T>,
      set: (next: AsyncData<T>) => void,
    ) => {
      if (outcome.status === "fulfilled") set(ready(outcome.value));
      else set(failed(errorText(outcome.reason)));
    };

    const [o, t, g, a, b, r, n] = await Promise.allSettled([
      api.overview(name), api.tasks(name), api.graph(name), api.agents(name),
      api.blocked(name), api.activity(name), api.attention(name),
    ]);
    settle(o, setOverview); settle(t, setTasks); settle(g, setGraph);
    settle(a, setAgents); settle(b, setBlocked); settle(r, setActivity);
    settle(n, setAttention);
    setRevision((n2) => n2 + 1);
    // The shell's banner is for failures that belong to no screen - the project
    // list, a registration, an approval. A per-screen read reports itself where
    // it happened, so raising it here as well would say the same thing twice
    // in two places with two different retries. The "has the project loaded?"
    // flag that used to be set here is gone: each read carries its own status
    // now, and one flag for seven reads could only ever be wrong about six.
  }, []);

  const handleProjectCreated = useCallback(
    async (newProject: Project) => {
      try {
        const rows = await api.projects();
        setProjects(rows);
        selectProject(newProject.name);
        void refresh(newProject.name);
      } catch (exc) {
        setError(errorText(exc));
      }
    },
    [refresh],
  );

  useEffect(() => {
    if (!project) return;
    void refresh(project);
    // The socket tails the durable event log, so it sees runs started from any
    // terminal - not only work this page kicked off.
    return connect(
      project,
      (message) => {
        // A tick from the durable log. It carries the overview already, so it
        // lands as a ready read rather than triggering a second fetch for it.
        if (message.overview) setOverview(ready(message.overview));
        if (message.events && message.events.length > 0) void refresh(project);
      },
      (isConnected) => {
        setConnected(isConnected);
        // A socket that just came back means the page may have missed
        // transitions entirely. Ask rather than assume.
        if (isConnected) void refresh(project);
      },
    );
  }, [project, refresh]);

  const approve = useCallback(
    async (ref: string) => {
      if (!project) return;
      await api.approve(project, ref, "dashboard");
      await refresh(project);
    },
    [project, refresh],
  );

  const reconcile = useCallback(async () => {
    if (project) await refresh(project);
  }, [project, refresh]);

  const attentionCount = useMemo(
    () => valueOf(attention)?.length ?? 0,
    [attention],
  );

  /**
   * Who this installation is signed in as.
   *
   * Taken from what `pegasus agent discover` actually probed, not from a
   * setting somebody typed: the Agents screen reads the same field, so the two
   * cannot disagree about which account is spending the plan. No registered
   * agent means no name, and the panel says that rather than inventing one.
   */
  const account = useMemo(() => {
    // `undefined` means "not asked yet", which is why the panel can say
    // "Checking…" rather than "No agent registered" about a machine nobody has
    // asked. A failed read is not an answer either, so it stays undefined too.
    if (agents.status !== "ready") return undefined;
    for (const row of agents.value) {
      const caps = row.agent.capabilities ?? {};
      if (caps.account_email || caps.organization) {
        return {
          email: caps.account_email ?? null,
          organization: caps.organization ?? null,
        };
      }
    }
    return null;
  }, [agents]);

  // Still waiting on the first projects fetch - show nothing rather than
  // flashing the "no projects" empty state on every reload.
  if (!projectsLoaded) {
    return (
      <div className="app">
        <main />
      </div>
    );
  }

  // No projects - show init screen. There is nothing for the side panel to
  // list yet, so the shell does not draw one.
  if (projects.length === 0) {
    return (
      <div className="app">
        <main>
          <div className="panel first-run">
            <div className="panel-body">
              <h2 className="section-label">No projects registered</h2>
              <p className="small muted note-over">
                Point Pegasus at an existing Git repository to start orchestrating tasks.
              </p>
              <button
                type="button"
                className="act act-primary first-run-action"
                onClick={() => setShowAddProject(true)}
              >
                Register Git Repository
              </button>
              {error && <div className="banner spaced-lg" role="alert">{error}</div>}
            </div>
          </div>
        </main>
        {showAddProject && (
          <RegisterProjectModal
            onClose={() => setShowAddProject(false)}
            onCreated={handleProjectCreated}
          />
        )}
      </div>
    );
  }

  return (
    <ThreadsProvider project={project}>
      <div className="app">
        {/* The panel is nav-heavy, so a keyboard user gets one jump past it
            rather than tabbing through every conversation to reach the
            transcript. Visible only while focused. */}
        <a className="skip-link" href="#content">Skip to content</a>

        {/* ── The side panel: project, surfaces, conversations ──────────── */}
        <Sidebar
          projects={projects}
          project={project}
          onSelectProject={selectProject}
          onAddProject={() => setShowAddProject(true)}
          repoPath={valueOf(overview)?.project.repo_path}
          taskCount={valueOf(tasks)?.length ?? 0}
          attentionCount={attentionCount}
          connected={connected}
          account={account}
          developerMode={developerMode}
          onToggleDeveloperMode={toggleDeveloperMode}
          collapsed={sidebarCollapsed}
          onToggleCollapsed={toggleSidebar}
        />

        {/* ── Main content ───────────────────────────────────────────────── */}
        <main id="content">
          {/* A banner that can only be read is a dead end: the one that shipped
              said "no task T-001 in project 3" over an otherwise blank screen,
              with nothing to press. Retry re-reads the project; Dismiss is for
              the case where the message has been understood and the screen
              underneath is still usable. */}
          {error && (
            <div className="banner" role="alert">
              <span className="banner-text">{error}</span>
              <span className="banner-actions">
                <button
                  type="button"
                  className="banner-action"
                  onClick={() => project && void refresh(project)}
                >
                  Retry
                </button>
                <button type="button" className="banner-action" onClick={() => setError(null)}>
                  Dismiss
                </button>
              </span>
            </div>
          )}

          <Routes>
            {/* The conversation is the front door; the orchestration engine is
                the powertrain. Everything else stays exactly where it was. */}
            <Route path="/" element={<Navigate to="/chat" replace />} />
            <Route
              path="/chat"
              element={
                <ChatScreen
                  project={project}
                  /* The local part of whatever account the agent probe found.
                     Used to address the greeting and nothing else. */
                  accountName={account?.email?.split("@")[0] ?? null}
                  developerMode={developerMode}
                />
              }
            />
            {/* Overview is no longer a destination of its own - its infrastructure
                panels live under Settings, and Work holds the task views. */}
            <Route path="/overview" element={<Navigate to="/tasks" replace />} />
            <Route
              path="/tasks"
              element={
                <Async
                  data={tasks}
                  onRetry={() => project && void refresh(project)}
                  title="Tasks"
                  subtitle="Work the orchestrator runs on its own, in its own branch"
                  loadingLabel="Reading this project's tasks…"
                >
                  {(rows) => (
                    <TasksScreen
                      tasks={rows}
                      navigate={navigate}
                      project={project}
                      overview={valueOf(overview)}
                      onReconcile={reconcile}
                    />
                  )}
                </Async>
              }
            />
            <Route
              path="/tasks/new"
              element={
                <TaskComposerScreen
                  project={project}
                  existingTasks={valueOf(tasks) ?? []}
                  developerMode={developerMode}
                />
              }
            />
            <Route
              path="/tasks/:ref"
              element={<TaskDetailScreen project={project} revision={revision} />}
            />
            <Route
              path="/logs"
              element={<LogsScreen project={project} revision={revision} />}
            />
            {/* The orchestration machinery, kept whole and moved out of the way:
                progress and capacity, the dependency graph, what cannot start, and
                the system log. Reachable from the side panel, and by their old URLs. */}
            <Route
              path="/settings/system"
              element={
                <Async
                  data={overview}
                  onRetry={() => project && void refresh(project)}
                  loadingLabel="Reading progress and capacity…"
                >
                  {(view) => <OverviewScreen overview={view} />}
                </Async>
              }
            />
            <Route
              path="/graph"
              element={
                <Async
                  data={graph}
                  onRetry={() => project && void refresh(project)}
                  title="Graph"
                  subtitle="What depends on what, and which tasks cannot run together"
                  loadingLabel="Computing the dependency graph…"
                >
                  {(view) => <GraphScreen view={view} />}
                </Async>
              }
            />
            <Route path="/memory" element={<MemoryScreen project={project} />} />
            <Route
              path="/agents"
              element={
                <Async
                  data={agents}
                  onRetry={() => project && void refresh(project)}
                  /* No title: this screen draws its own heading inline rather
                     than through ScreenHeader, so one here would appear only
                     while loading and vanish on arrival. Phase 2 gives it a
                     real header and this gains a title with it. */
                  loadingLabel="Reading registered agents…"
                >
                  {(rows) => (
                    <AgentsScreen
                      rows={rows}
                      /* `onRefresh` used to be `setProject(project)` - the same
                         value React bails out on, so the effect never re-ran
                         and four mutations (enable, disable, register,
                         re-discover) left the screen showing what it had
                         before the change. It re-reads now. */
                      onRefresh={() => project && void refresh(project)}
                    />
                  )}
                </Async>
              }
            />
            <Route
              path="/blocked"
              element={
                <Async
                  data={blocked}
                  onRetry={() => project && void refresh(project)}
                  loadingLabel="Reading what cannot start…"
                >
                  {(view) => <BlockedScreen view={view} />}
                </Async>
              }
            />
            <Route
              path="/activity"
              element={
                <Async
                  data={activity}
                  onRetry={() => project && void refresh(project)}
                  title="Activity"
                  subtitle="What was tried, and what landed"
                  loadingLabel="Reading the event log…"
                >
                  {(rows) => <ActivityScreen activity={rows} connected={connected} />}
                </Async>
              }
            />
            <Route
              path="/attention"
              element={
                <Async
                  data={attention}
                  onRetry={() => project && void refresh(project)}
                  title="Needs a person"
                  loadingLabel="Reading what needs attention…"
                >
                  {(rows) => (
                    <AttentionScreen
                      rows={rows}
                      onApprove={approve}
                      overview={valueOf(overview)}
                      project={project}
                      onReconcile={reconcile}
                    />
                  )}
                </Async>
              }
            />
            <Route
              path="/settings"
              element={
                <SettingsScreen
                  currentProject={project}
                  projects={projects}
                  overview={valueOf(overview)}
                  agents={valueOf(agents) ?? []}
                  developerMode={developerMode}
                  onToggleDeveloperMode={toggleDeveloperMode}
                  onChanged={() => {
                    if (project) void refresh(project);
                  }}
                  onRegisterProject={() => setShowAddProject(true)}
                />
              }
            />
            <Route path="*" element={<Navigate to="/chat" replace />} />
          </Routes>
        </main>

        {showAddProject && (
          <RegisterProjectModal
            onClose={() => setShowAddProject(false)}
            onCreated={handleProjectCreated}
          />
        )}
      </div>
    </ThreadsProvider>
  );
}

