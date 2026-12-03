import { useState } from "react";
import { Bot, FolderGit2, KeyRound, MessagesSquare, ArrowRight } from "lucide-react";
import { Navigate } from "react-router-dom";
import { Button } from "../components/ui/Button";
import { RegisterProjectDialog } from "../shell/RegisterProjectDialog";
import { api } from "../api/client";
import { useResource } from "../api/resource";
import { useActiveTier } from "../lib/tier";
import { TierSwitch } from "../shell/TierSwitch";

/**
 * First run - or the first visit to a tier with no projects yet: there is no
 * project, so there is no shell, and so the tier switch lives on this card
 * (without it, switching to an empty Work tier would be a dead end).
 */
export function Welcome() {
  const [open, setOpen] = useState(false);
  const projects = useResource("projects", api.projects);
  const tier = useActiveTier();
  if (projects.data && projects.data.length > 0) return <Navigate to="/" replace />;

  const workSteps = [
    {
      icon: FolderGit2,
      title: "Register a Work repository",
      body: "It stays a Work project for good, kept apart from everything Personal.",
    },
    {
      icon: KeyRound,
      title: "Add a Work Claude account",
      body: "In Settings, under AI accounts. Only Work accounts answer Work projects; Gemini isn't available here.",
    },
    {
      icon: MessagesSquare,
      title: "Start a chat",
      body: "Work projects chat only. Tasks and agents stay Personal.",
    },
  ];
  const personalSteps = [
    {
      icon: FolderGit2,
      title: "Register a repository",
      body: "Point Pegasus at a Git repository on this machine. Its state lives outside the repo.",
    },
    {
      icon: Bot,
      title: "Register a coding agent",
      body: "Claude Code or another CLI agent that tasks run on. Chat works without one.",
    },
    {
      icon: MessagesSquare,
      title: "Start a chat or a task",
      body: "Talk to any model with project context, or hand a scoped task to an agent.",
    },
  ];
  const steps = tier === "work" ? workSteps : personalSteps;

  return (
    <div className="welcome">
      <div className="welcome-card">
        <TierSwitch rail={false} />
        <div className="welcome-brand">
          <img src="/pegasus-logo.jpg" alt="" width={44} height={44} className="brand-logo" />
          <div>
            <h1 className="welcome-title">{tier === "work" ? "No Work projects yet" : "Welcome to Pegasus"}</h1>
            <p className="muted">
              {tier === "work"
                ? "Work keeps your employer's projects, chats and accounts separate from your personal ones."
                : "A local-first workspace for coding with several AI models and agents."}
            </p>
          </div>
        </div>
        <ol className="welcome-steps">
          {steps.map((s, i) => (
            <li key={s.title} className={`welcome-step${i === 0 ? " is-current" : ""}`}>
              <span className="welcome-step-icon">
                <s.icon size={18} strokeWidth={1.6} aria-hidden />
              </span>
              <div>
                <div className="welcome-step-title">
                  <span className="welcome-step-num">{i + 1}</span>
                  {s.title}
                </div>
                <p className="muted">{s.body}</p>
              </div>
            </li>
          ))}
        </ol>
        <Button variant="primary" iconRight={ArrowRight} onClick={() => setOpen(true)}>
          {tier === "work" ? "Register a Work repository" : "Register your first repository"}
        </Button>
      </div>
      <RegisterProjectDialog open={open} onClose={() => setOpen(false)} />
    </div>
  );
}
