/**
 * Settings — the configuration in force, and the parts of it you can change.
 *
 * The previous version of this screen declared "the dashboard is a read-only
 * supervision surface" and printed an `pegasus` command next to every value. Two
 * of the values it printed were hardcoded strings that had never been read from
 * anywhere (`pytest -q`, `3600s`, `120,000`), and one of the commands it told
 * people to run did not exist. It was a picture of a settings screen.
 *
 * What replaces it obeys one rule: **every editable control writes through an
 * endpoint that calls a service something else reads.** The backend reports, for
 * each setting, the module and function that consumes it, and that string is
 * rendered under the control — so the claim "changing this does something" is
 * checkable rather than asserted.
 *
 * The corollary is that read-only things are shown as read-only, with the reason.
 * The repository path is the clearest case: branches, worktrees and every
 * recorded commit point at it, so offering a text field would be offering an
 * action that cannot be honoured.
 *
 * Nothing here keeps lifecycle state. Every save posts, then re-reads what the
 * server accepted; a refresh shows the same thing because the browser was never
 * the one holding it.
 */

import { useCallback, useEffect, useState } from "react";
import { Icon } from "./Icon";
import {
  api,
  type AgentRow,
  type Overview,
  type Project,
  type ProjectConfig,
  type SettingField,
  type SettingsView,
  errorText,
} from "../api";
import { StatusBanner } from "./StatusBanner";
import { ScreenHeader } from "./ScreenHeader";
import { tokens, sha, when } from "../utils/format";
import { useCurrency } from "../context/CurrencyContext";

interface SettingsScreenProps {
  currentProject: string | null;
  projects: Project[];
  overview: Overview | null;
  agents: AgentRow[];
  developerMode: boolean;
  onToggleDeveloperMode: () => void;
  onChanged: () => void | Promise<void>;
  onRegisterProject?: () => void;
}

type Draft = Record<string, string | number | boolean | null>;

export function SettingsScreen({
  currentProject,
  projects,
  overview,
  agents,
  developerMode,
  onToggleDeveloperMode,
  onChanged,
  onRegisterProject,
}: SettingsScreenProps) {
  const [settings, setSettings] = useState<SettingsView | null>(null);
  const [config, setConfig] = useState<ProjectConfig | null>(null);
  const [draft, setDraft] = useState<Draft>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);
  const { currency, setCurrency } = useCurrency();

  const reload = useCallback(async () => {
    try {
      const next = await api.settings();
      setSettings(next);
      setDraft({});
      if (currentProject) setConfig(await api.projectConfig(currentProject));
      setError(null);
    } catch (exc) {
      setError(errorText(exc));
    }
  }, [currentProject]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const dirty = Object.keys(draft).length > 0;
  const dirtyCount = Object.keys(draft).length;

  /**
   * Leaving with unsaved edits asks first.
   *
   * This screen is the only one in the product with a draft that is not sent as
   * you type, and it had nothing guarding it: clicking any item in the side
   * panel discarded the lot, silently, with the "unsaved changes" bar still on
   * screen saying they existed.
   *
   * Two exits need covering and they are different mechanisms. Closing the tab
   * or reloading is `beforeunload`, where the browser owns the wording and all
   * we may do is signal. Navigating inside the app is a router concern, so the
   * screen intercepts clicks on links within the shell and asks before letting
   * them through - `useBlocker` would be tidier but this project is not on a
   * data router, and switching it for a dialog would be a much larger change
   * than the dialog is worth.
   */
  useEffect(() => {
    if (!dirty) return;

    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      // Every current browser ignores the string and shows its own wording;
      // returning one is still what marks the event as cancelled.
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);

    const intercept = (event: MouseEvent) => {
      if (event.defaultPrevented || event.button !== 0) return;
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      const link = (event.target as HTMLElement | null)?.closest("a[href]");
      if (!link) return;
      const href = link.getAttribute("href") ?? "";
      // Only in-app navigation. An external link leaves through `beforeunload`,
      // which is the browser's job and already handled above.
      if (!href.startsWith("/") || href.startsWith("//")) return;
      if (href === window.location.pathname) return;
      const ok = window.confirm(
        `You have ${dirtyCount} unsaved setting${dirtyCount === 1 ? "" : "s"}. Leave without saving?`,
      );
      if (!ok) {
        event.preventDefault();
        event.stopPropagation();
      }
    };
    // Capture, so the decision happens before the router's own handler runs.
    document.addEventListener("click", intercept, true);

    return () => {
      window.removeEventListener("beforeunload", warn);
      document.removeEventListener("click", intercept, true);
    };
  }, [dirty, dirtyCount]);

  const save = async () => {
    if (!dirty) return;
    setBusy("settings");
    setError(null);
    try {
      const result = await api.saveSettings(draft);
      // Render what the backend accepted, not what was typed. If it clamped or
      // coerced a value, the screen must show the clamped one.
      setSettings(result.settings);
      setDraft({});
      const applied = Object.keys(result.applied).length;
      setSaved(`Saved ${applied} setting${applied === 1 ? "" : "s"}.`);
      window.setTimeout(() => setSaved(null), 4000);
      await onChanged();
    } catch (exc) {
      // The draft is deliberately *not* cleared. A failed save that also threw
      // away what was typed would make the retry a retype.
      setError(`${errorText(exc)} Your changes are still here; try saving again.`);
    } finally {
      setBusy(null);
    }
  };

  const groups = (settings?.groups ?? []).filter(
    (g) => developerMode || g.key !== "developer",
  );

  return (
    <div className="settings">
      {error && <StatusBanner variant="error">{error}</StatusBanner>}
      {saved && <StatusBanner variant="ok">{saved}</StatusBanner>}

      <ScreenHeader
        title="Settings"
        subtitle="Stored by the backend and read by the orchestrator. Values you cannot change say why."
        actions={
          <label className="toggle">
            <input
              type="checkbox"
              checked={developerMode}
              onChange={onToggleDeveloperMode}
            />
            <span>Developer mode</span>
          </label>
        }
      />
      <div className="settings-head">
      </div>

      {/* ── Display ─────────────────────────────────────────────────── */}
      <div className="panel">
        <div className="panel-header">
          <h2 className="section-label">Display</h2>
        </div>
        <div className="panel-body settings-grid">
          <div className="setting-row">
            <div className="setting-head">
              <label className="setting-label" htmlFor="setting-currency">
                Cost currency
              </label>
            </div>
            <p className="setting-help">
              Every cost is billed and stored in USD — this only converts what
              is shown here, at a fixed rate, and never changes what a
              provider actually charged.
            </p>
            <div className="setting-control">
              <select
                id="setting-currency"
                value={currency}
                onChange={(e) => setCurrency(e.target.value as "USD" | "INR")}
              >
                <option value="USD">USD ($)</option>
                <option value="INR">INR (₹)</option>
              </select>
            </div>
          </div>
        </div>
      </div>

      {/* ── Project ─────────────────────────────────────────────────── */}
      <ProjectSection
        config={config}
        project={currentProject}
        projects={projects}
        onChanged={async () => {
          await reload();
          await onChanged();
        }}
        setError={setError}
        onRegisterProject={onRegisterProject}
      />

      {/* ── The settings groups ─────────────────────────────────────── */}
      {settings && (
        <>
          <div className="panel">
            <div className="panel-header">
              <h2 className="section-label">Scope of these settings</h2>
            </div>
            <div className="panel-body">
              <p className="small muted note-flush">
                {settings.note}
              </p>
            </div>
          </div>

          {groups.map((group) => (
            <div className="panel" key={group.key}>
              <div className="panel-header">
                <h2 className="section-label">{group.label}</h2>
              </div>
              <div className="panel-body settings-grid">
                {group.settings.map((field) => (
                  <SettingRow
                    key={field.key}
                    field={field}
                    value={
                      field.key in draft ? draft[field.key] : (field.value as never)
                    }
                    onChange={(v) => setDraft({ ...draft, [field.key]: v })}
                    developerMode={developerMode}
                  />
                ))}
              </div>
            </div>
          ))}

          <div className={`settings-bar${dirty ? " dirty" : ""}`}>
            <span className="small muted">
              {dirty
                ? `${dirtyCount} unsaved change${dirtyCount === 1 ? "" : "s"}`
                : "No unsaved changes"}
            </span>
            <button
              type="button"
              className="act act-neutral"
              onClick={() => {
                // One edit is cheap to redo and confirming it is noise. Several
                // is work, and a misclick that silently destroys it is the
                // failure this guards.
                if (dirtyCount > 1) {
                  const ok = window.confirm(
                    `Discard ${dirtyCount} unsaved changes?`,
                  );
                  if (!ok) return;
                }
                setDraft({});
              }}
              disabled={!dirty || busy !== null}
            >
              Discard
            </button>
            <button
              type="button"
              className="act act-primary"
              onClick={() => void save()}
              disabled={!dirty || busy !== null}
            >
              {busy === "settings" ? "Saving…" : "Save changes"}
            </button>
          </div>
        </>
      )}

      {/* ── Providers and agents ────────────────────────────────────── */}
      <ProvidersSection
        overview={overview}
        onChanged={onChanged}
        setError={setError}
        project={currentProject}
      />
      <AgentsSection agents={agents} onChanged={onChanged} setError={setError} />
    </div>
  );
}

/* ------------------------------------------------------------------------- */

function SettingRow({
  field,
  value,
  onChange,
  developerMode,
}: {
  field: SettingField;
  value: string | number | boolean | null;
  onChange: (value: string | number | boolean | null) => void;
  developerMode: boolean;
}) {
  const id = `setting-${field.key}`;
  return (
    // Title, then description, then control, then secondary information. The
    // previous order put a "default"/"set by you" tag immediately after the
    // label with no styling to separate them, which is what rendered as
    // "Tasks running at oncedefault".
    <div className="setting-row">
      <div className="setting-head">
        <label className="setting-label" htmlFor={id}>{field.label}</label>
        {field.source === "CONFIGURED" && (
          <span className="source-tag configured">Set by you</span>
        )}
      </div>

      {field.help && <p className="setting-help">{field.help}</p>}
      {field.warning && (
        <p className="setting-warning">
          <Icon name="alert-triangle" /> {field.warning}
        </p>
      )}

      <div className="setting-control">
        {field.type === "bool" ? (
          <label className="toggle">
            <input
              id={id}
              type="checkbox"
              checked={Boolean(value)}
              onChange={(e) => onChange(e.target.checked)}
            />
            <span>{value ? "on" : "off"}</span>
          </label>
        ) : field.type === "choice" ? (
          <select
            id={id}
            value={String(value ?? "")}
            onChange={(e) => onChange(e.target.value)}
          >
            {field.choices.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </select>
        ) : (
          <input
            id={id}
            type={field.type === "text" ? "text" : "number"}
            value={value === null || value === undefined ? "" : String(value)}
            placeholder={
              field.nullable ? "no limit" : String(field.default ?? "")
            }
            min={field.minimum ?? undefined}
            max={field.maximum ?? undefined}
            onChange={(e) =>
              onChange(e.target.value === "" ? null : e.target.value)
            }
          />
        )}
      </div>

      {/* Which module consumes this value is implementation metadata: useful
          when debugging the orchestrator, noise when configuring it. It answers
          none of "what is this / what should I set it to", so it lives behind
          developer mode rather than under every field. */}
      {developerMode && field.read_by && (
        <p className="setting-reader">
          read by <code>{field.read_by}</code>
        </p>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------------- */

function ProjectSection({
  config,
  project,
  projects,
  onChanged,
  setError,
  onRegisterProject,
}: {
  config: ProjectConfig | null;
  project: string | null;
  projects: Project[];
  onChanged: () => void | Promise<void>;
  setError: (e: string | null) => void;
  onRegisterProject?: () => void;
}) {
  const [kind, setKind] = useState("TEST");
  const [command, setCommand] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [detected, setDetected] = useState<
    { kind: string; command: string }[] | null
  >(null);

  if (!config || !project) {
    return (
      <div className="panel">
        <div className="panel-body muted small">
          {projects.length === 0
            ? "No projects registered. Register a repository with `pegasus init <repo>`."
            : "Loading project configuration…"}
        </div>
      </div>
    );
  }

  const act = async (label: string, fn: () => Promise<unknown>) => {
    setBusy(label);
    setError(null);
    try {
      await fn();
      await onChanged();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(null);
    }
  };

  return (
    <>
      <div className="panel">
        <div className="panel-header">
          <h2 className="section-label">Repository</h2>
          <span className="section-subtitle">read-only</span>
        </div>
        <div className="panel-body">
          <div className="kv">
            <span>path</span>
            <span className="mono">{config.repo.path}</span>
            <span>default branch</span>
            <span className="mono">{config.repo.default_branch}</span>
            <span>head</span>
            <span className="mono">{config.repo.head ? sha(config.repo.head) : "—"}</span>
            <span>on disk</span>
            <span className={config.repo.exists ? "ok" : "bad"}>
              {config.repo.exists ? "present" : "missing"}
            </span>
          </div>
          <p className="small muted note-flush-end">
            {config.repo.why_read_only}
          </p>
          {onRegisterProject && (
            <div className="spaced-lg">
              <button
                type="button"
                className="ghost"
                onClick={onRegisterProject}
              >
                + Register another repository…
              </button>
            </div>
          )}
        </div>
      </div>

      <div className="panel">
        <div className="panel-header">
          <h2 className="section-label">Verification commands</h2>
          <span className="section-subtitle">
            these decide whether a task is done — the agent's own report never does
          </span>
        </div>
        <div className="panel-body">
          {!config.can_complete_tasks && (
            <StatusBanner variant="warn">{config.why_not}</StatusBanner>
          )}
          <table>
            <thead>
              <tr>
                <th>check</th>
                <th>command</th>
                <th>source</th>
                <th>timeout</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {config.verification_commands.map((c) => (
                <tr key={c.id}>
                  <td className="mono">{c.kind}</td>
                  <td className="mono small">{c.command}</td>
                  <td>
                    <span className={`source-tag ${c.source.toLowerCase()}`}>
                      {c.source === "CONFIGURED" ? "set by you" : "detected"}
                    </span>
                  </td>
                  <td className="mono small">{c.timeout_seconds}s</td>
                  <td>
                    <button
                      type="button"
                      className="ghost"
                      disabled={busy !== null}
                      onClick={() =>
                        void act("del", () =>
                          api.deleteVerificationCommand(project, c.id),
                        )
                      }
                    >
                      Remove
                    </button>
                  </td>
                </tr>
              ))}
              {config.verification_commands.length === 0 && (
                <tr>
                  <td colSpan={5} className="muted">
                    None configured.
                  </td>
                </tr>
              )}
            </tbody>
          </table>

          <div className="inline-add">
            <select value={kind} onChange={(e) => setKind(e.target.value)}>
              {config.check_kinds.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
            <input
              type="text"
              value={command}
              placeholder="uv run pytest -q"
              onChange={(e) => setCommand(e.target.value)}
            />
            <button
              type="button"
              className="ghost"
              disabled={!command.trim() || busy !== null}
              onClick={() =>
                void act("add", async () => {
                  await api.setVerificationCommand(project, {
                    kind,
                    command: command.trim(),
                  });
                  setCommand("");
                })
              }
            >
              {busy === "add" ? "Saving…" : "Add / replace"}
            </button>
          </div>

          <div className="detected-row">
            <button
              type="button"
              className="ghost"
              disabled={busy !== null}
              onClick={() =>
                void act("detect", async () => {
                  const found = await api.detectedConfig(project);
                  setDetected(found.commands);
                })
              }
            >
              {busy === "detect" ? "Looking…" : "Suggest from the repository"}
            </button>
            {detected && detected.length === 0 && (
              <span className="small muted">
                Nothing recognisable — add the command by hand.
              </span>
            )}
            {detected?.map((d) => (
              <button
                key={`${d.kind}:${d.command}`}
                type="button"
                className="chip"
                disabled={busy !== null}
                onClick={() =>
                  void act("add", () =>
                    api.setVerificationCommand(project, {
                      kind: d.kind,
                      command: d.command,
                    }),
                  )
                }
              >
                + {d.kind}: {d.command}
              </button>
            ))}
          </div>
          <p className="small muted note-flush-end">
            Detection suggests; configuration decides. Adding a suggestion stores it
            as yours, which retires the detected one.
          </p>
        </div>
      </div>

      <div className="panel">
        <div className="panel-header">
          <h2 className="section-label">Baseline</h2>
          <span className="section-subtitle">
            what was already failing, so a task is blamed only for what it broke
          </span>
        </div>
        <div className="panel-body">
          {config.baseline ? (
            <div className="kv">
              <span>commit</span>
              <span className="mono">{sha(config.baseline.commit_sha)}</span>
              <span>captured</span>
              <span>{when(config.baseline.captured_at)}</span>
              <span>already failing</span>
              <span className="mono">{config.baseline.failing.length}</span>
            </div>
          ) : (
            <StatusBanner variant="warn">
              No baseline has been captured. Verification has nothing to compare
              against.
            </StatusBanner>
          )}
          <button
            type="button"
            className="act act-neutral"
            disabled={busy !== null || !config.can_complete_tasks}
            onClick={() => void act("baseline", () => api.captureBaseline(project))}
          >
            {busy === "baseline" ? "Running the checks…" : "Capture baseline now"}
          </button>
          <p className="small muted note-flush-end">
            This runs the project's own checks and takes as long as they take.
          </p>
        </div>
      </div>
    </>
  );
}

/* ------------------------------------------------------------------------- */

function ProvidersSection({
  overview,
  project,
  onChanged,
  setError,
}: {
  overview: Overview | null;
  project: string | null;
  onChanged: () => void | Promise<void>;
  setError: (e: string | null) => void;
}) {
  const [edits, setEdits] = useState<Record<string, Record<string, string>>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const budget = overview?.budget;
  const { formatCost } = useCurrency();

  const save = async (label: string) => {
    const [name, account = "default"] = label.split("/");
    const values = edits[label] ?? {};
    setBusy(label);
    setError(null);
    try {
      await api.updateProvider({
        name,
        account,
        ...(values.max_concurrent !== undefined
          ? { max_concurrent: Number(values.max_concurrent) }
          : {}),
        ...(values.daily_token_budget !== undefined
          ? {
              daily_token_budget:
                values.daily_token_budget === "" ? null : Number(values.daily_token_budget),
            }
          : {}),
        ...(values.daily_cost_budget !== undefined
          ? {
              daily_cost_budget:
                values.daily_cost_budget === "" ? null : Number(values.daily_cost_budget),
            }
          : {}),
      });
      setEdits((e) => ({ ...e, [label]: {} }));
      await onChanged();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(null);
    }
  };

  const field = (label: string, key: string, fallback: string) =>
    edits[label]?.[key] ?? fallback;

  const set = (label: string, key: string, value: string) =>
    setEdits((e) => ({ ...e, [label]: { ...(e[label] ?? {}), [key]: value } }));

  return (
    <div className="panel">
      <div className="panel-header">
        <h2 className="section-label">Provider accounts</h2>
        <span className="section-subtitle">
          caps are per account, not per vendor — that is what makes spreading work
          across accounts mean anything
        </span>
      </div>
      <div className="panel-body">
        <table>
          <thead>
            <tr>
              <th>account</th>
              <th>used today</th>
              <th>at once</th>
              <th>daily tokens</th>
              <th>daily cost</th>
              <th>state</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {(budget?.providers ?? []).map((p) => {
              const changed = Object.values(edits[p.name] ?? {}).length > 0;
              return (
                <tr key={p.name}>
                  <td className="mono">{p.name}</td>
                  <td className="small mono">
                    {tokens(p.tokens_today)} tok · {formatCost(p.cost_today)}
                  </td>
                  <td>
                    <input
                      className="mini"
                      type="number"
                      min={1}
                      value={field(p.name, "max_concurrent", String(p.max_concurrent))}
                      onChange={(e) => set(p.name, "max_concurrent", e.target.value)}
                    />
                  </td>
                  <td>
                    <input
                      className="mini"
                      type="number"
                      placeholder="unlimited"
                      value={field(
                        p.name,
                        "daily_token_budget",
                        p.daily_token_budget === null ? "" : String(p.daily_token_budget),
                      )}
                      onChange={(e) => set(p.name, "daily_token_budget", e.target.value)}
                    />
                  </td>
                  <td>
                    <input
                      className="mini"
                      type="number"
                      step="0.01"
                      placeholder="unlimited"
                      value={field(
                        p.name,
                        "daily_cost_budget",
                        p.daily_cost_budget === null ? "" : String(p.daily_cost_budget),
                      )}
                      onChange={(e) => set(p.name, "daily_cost_budget", e.target.value)}
                    />
                  </td>
                  <td className={p.exhausted ? "bad" : "ok"}>
                    {p.exhausted ? "exhausted" : "available"}
                  </td>
                  <td>
                    <button
                      type="button"
                      className="ghost"
                      disabled={!changed || busy !== null}
                      onClick={() => void save(p.name)}
                    >
                      {busy === p.name ? "Saving…" : "Save"}
                    </button>
                  </td>
                </tr>
              );
            })}
            {(!budget || budget.providers.length === 0) && (
              <tr>
                <td colSpan={7} className="muted">
                  No provider accounts. Registering an agent creates one.
                </td>
              </tr>
            )}
          </tbody>
        </table>

        {budget && (
          <div className="breaker-row">
            <div>
              <strong className={budget.scheduling_halted ? "bad" : ""}>
                {budget.scheduling_halted
                  ? "Scheduling is halted"
                  : "Scheduling is running"}
              </strong>
              <p className="small muted note-under">
                {budget.consecutive_failures} consecutive failure
                {budget.consecutive_failures === 1 ? "" : "s"} against a
                threshold of {budget.threshold}.{" "}
                {budget.scheduling_halted
                  ? "Clearing this restarts the streak; it does not delete a run or move the threshold."
                  : "Cancelled and paused runs do not count."}
              </p>
            </div>
            {budget.scheduling_halted && project && (
              <button
                type="button"
                className="act act-neutral"
                disabled={busy !== null}
                onClick={() =>
                  void (async () => {
                    setBusy("breaker");
                    try {
                      await api.resetBreaker(project);
                      await onChanged();
                    } catch (exc) {
                      setError(errorText(exc));
                    } finally {
                      setBusy(null);
                    }
                  })()
                }
              >
                {busy === "breaker" ? "Clearing…" : "Clear and resume scheduling"}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------------- */

function AgentsSection({
  agents,
  onChanged,
  setError,
}: {
  agents: AgentRow[];
  onChanged: () => void | Promise<void>;
  setError: (e: string | null) => void;
}) {
  const [busy, setBusy] = useState<string | null>(null);

  const toggle = async (name: string, enabled: boolean) => {
    setBusy(name);
    setError(null);
    try {
      await api.setAgentEnabled(name, enabled);
      await onChanged();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="panel">
      <div className="panel-header">
        <h2 className="section-label">Agents</h2>
        <span className="section-subtitle">
          capability is what the probe found, not what the adapter is called
        </span>
      </div>
      <div className="panel-body">
        {agents.length === 0 && (
          <p className="muted small note-flush">
            No agents registered.
          </p>
        )}
        {agents.map((row) => {
          const caps =
            ((row.agent as { capabilities?: Record<string, unknown> }).capabilities ??
              {}) as Record<string, unknown>;
          const hook = caps["permission_hook"] === true;
          const enabled = (row.agent as { enabled?: boolean }).enabled !== false;
          return (
            <div key={row.agent.id} className="agent-config">
              <div className="agent-config-head">
                <strong>{row.agent.name}</strong>
                <span className="mono small dim">
                  {row.agent.adapter} {row.agent.version ?? ""}
                </span>
                <span className="mono small dim">
                  {row.provider.name}/{row.provider.account_label}
                </span>
                <span className="spacer" />
                <label className="toggle">
                  <input
                    type="checkbox"
                    checked={enabled}
                    disabled={busy !== null}
                    onChange={(e) => void toggle(row.agent.name, e.target.checked)}
                  />
                  <span>{enabled ? "in rotation" : "disabled"}</span>
                </label>
              </div>
              <p className={`small note-flush ${hook ? "muted" : "warn"}`}>
                {hook
                  ? "Enforces file scope at the tool boundary — an edit outside the task's paths is refused as it is made."
                  : "Reports that it cannot enforce file scope, so it is refused at launch unless the safety override is off. That is the intended behaviour."}
              </p>
              {Object.keys(caps).length === 0 && (
                <p className="small warn note-flush">
                  No capability probe recorded. Re-probe from the Agents screen.
                </p>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

