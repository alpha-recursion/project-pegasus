import { useCallback, useEffect, useRef, useState } from "react";
import { wsUrl } from "../../api/client";
import type { ErrorInfo, Message, PermissionRequest, ThreadUsage, TurnEvent } from "../../api/types";

export interface LiveTool {
  id: string;
  tool: string;
  subject: string;
  state: "running" | "done" | "failed" | "denied";
}

/** An in-flight turn, painted from deltas and discarded at turn_end. */
export interface LiveTurn {
  text: string;
  thinking: string;
  status: string | null;
  tools: LiveTool[];
  usage: { input_tokens: number; output_tokens: number; cache_read_tokens: number; cost: number | null } | null;
  startedAt: number;
}

export type SocketState = "connecting" | "open" | "closed" | "error";

/**
 * The chat socket. The stored messages are the authority: a sent message is
 * never shown until the server echoes it back, and at turn_end the live turn
 * is replaced by what was stored.
 */
export function useTurn(project: string, ref: string | undefined, handlers: {
  onUserMessage: (m: Message) => void;
  onTurnEnd: (messages: Message[], usage: ThreadUsage) => void;
  /** `info` is the backend's plain-language reading, when it sent one. */
  onError: (detail: string, info?: ErrorInfo) => void;
  /** The server closed with "no such chat" (code 4404). */
  onGone?: () => void;
  /** A model-written title was saved for this chat. */
  onTitle?: (title: string) => void;
  /** A usage limit: the turn restarted on the other vendor's model (phase 7). */
  onFallback?: (e: Extract<TurnEvent, { type: "fallback" }>) => void;
  /** The hook is holding a call for the person's answer. */
  onPermission?: (r: PermissionRequest) => void;
}) {
  const [socket, setSocket] = useState<SocketState>("connecting");
  const [live, setLive] = useState<LiveTurn | null>(null);
  const [sending, setSending] = useState(false);
  // Calls the Claude Code hook is holding for an answer (plan phase 6). The
  // socket shows them; the answer goes over HTTP, and its settlement comes back here.
  const [permissions, setPermissions] = useState<PermissionRequest[]>([]);
  const ws = useRef<WebSocket | null>(null);
  const h = useRef(handlers);
  h.current = handlers;

  useEffect(() => {
    if (!ref) return;
    let closed = false;
    let retry: number | null = null;
    let attempt = 0;
    setLive(null);
    setSending(false);
    setPermissions([]);

    const connect = () => {
      setSocket("connecting");
      const s = new WebSocket(wsUrl(`/api/ws/threads/${encodeURIComponent(project)}/${encodeURIComponent(ref)}`));
      ws.current = s;
      // A socket that was replaced (thread switch, effect re-run) closes late.
      // Every handler must ignore it, or its close wipes the live socket's ref
      // while the state still says "open" - and a send finds nothing to send on.
      const stale = () => ws.current !== s;
      s.onopen = () => {
        if (stale()) return;
        attempt = 0;
        setSocket("open");
      };
      s.onmessage = (raw) => {
        if (stale()) return;
        let e: TurnEvent;
        try {
          e = JSON.parse(raw.data);
        } catch {
          return;
        }
        switch (e.type) {
          case "message":
            setSending(false);
            h.current.onUserMessage(e.message);
            break;
          case "title":
            h.current.onTitle?.(e.title);
            break;
          case "permission":
            setPermissions((all) => (all.some((x) => x.id === e.request.id) ? all : [...all, e.request]));
            h.current.onPermission?.(e.request);
            break;
          case "permission_settled":
            setPermissions((all) => all.filter((x) => x.id !== e.request.id));
            break;
          case "turn_start":
            setSending(false);
            setLive({ text: "", thinking: "", status: null, tools: [], usage: null, startedAt: Date.now() });
            break;
          case "text":
            setLive((l) => (l ? { ...l, text: l.text + e.text, status: null } : l));
            break;
          case "thinking":
            setLive((l) => (l ? { ...l, thinking: l.thinking + e.text } : l));
            break;
          case "status":
            setLive((l) => (l ? { ...l, status: e.label } : l));
            break;
          case "tool_start":
            setLive((l) => (l ? { ...l, tools: [...l.tools, { id: e.id, tool: e.tool, subject: e.subject, state: "running" }] } : l));
            break;
          case "tool_result":
            setLive((l) =>
              l
                ? {
                    ...l,
                    tools: l.tools.map((t) =>
                      t.id === e.id ? { ...t, state: e.denied ? "denied" : e.failed ? "failed" : "done" } : t,
                    ),
                  }
                : l,
            );
            break;
          case "usage":
            setLive((l) => (l ? { ...l, usage: { input_tokens: e.input_tokens, output_tokens: e.output_tokens, cache_read_tokens: e.cache_read_tokens, cost: e.cost } } : l));
            break;
          case "error":
            setSending(false);
            // A missing chat is reported by the close (onGone), not as a turn error.
            if ((e as { gone?: boolean }).gone) break;
            h.current.onError(e.detail, e.info);
            break;
          case "fallback":
            // What streamed belonged to the attempt that hit the limit; it is
            // stored on its own row, and the new attempt paints from empty.
            setLive((l) => (l ? { ...l, text: "", thinking: "", tools: [], usage: null, status: e.note } : l));
            h.current.onFallback?.(e);
            break;
          case "turn_end":
            setLive(null);
            setPermissions([]);
            h.current.onTurnEnd(e.messages, e.usage);
            break;
          default:
            break;
        }
      };
      s.onclose = (ev) => {
        if (stale()) return;
        ws.current = null;
        setLive(null);
        setSending(false);
        setPermissions([]);
        if (closed) return;
        setSocket("closed");
        if (ev.code === 4404) {
          // The chat no longer exists: say so once and stop reconnecting.
          h.current.onGone?.();
          return;
        }
        retry = window.setTimeout(connect, Math.min(10000, 700 * 2 ** attempt++));
      };
      s.onerror = () => {
        if (!stale()) setSocket("error");
      };
    };
    connect();
    return () => {
      closed = true;
      if (retry) window.clearTimeout(retry);
      ws.current?.close();
      ws.current = null;
    };
  }, [project, ref]);

  const say = useCallback((
    text: string,
    opts: { thinking: boolean; effort?: string | null; coach?: { review_id: number; outcome: string } | null },
    images: { media_type: string; data: string }[] = [],
  ) => {
    const s = ws.current;
    if (!s || s.readyState !== WebSocket.OPEN) return false;
    setSending(true);
    s.send(JSON.stringify({
      type: "say",
      text,
      thinking: opts.thinking,
      ...(opts.effort ? { effort: opts.effort } : {}),
      ...(images.length ? { images } : {}),
      // Links the sent message to the prompt-coach review behind it.
      ...(opts.coach ? { coach: opts.coach } : {}),
    }));
    return true;
  }, []);

  const stop = useCallback(() => {
    ws.current?.send(JSON.stringify({ type: "cancel" }));
  }, []);

  /** Drop a request from view once it was answered here (the socket confirms it too). */
  const settle = useCallback((id: number) => setPermissions((all) => all.filter((x) => x.id !== id)), []);

  return { socket, live, sending, say, stop, running: live !== null, permissions, settle };
}
