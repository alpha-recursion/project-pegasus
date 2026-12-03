import { createContext, useCallback, useContext, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { CheckCircle2, CircleAlert, Info, X } from "lucide-react";
import { errorText } from "./Feedback";

type Tone = "success" | "error" | "info";
interface ToastItem {
  id: number;
  tone: Tone;
  title: string;
  body?: string;
}

interface ToastApi {
  success: (title: string, body?: string) => void;
  info: (title: string, body?: string) => void;
  error: (title: string, error?: unknown) => void;
}

const Ctx = createContext<ToastApi | null>(null);
let seq = 0;

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastItem[]>([]);
  const dismiss = useCallback((id: number) => setItems((all) => all.filter((t) => t.id !== id)), []);
  const push = useCallback(
    (tone: Tone, title: string, body?: string) => {
      const id = ++seq;
      setItems((all) => [...all.slice(-3), { id, tone, title, body }]);
      window.setTimeout(() => dismiss(id), tone === "error" ? 8000 : 4500);
    },
    [dismiss],
  );
  const api: ToastApi = {
    success: (t, b) => push("success", t, b),
    info: (t, b) => push("info", t, b),
    error: (t, e) => push("error", t, e === undefined ? undefined : errorText(e)),
  };
  const Icon = { success: CheckCircle2, error: CircleAlert, info: Info };
  return (
    <Ctx.Provider value={api}>
      {children}
      {createPortal(
        <div className="toasts" aria-live="polite">
          {items.map((t) => {
            const I = Icon[t.tone];
            return (
              <div key={t.id} className={`toast toast-${t.tone}`} role={t.tone === "error" ? "alert" : "status"}>
                <I size={18} strokeWidth={1.75} aria-hidden className="toast-icon" />
                <div className="grow">
                  <div className="toast-title">{t.title}</div>
                  {t.body && <div className="toast-body">{t.body}</div>}
                </div>
                <button type="button" className="toast-x" aria-label="Dismiss" onClick={() => dismiss(t.id)}>
                  <X size={14} />
                </button>
              </div>
            );
          })}
        </div>,
        document.body,
      )}
    </Ctx.Provider>
  );
}

export function useToast(): ToastApi {
  const api = useContext(Ctx);
  if (!api) throw new Error("useToast outside ToastProvider");
  return api;
}
