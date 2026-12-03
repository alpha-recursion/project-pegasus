import { useEffect, useState, type KeyboardEvent } from "react";
import { AlertTriangle, CheckCircle2, RefreshCw, RotateCcw, Stethoscope, XCircle } from "lucide-react";
import { Card } from "../../components/ui/Layout";
import { Button } from "../../components/ui/Button";
import { Banner, ErrorState, SkeletonRows, Spinner } from "../../components/ui/Feedback";
import { api } from "../../api/client";
import { useResource } from "../../api/resource";
import { Field, Toggle } from "../../components/ui/Form";
import { useToast } from "../../components/ui/Toast";
import { desktop, type DesktopSettings as Settings } from "../../lib/desktop";

/** "CommandOrControl+Alt+P" -> "Ctrl + Alt + P", for people rather than Electron. */
export function shortcutLabel(accelerator: string): string {
  return accelerator
    .split("+")
    .map((part) => (part === "CommandOrControl" || part === "CmdOrCtrl" ? "Ctrl" : part))
    .join(" + ");
}

/** A key press as an Electron accelerator, or null while only modifiers are held. */
function accelerator(e: KeyboardEvent): string | null {
  const key = e.key;
  let main: string | null = null;
  if (/^[a-z0-9]$/i.test(key)) main = key.toUpperCase();
  else if (/^F([1-9]|1[0-2])$/.test(key)) main = key;
  else if (key === " ") main = "Space";
  if (!main) return null;
  const mods = [e.ctrlKey && "CommandOrControl", e.altKey && "Alt", e.shiftKey && "Shift"].filter(Boolean) as string[];
  // A global shortcut with no Ctrl or Alt would swallow ordinary typing in every app.
  if (!e.ctrlKey && !e.altKey) return null;
  return [...mods, main].join("+");
}

/**
 * The desktop app's own preferences (docs/DESKTOP-PLAN.md, phase 6). Shown only
 * inside the app: a browser has no global shortcut, tray or login item.
 */
export function DesktopSettings() {
  const [settings, setSettings] = useState<Settings | null>(null);
  const [recording, setRecording] = useState(false);
  const toast = useToast();

  useEffect(() => {
    void desktop?.settings?.().then(setSettings);
  }, []);

  const update = async (patch: Partial<Pick<Settings, "shortcut" | "openAtLogin" | "notifications">>) => {
    if (!desktop?.updateSettings) return;
    try {
      const next = await desktop.updateSettings(patch);
      setSettings(next);
      return next;
    } catch (e) {
      toast.error("Couldn't change that setting", e);
    }
  };

  if (!settings) return <SkeletonRows rows={3} />;

  return (
    <>
    <SystemCheck />
    <Card>
      <div className="stack">
        <Field
          label="Global shortcut"
          htmlFor="desktop-shortcut"
          error={settings.shortcutError}
          help={
            settings.shortcut
              ? "Brings Pegasus forward on the chat from any app; press it again to put it away."
              : "Off. Choose a shortcut to bring Pegasus forward from any app."
          }
          aside={
            <span className="row">
              {settings.shortcut !== settings.defaults.shortcut && (
                <Button size="sm" variant="ghost" icon={RotateCcw} onClick={() => void update({ shortcut: settings.defaults.shortcut })}>
                  Default
                </Button>
              )}
              {settings.shortcut && (
                <Button size="sm" variant="ghost" icon={XCircle} onClick={() => void update({ shortcut: "" })}>
                  Turn off
                </Button>
              )}
            </span>
          }
        >
          <input
            id="desktop-shortcut"
            className="input mono"
            readOnly
            value={recording ? "Press the keys…" : settings.shortcut ? shortcutLabel(settings.shortcut) : "None"}
            onFocus={() => setRecording(true)}
            onBlur={() => setRecording(false)}
            onKeyDown={(e) => {
              if (e.key === "Tab") return;
              e.preventDefault();
              if (e.key === "Escape") {
                (e.target as HTMLInputElement).blur();
                return;
              }
              const combo = accelerator(e);
              if (!combo) return;
              (e.target as HTMLInputElement).blur();
              void update({ shortcut: combo }).then((next) => {
                if (next && !next.shortcutError) toast.success("Shortcut set", shortcutLabel(combo));
              });
            }}
            aria-describedby="desktop-shortcut-hint"
          />
        </Field>
        <p id="desktop-shortcut-hint" className="muted">
          Click the box and press a combination with Ctrl or Alt. Avoid Ctrl + Shift + P: it is VS Code's command palette, and a global shortcut takes it over even inside VS Code.
        </p>

        <Toggle
          checked={settings.openAtLogin}
          onChange={(v) => void update({ openAtLogin: v })}
          label="Start with Windows"
          description="Opens in the tray when you sign in, so notifications reach you without opening the window."
        />
        {settings.openAtLogin !== settings.openAtLoginActual && (
          <Banner tone="warn">
            Windows reports this as {settings.openAtLoginActual ? "on" : "off"}; it may have been changed in Task Manager's Startup apps.
          </Banner>
        )}

        <Toggle
          checked={settings.notifications}
          onChange={(v) => void update({ notifications: v })}
          label="Notify me when a task needs me"
          description="A Windows notification when a task waits for review, fails its checks or is escalated, unless Pegasus is the window you're looking at."
        />
      </div>
    </Card>
    </>
  );
}

/**
 * Can this machine run PEGASUS (pegasus/doctor.py)? Asked when the section
 * opens and on demand - never polled, because each run starts the hook and
 * every agent CLI once.
 */
function SystemCheck() {
  const report = useResource("doctor", api.doctor, { staleMs: 0 });
  return (
    <Card
      title="System check"
      icon={Stethoscope}
      actions={
        <Button size="sm" variant="ghost" icon={RefreshCw} loading={report.loading || report.refreshing} onClick={() => void report.reload()}>
          Run again
        </Button>
      }
    >
      {report.error ? (
        <ErrorState error={report.error} onRetry={report.reload} compact />
      ) : !report.data ? (
        <div className="row"><Spinner /> Checking this computer…</div>
      ) : (
        <div className="stack">
          {!report.data.ready && (
            <Banner tone="danger">Something Pegasus needs is missing or broken. Fix the items marked below.</Banner>
          )}
          {report.data.ready && !report.data.has_agent && (
            <Banner tone="warn">No coding agent CLI was found. Chat needs Claude Code, the Antigravity CLI, or an API key.</Banner>
          )}
          <ul className="doctor-list">
            {report.data.checks.map((c) => (
              <li key={c.key} className={`doctor-item${c.ok ? "" : c.required ? " is-fail" : " is-warn"}`}>
                {c.ok ? <CheckCircle2 size={17} aria-hidden /> : c.required ? <XCircle size={17} aria-hidden /> : <AlertTriangle size={17} aria-hidden />}
                <div className="grow">
                  <div className="doctor-label">
                    {c.label}
                    <span className="sr-only">{c.ok ? " passed" : c.required ? " failed" : " not available"}</span>
                  </div>
                  <div className="muted mono doctor-detail">{c.detail}</div>
                  {!c.ok && c.fix && <div className="doctor-fix">{c.fix}</div>}
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </Card>
  );
}
