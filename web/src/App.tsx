import { lazy, Suspense, useEffect } from "react";
import { BrowserRouter, Navigate, Route, Routes, useNavigate, useParams } from "react-router-dom";
import { AppShell } from "./shell/AppShell";
import { ToastProvider } from "./components/ui/Toast";
import { TooltipLayer } from "./components/ui/TooltipLayer";
import { api } from "./api/client";
import { forgetAll, useResource } from "./api/resource";
import { activeTier, setActiveTier } from "./lib/tier";
import { ErrorBoundary, ErrorState, Spinner } from "./components/ui/Feedback";
import { Welcome } from "./screens/Welcome";
import { NotFound } from "./screens/NotFound";

const Home = lazy(() => import("./screens/Home"));
const Chat = lazy(() => import("./screens/chat/ChatScreen"));
const Tasks = lazy(() => import("./screens/tasks/TasksScreen"));
const TaskDetail = lazy(() => import("./screens/tasks/TaskDetailScreen"));
const Review = lazy(() => import("./screens/Review"));
const Schedule = lazy(() => import("./screens/Schedule"));
const Graph = lazy(() => import("./screens/Graph"));
const ActivityScreen = lazy(() => import("./screens/ActivityScreen"));
const Memory = lazy(() => import("./screens/Memory"));
const Agents = lazy(() => import("./screens/Agents"));
const Models = lazy(() => import("./screens/Models"));
const Insights = lazy(() => import("./screens/Insights"));
const Logs = lazy(() => import("./screens/Logs"));
const Settings = lazy(() => import("./screens/settings/SettingsScreen"));
const Kit = lazy(() => import("./screens/Kit"));

const LAST = "pegasus.project";

function RootRedirect() {
  const projects = useResource("projects", api.projects);
  if (projects.error) {
    return (
      <div className="center-screen">
        <ErrorState error={projects.error} onRetry={projects.reload} />
      </div>
    );
  }
  if (!projects.data) {
    return (
      <div className="center-screen">
        <Spinner size={22} />
      </div>
    );
  }
  if (projects.data.length === 0) return <Navigate to="/welcome" replace />;
  let last: string | null = null;
  try {
    last = localStorage.getItem(LAST);
  } catch {
    /* ignore */
  }
  // Open somewhere that works: the last project if it is still usable, else the
  // first one whose folder exists and that nobody hid. Opening on a project
  // whose folder was gone is how a first chat met "[WinError 267]".
  const usable = projects.data.filter((p) => !p.hidden && p.folder_exists);
  const target =
    usable.find((p) => p.name === last) ??
    usable[0] ??
    projects.data.find((p) => p.name === last && !p.hidden) ??
    projects.data[0];
  return <Navigate to={`/p/${encodeURIComponent(target.name)}/home`} replace />;
}

/** Remembers the project so a bare visit reopens where you were. */
function RememberProject() {
  const { project } = useParams();
  const projects = useResource("projects", api.projects);
  const navigate = useNavigate();
  useEffect(() => {
    if (!project) return;
    if (projects.data && !projects.data.some((p) => p.name === project)) {
      // Not in this tier's list - it may be the other tier's (a link, a
      // bookmark, the last project before a switch). The backend serves it
      // from its own tier regardless; bring the window along so the switch,
      // the accent and the lists all say which tier is on screen. Only a
      // project neither tier has sends you home.
      const other = activeTier() === "work" ? "personal" : "work";
      let cancelled = false;
      api
        .projectsIn(other)
        .then((list) => {
          if (cancelled) return;
          if (list.some((p) => p.name === project)) {
            setActiveTier(other);
            forgetAll();
          } else navigate("/", { replace: true });
        })
        .catch(() => !cancelled && navigate("/", { replace: true }));
      return () => {
        cancelled = true;
      };
    }
    try {
      localStorage.setItem(LAST, project);
    } catch {
      /* ignore */
    }
  }, [project, projects.data, navigate]);
  return null;
}

function Loading() {
  return (
    <div className="route-loading" role="status" aria-label="Loading">
      <Spinner size={20} />
    </div>
  );
}

export function App() {
  return (
    <ToastProvider>
      <TooltipLayer />
      <BrowserRouter>
        <ErrorBoundary>
          <Suspense fallback={<Loading />}>
            <Routes>
              <Route path="/" element={<RootRedirect />} />
              <Route path="/welcome" element={<Welcome />} />
              <Route path="/__kit" element={<Kit />} />
              <Route
                path="/p/:project"
                element={
                  <>
                    <RememberProject />
                    <AppShell />
                  </>
                }
              >
                <Route index element={<Navigate to="home" replace />} />
                <Route path="home" element={<Suspense fallback={<Loading />}><Home /></Suspense>} />
                <Route path="chat" element={<Suspense fallback={<Loading />}><Chat /></Suspense>} />
                <Route path="chat/:thread" element={<Suspense fallback={<Loading />}><Chat /></Suspense>} />
                <Route path="tasks" element={<Suspense fallback={<Loading />}><Tasks /></Suspense>} />
                <Route path="tasks/:ref" element={<Suspense fallback={<Loading />}><TaskDetail /></Suspense>} />
                <Route path="review" element={<Suspense fallback={<Loading />}><Review /></Suspense>} />
                <Route path="schedule" element={<Suspense fallback={<Loading />}><Schedule /></Suspense>} />
                <Route path="graph" element={<Suspense fallback={<Loading />}><Graph /></Suspense>} />
                <Route path="activity" element={<Suspense fallback={<Loading />}><ActivityScreen /></Suspense>} />
                <Route path="memory" element={<Suspense fallback={<Loading />}><Memory /></Suspense>} />
                <Route path="agents" element={<Suspense fallback={<Loading />}><Agents /></Suspense>} />
                <Route path="models" element={<Suspense fallback={<Loading />}><Models /></Suspense>} />
                <Route path="insights" element={<Suspense fallback={<Loading />}><Insights /></Suspense>} />
                <Route path="usage" element={<Suspense fallback={<Loading />}><Insights /></Suspense>} />
                <Route path="logs" element={<Suspense fallback={<Loading />}><Logs /></Suspense>} />
                <Route path="settings" element={<Suspense fallback={<Loading />}><Settings /></Suspense>} />
                <Route path="settings/:section" element={<Suspense fallback={<Loading />}><Settings /></Suspense>} />
                <Route path="*" element={<NotFound />} />
              </Route>
              <Route path="*" element={<NotFound />} />
            </Routes>
          </Suspense>
        </ErrorBoundary>
      </BrowserRouter>
    </ToastProvider>
  );
}
