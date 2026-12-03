/*
 * The Terminal and Preview panes of the chat (docs/PLAN-CHAT-FIRST.md §9, phase 6).
 *
 *  - Terminal: a real shell in the project's folder, run by the desktop shell
 *    (desktop/src/terminal.ts) and drawn here with xterm.js. The page names the
 *    project; the shell resolves its folder. Desktop app only. It is the
 *    person's terminal: nothing typed here goes through Pegasus's write boundary.
 *  - Preview: the person's own dev server, by a URL on this computer
 *    (localhost, 127.0.0.1, [::1], *.localhost). Anything else is refused, so
 *    the pane never becomes a general browser inside the app.
 */
import { useEffect, useRef, useState } from "react";
import { ExternalLink, Plus, RotateCw, SquareTerminal } from "lucide-react";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { Button, IconButton } from "../../components/ui/Button";
import { EmptyState } from "../../components/ui/Feedback";
import { desktop } from "../../lib/desktop";

/* ---------- Terminal ---------- */

interface Live {
  term: Terminal;
  fit: FitAddon;
  host: HTMLDivElement;
  id: number | null;
  exited: boolean;
  error: string | null;
}

// One terminal per project for the life of the window: closing the pane or
// switching chats keeps the shell and its scrollback, like an editor's panel.
const terminals = new Map<string, Live>();
const byId = new Map<number, Live>();
let wired = false;

function wire() {
  const t = desktop?.terminal;
  if (wired || !t) return;
  wired = true;
  t.onData((id, data) => byId.get(id)?.term.write(data));
  t.onExit((id, code) => {
    const live = byId.get(id);
    if (!live) return;
    live.exited = true;
    live.term.write(`\r\n\x1b[2m[shell exited with code ${code}]\x1b[0m\r\n`);
    byId.delete(id);
  });
}

function tokens() {
  const css = getComputedStyle(document.documentElement);
  const v = (name: string, fallback: string) => css.getPropertyValue(name).trim() || fallback;
  return {
    background: v("--surface", "#ffffff"),
    foreground: v("--text", "#18181c"),
    cursor: v("--accent", "#6e56cf"),
    selectionBackground: v("--accent-soft-hover", "#e9e4fc"),
  };
}

async function start(project: string, live: Live) {
  const t = desktop?.terminal;
  if (!t) return;
  live.exited = false;
  live.error = null;
  const opened = await t.open(project, live.term.cols, live.term.rows);
  if (!opened.ok || opened.id === undefined) {
    live.error = opened.error ?? "The terminal could not start.";
    live.term.write(`\x1b[31m${live.error}\x1b[0m\r\n`);
    return;
  }
  live.id = opened.id;
  byId.set(opened.id, live);
}

function terminalFor(project: string): Live {
  let live = terminals.get(project);
  if (live) return live;
  wire();
  const host = document.createElement("div");
  host.className = "term-host";
  const term = new Terminal({
    fontFamily: getComputedStyle(document.documentElement).getPropertyValue("--font-mono").trim() || "Consolas, monospace",
    fontSize: 13,
    cursorBlink: true,
    scrollback: 5000,
    theme: tokens(),
    allowProposedApi: false,
  });
  const fit = new FitAddon();
  term.loadAddon(fit);
  live = { term, fit, host, id: null, exited: false, error: null };
  const self = live;
  term.onData((data) => {
    if (self.id !== null && !self.exited) desktop?.terminal?.write(self.id, data);
  });
  term.onResize(({ cols, rows }) => {
    if (self.id !== null && !self.exited) desktop?.terminal?.resize(self.id, cols, rows);
  });
  terminals.set(project, live);
  return live;
}

export function TerminalPane({ project }: { project: string }) {
  const slot = useRef<HTMLDivElement>(null);
  const [, redraw] = useState(0);
  const available = !!desktop?.terminal;
  const live = available ? terminalFor(project) : null;

  useEffect(() => {
    if (!live || !slot.current) return;
    const el = slot.current;
    el.appendChild(live.host);
    if (!live.term.element) live.term.open(live.host);
    live.term.options.theme = tokens();
    const doFit = () => {
      try {
        live.fit.fit();
      } catch {
        /* not laid out yet */
      }
    };
    doFit();
    if (live.id === null && !live.error) void start(project, live).then(() => redraw((n) => n + 1));
    const observer = new ResizeObserver(doFit);
    observer.observe(el);
    live.term.focus();
    return () => {
      observer.disconnect();
      if (live.host.parentElement === el) el.removeChild(live.host);
    };
  }, [live, project]);

  if (!available) {
    return (
      <div className="chat-pane-body">
        <EmptyState icon={SquareTerminal} title="Terminal is in the desktop app">
          A shell runs on your computer, so this pane works only in the Pegasus desktop app, where it opens in the project's folder.
        </EmptyState>
      </div>
    );
  }

  const restart = () => {
    if (!live) return;
    if (live.id !== null && !live.exited) desktop?.terminal?.close(live.id);
    if (live.id !== null) byId.delete(live.id);
    live.id = null;
    live.term.reset();
    void start(project, live).then(() => redraw((n) => n + 1));
  };

  return (
    <div className="chat-pane-body term-pane">
      <div className="term-bar">
        <span className="muted term-note">Your shell, in this project's folder. Not seen or limited by Pegasus.</span>
        <span className="spacer" />
        <IconButton icon={Plus} size="sm" label="New shell (ends this one)" onClick={restart} />
      </div>
      <div className="term-slot" ref={slot} />
    </div>
  );
}

/* ---------- Preview ---------- */

/** A URL on this computer, or null. Only http(s), only loopback names. */
export function localUrl(raw: string): string | null {
  let text = raw.trim();
  if (!text) return null;
  if (/^\d+$/.test(text)) text = `http://localhost:${text}`;
  if (!/^[a-z]+:\/\//i.test(text)) text = `http://${text}`;
  let url: URL;
  try {
    url = new URL(text);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  const host = url.hostname.toLowerCase();
  const loopback =
    host === "localhost" || host.endsWith(".localhost") || host === "[::1]" || host === "::1" || /^127(\.\d{1,3}){3}$/.test(host);
  if (!loopback || url.username || url.password) return null;
  return url.toString();
}

function readUrl(key: string): string {
  try {
    return localStorage.getItem(key) ?? "";
  } catch {
    return "";
  }
}

export function PreviewPane({ project }: { project: string }) {
  const key = `pegasus.preview.${project}`;
  const [draft, setDraft] = useState(() => readUrl(key) || "http://localhost:5173");
  const [url, setUrl] = useState<string | null>(() => localUrl(readUrl(key)));
  const [error, setError] = useState<string | null>(null);
  const [nonce, setNonce] = useState(0);

  const go = () => {
    const next = localUrl(draft);
    if (!next) {
      setError("Only an address on this computer: localhost, 127.0.0.1 or a port number.");
      return;
    }
    setError(null);
    setUrl(next);
    setDraft(next);
    setNonce((n) => n + 1);
    try {
      localStorage.setItem(key, next);
    } catch {
      /* remembered for this session only */
    }
  };

  return (
    <div className="chat-pane-body preview-pane">
      <form
        className="preview-bar"
        onSubmit={(e) => {
          e.preventDefault();
          go();
        }}
      >
        <input
          className="input mono preview-url"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="http://localhost:3000 or 3000"
          aria-label="Preview address"
          spellCheck={false}
        />
        <IconButton icon={RotateCw} size="sm" label="Reload" disabled={!url} onClick={() => setNonce((n) => n + 1)} />
        <IconButton
          icon={ExternalLink}
          size="sm"
          label="Open in your browser"
          disabled={!url}
          onClick={() => url && window.open(url, "_blank", "noopener")}
        />
      </form>
      {error && <div className="field-error preview-error">{error}</div>}
      {url ? (
        <iframe
          key={`${url}#${nonce}`}
          className="preview-frame"
          src={url}
          title="Preview"
          sandbox="allow-scripts allow-same-origin allow-forms allow-modals allow-popups"
          referrerPolicy="no-referrer"
        />
      ) : (
        <EmptyState icon={ExternalLink} title="Preview your app">
          Start your dev server (in the Terminal pane, for example), then enter its address above.
          <div style={{ marginTop: 12 }}>
            <Button size="sm" variant="primary" onClick={go}>
              Open {draft || "address"}
            </Button>
          </div>
        </EmptyState>
      )}
    </div>
  );
}
