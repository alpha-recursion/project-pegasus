import type { LucideIcon } from "lucide-react";
import {
  Activity, Bot, Brain, CalendarClock, ClipboardCheck, Gauge, House, ListChecks,
  MessagesSquare, Network, ScrollText, Settings,
} from "lucide-react";

export interface NavItem {
  key: string;
  label: string;
  icon: LucideIcon;
  path: string;
  description: string;
  badge?: "attention" | "proposals";
}

export interface NavGroup {
  label: string | null;
  items: NavItem[];
}

/*
 * One place defines the IA; the sidebar, palette and page titles all read it.
 *
 * Chat-first (docs/PLAN-CHAT-FIRST.md §4): the sidebar is Home, then the chats
 * themselves, then a short footer. The orchestration screens are frozen and
 * only offered when Settings → Advanced turns them on. Models lives under
 * Settings; its route still resolves.
 */

/** Above the chat list. */
export const NAV_TOP: NavItem[] = [
  { key: "home", label: "Home", icon: House, path: "home", description: "Start a chat and pick up recent ones" },
];

/** The chat list's own entry: shown only where the list itself cannot be (rail, palette). */
export const NAV_CHATS: NavItem = {
  key: "chat", label: "Chats", icon: MessagesSquare, path: "chat", description: "Conversations with Claude and Gemini",
};

/** Pinned to the bottom of the sidebar. */
export const NAV_FOOTER: NavItem[] = [
  { key: "memory", label: "Memory", icon: Brain, path: "memory", description: "What the project has learned", badge: "proposals" },
  { key: "insights", label: "Insights", icon: Gauge, path: "insights", description: "Chat activity, prompt quality and usage" },
  { key: "settings", label: "Settings", icon: Settings, path: "settings", description: "Accounts, models, project and app" },
];

/** Frozen screens, offered only when "Show orchestration screens" is on. */
export const NAV_ORCHESTRATION: NavGroup = {
  label: "Orchestration",
  items: [
    { key: "tasks", label: "Tasks", icon: ListChecks, path: "tasks", description: "Autonomous work items and their runs" },
    { key: "review", label: "Review queue", icon: ClipboardCheck, path: "review", description: "What needs a human decision", badge: "attention" },
    { key: "schedule", label: "Schedule", icon: CalendarClock, path: "schedule", description: "What can run now, and why not" },
    { key: "graph", label: "Graph", icon: Network, path: "graph", description: "Dependencies and file conflicts" },
    { key: "activity", label: "Activity", icon: Activity, path: "activity", description: "Run events and commits" },
    { key: "agents", label: "Agents", icon: Bot, path: "agents", description: "Coding agents that run tasks" },
    { key: "logs", label: "Logs", icon: ScrollText, path: "logs", description: "Why the system behaved as it did" },
  ],
};

/** Every screen a person can be offered, given the orchestration switch. */
export function navItems(showOrchestration: boolean): NavItem[] {
  return [
    ...NAV_TOP,
    NAV_CHATS,
    ...NAV_FOOTER,
    ...(showOrchestration ? NAV_ORCHESTRATION.items : []),
  ];
}
