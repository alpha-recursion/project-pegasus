import { useEffect, useState, type KeyboardEvent } from "react";
import type { Message } from "../../api/types";
import { messageText } from "./MessageActions";

/**
 * Slash commands in the composer, like Claude Code's `/` menu. A command runs
 * through the same actions as the buttons; nothing here is a second way of
 * doing anything.
 *
 * A message is treated as a command only when its first word names a known
 * one, so text that merely starts with a slash (a path) is sent as written.
 */
export interface SlashCommand {
  name: string;
  description: string;
  /** Shown after the name, e.g. "<title>". Present means the command takes text. */
  hint?: string;
  source: "built-in" | "project";
  run: (args: string) => void | Promise<void>;
}

/** `/name rest` -> ["name", "rest"], or null when the text is not a command shape. */
export function parseSlash(text: string): [string, string] | null {
  const m = /^\/([A-Za-z0-9][\w.:-]*)(?:\s+([\s\S]*))?$/.exec(text.trim());
  return m ? [m[1], (m[2] ?? "").trim()] : null;
}

/** A project command's text with `$ARGUMENTS` filled in (Claude Code's convention). */
export function expandCommand(body: string, args: string): string {
  if (body.includes("$ARGUMENTS")) return body.split("$ARGUMENTS").join(args).trim();
  return args ? `${body.trim()}\n\n${args}` : body.trim();
}

/** The chat as Markdown, for /export. */
export function transcriptMarkdown(title: string, messages: Message[]): string {
  const parts = [`# ${title || "Chat"}`, ""];
  for (const m of messages) {
    const text = messageText(m);
    if (!text || m.role === "SYSTEM") continue;
    parts.push(m.role === "USER" ? "## You" : `## ${m.model_key ?? "Assistant"}`, "", text, "");
  }
  return parts.join("\n");
}

export function download(name: string, text: string) {
  const url = URL.createObjectURL(new Blob([text], { type: "text/markdown;charset=utf-8" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function useSlash(commands: SlashCommand[], draft: string, setDraft: (v: string) => void) {
  const [active, setActive] = useState(0);
  const [dismissed, setDismissed] = useState(false);
  // The menu is open while the command's name is being typed (no space yet).
  const typing = /^\/[\w.:-]*$/.test(draft);
  const query = typing ? draft.slice(1).toLowerCase() : "";
  const matches = typing
    ? commands
        .filter((c) => c.name.toLowerCase().includes(query))
        .sort((a, b) => Number(!a.name.toLowerCase().startsWith(query)) - Number(!b.name.toLowerCase().startsWith(query)))
    : [];
  const open = typing && !dismissed && matches.length > 0;

  useEffect(() => {
    if (!draft.startsWith("/")) setDismissed(false);
    setActive(0);
  }, [draft]);

  const choose = (c: SlashCommand) => {
    if (c.hint) {
      setDraft(`/${c.name} `);
      return;
    }
    setDraft("");
    void c.run("");
  };

  /** Run the draft if it names a known command. True when it did. */
  const tryRun = (text: string): boolean => {
    const parsed = parseSlash(text);
    if (!parsed) return false;
    const c = commands.find((x) => x.name.toLowerCase() === parsed[0].toLowerCase());
    if (!c) return false;
    setDraft("");
    void c.run(parsed[1]);
    return true;
  };

  /** Arrow keys, Tab, Enter and Esc while the menu is open. True when handled. */
  const handleKey = (e: KeyboardEvent<HTMLTextAreaElement>): boolean => {
    if (!open) return false;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => (i + (e.key === "ArrowDown" ? 1 : -1) + matches.length) % matches.length);
      return true;
    }
    if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
      e.preventDefault();
      const c = matches[Math.min(active, matches.length - 1)];
      if (e.key === "Tab") setDraft(`/${c.name}${c.hint ? " " : ""}`);
      else choose(c);
      return true;
    }
    if (e.key === "Escape") {
      e.preventDefault();
      setDismissed(true);
      return true;
    }
    return false;
  };

  const menu = open ? (
    <div className="slash-menu" role="listbox" aria-label="Commands">
      {matches.slice(0, 8).map((c, i) => (
        <button
          key={c.name}
          type="button"
          role="option"
          aria-selected={i === active}
          className={`slash-item${i === active ? " is-active" : ""}`}
          onMouseEnter={() => setActive(i)}
          onMouseDown={(e) => e.preventDefault()}
          onClick={() => choose(c)}
        >
          <span className="slash-name">
            /{c.name}
            {c.hint && <span className="slash-hint"> {c.hint}</span>}
          </span>
          <span className="slash-desc">{c.description}</span>
          {c.source === "project" && <span className="slash-source">project</span>}
        </button>
      ))}
    </div>
  ) : null;

  return { menu, handleKey, tryRun };
}
