import { useEffect, useMemo, useState } from "react";
import { NavLink, Navigate, useParams } from "react-router-dom";
import type { LucideIcon } from "lucide-react";
import {
  Settings as SettingsIcon, Gauge, ShieldCheck, Wrench, FolderGit2, FlaskConical, Bot, Plus, Trash2, Camera, Lock,
  Sparkles, Save, RotateCcw, Monitor, KeyRound, Boxes, SlidersHorizontal,
} from "lucide-react";
import { isDesktop } from "../../lib/desktop";
import { ModelsBody } from "../Models";
import { setShowOrchestration, useShowOrchestration } from "../../shell/layout";
import { AccountsSettings } from "./AccountsSettings";
import { DesktopSettings } from "./DesktopSettings";
import { WipeWorkData } from "./WipeWorkData";
import { RecentlyRemoved } from "./RecentlyRemoved";
import { EmptyChats } from "./EmptyChats";
import { TIER_LABEL, useActiveTier } from "../../lib/tier";
import { PageHeader, Card, KeyValues } from "../../components/ui/Layout";
import { Button, IconButton } from "../../components/ui/Button";
import { Chip } from "../../components/ui/Badge";
import { Banner, EmptyState, ErrorState, SkeletonRows, errorText } from "../../components/ui/Feedback";
import { Field, Input, Select, Toggle } from "../../components/ui/Form";
import { DataTable } from "../../components/ui/DataTable";
import { ConfirmDialog } from "../../components/ui/Dialog";
import { Code } from "../../components/ui/CodeBlock";
import { useToast } from "../../components/ui/Toast";
import { useProject } from "../../shell/ProjectContext";
import { api } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import { duration, relativeTime, shortSha, pluralize, absoluteTime } from "../../lib/format";
import type { Provider, SettingDef, VerificationCommand } from "../../api/types";

// Chat-first order (docs/PLAN-CHAT-FIRST.md §4): what a person signing in and
// picking a model needs comes first; workspace knobs that mostly govern tasks last.
const SECTIONS: { group: string; items: { key: string; label: string; icon: LucideIcon; description: string }[] }[] = [
  {
    group: "Accounts & models",
    items: [
      { key: "ai-accounts", label: "AI accounts", icon: KeyRound, description: "Sign in to Claude Code and Gemini (Antigravity). Pegasus never sees your password." },
      { key: "models", label: "Models", icon: Boxes, description: "Every model chat can use. Switching mid-conversation keeps the thread; only the prompt cache starts cold." },
    ],
  },
  {
    group: "This project",
    items: [
      { key: "repository", label: "Repository", icon: FolderGit2, description: "The repository this project works on." },
      { key: "verification", label: "Verification", icon: FlaskConical, description: "The checks a chat can run, and the baseline they are judged against." },
    ],
  },
  {
    group: "Workspace (all projects in this tier)",
    items: [
      { key: "chat", label: "Chat", icon: Sparkles, description: "The Gemini prompt coach, and which model a chat continues on at a usage limit." },
      { key: "safety", label: "Safety", icon: ShieldCheck, description: "How file scope and shell commands are enforced." },
      { key: "providers", label: "Providers", icon: Bot, description: "Concurrency and daily budgets per provider account." },
      { key: "execution", label: "Execution", icon: Gauge, description: "Parallelism, default budgets and the failure breaker." },
      { key: "developer", label: "Developer", icon: Wrench, description: "Branch names and workspace retention." },
    ],
  },
  // Only inside the desktop app: a browser has no global shortcut, tray or login item.
  ...(isDesktop
    ? [{
        group: "This computer",
        items: [{ key: "desktop", label: "Desktop app", icon: Monitor, description: "Global shortcut, starting with Windows, and notifications." }],
      }]
    : []),
  {
    group: "App",
    items: [
      { key: "advanced", label: "Advanced", icon: SlidersHorizontal, description: "Screens most people never need." },
    ],
  },
];

const ALL = SECTIONS.flatMap((s) => s.items);

/** Settings → Advanced: the switch that brings the frozen orchestration screens back. */
function Advanced() {
  const orchestration = useShowOrchestration();
  return (
    <div className="stack">
      <Card>
        <Toggle
          checked={orchestration}
          onChange={setShowOrchestration}
          label="Show orchestration screens"
          description="Tasks, Review queue, Schedule, Graph, Activity, Agents and Logs, for running autonomous agents in their own worktrees. Hidden by default; nothing is deleted either way, and links to them keep working."
        />
      </Card>
      <EmptyChats />
      <RecentlyRemoved />
      <WipeWorkData />
    </div>
  );
}

export default function SettingsScreen() {
  const { section } = useParams();
  const { project } = useProject();
  const tier = useActiveTier();
  if (!section) return <Navigate to={`/p/${encodeURIComponent(project)}/settings/ai-accounts`} replace />;
  const current = ALL.find((s) => s.key === section) ?? ALL[0];

  return (
    <div className="settings-page">
      <div className="settings-page-header">
        <PageHeader
          icon={SettingsIcon}
          title="Settings"
          description={`Workspace settings apply to every ${TIER_LABEL[tier]} project on this machine; project settings apply here only.`}
        />
      </div>
      <div className="settings">
        <nav className="settings-nav" aria-label="Settings sections">
          {SECTIONS.map((g) => (
            <div key={g.group} className="settings-nav-group">
              <div className="settings-nav-label">{g.group}</div>
              {g.items.map((s) => (
                <NavLink key={s.key} to={`/p/${encodeURIComponent(project)}/settings/${s.key}`} className={({ isActive }) => `settings-link${isActive ? " is-active" : ""}`}>
                  <s.icon size={17} strokeWidth={1.6} aria-hidden />
                  {s.label}
                </NavLink>
              ))}
            </div>
          ))}
        </nav>
        <div className="settings-body">
          <div className="settings-head">
            <h2 className="section-title"><current.icon size={18} strokeWidth={1.6} aria-hidden /> {current.label}</h2>
            <p className="section-desc">{current.description}</p>
          </div>
          <div className="settings-options">
            {["chat", "execution", "safety", "developer"].includes(current.key) && <GlobalGroup group={current.key} />}
            {current.key === "repository" && <Repository project={project} />}
            {current.key === "verification" && <Verification project={project} />}
            {current.key === "providers" && <Providers project={project} />}
            {current.key === "desktop" && <DesktopSettings />}
            {current.key === "ai-accounts" && <AccountsSettings />}
            {current.key === "models" && <ModelsBody />}
            {current.key === "advanced" && <Advanced />}
          </div>
        </div>
      </div>
    </div>
  );
}

/* ---------------- Workspace settings (generated from /api/settings) ---------------- */

function toInput(v: unknown): string {
  return v === null || v === undefined ? "" : String(v);
}

function GlobalGroup({ group }: { group: string }) {
  const settings = useResource("settings", api.settings);
  const [draft, setDraft] = useState<Record<string, string | boolean>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();
  const g = settings.data?.groups.find((x) => x.key === group);

  useEffect(() => {
    setDraft({});
    setError(null);
  }, [group, settings.data]);

  const value = (s: SettingDef) => (s.key in draft ? draft[s.key] : s.type === "bool" ? Boolean(s.value) : toInput(s.value));
  const dirty = Object.keys(draft).filter((k) => {
    const s = g?.settings.find((x) => x.key === k);
    if (!s) return false;
    return s.type === "bool" ? draft[k] !== Boolean(s.value) : draft[k] !== toInput(s.value);
  });

  const save = async () => {
    if (!g) return;
    const values: Record<string, unknown> = {};
    for (const k of dirty) {
      const s = g.settings.find((x) => x.key === k)!;
      const raw = draft[k];
      if (s.type === "bool") values[k] = raw;
      else if (s.type === "int" || s.type === "float") values[k] = raw === "" ? null : Number(raw);
      else values[k] = raw;
    }
    setBusy(true);
    setError(null);
    try {
      await api.saveSettings(values);
      toast.success("Settings saved", `${pluralize(dirty.length, "setting")} updated.`);
      invalidate("settings");
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  if (settings.error) return <div className="card"><ErrorState error={settings.error} onRetry={settings.reload} /></div>;
  if (!g) return <div className="card"><SkeletonRows rows={4} cols={2} /></div>;

  return (
    <div className="stack-lg">
      {error && <Banner tone="danger">{error}</Banner>}
      <div className="card settings-card">
        {g.settings.map((s) => {
          const v = value(s);
          const numeric = s.type === "int" || s.type === "float";
          const bad = numeric && typeof v === "string" && v !== "" && Number.isNaN(Number(v));
          const range = numeric && (s.minimum !== null || s.maximum !== null) ? `Between ${s.minimum ?? "…"} and ${s.maximum ?? "…"}.` : "";
          return (
            <div className="setting-row" key={s.key}>
              <div className="setting-text">
                <div className="setting-label">
                  {s.label}
                  <Chip tone={s.source === "CONFIGURED" ? "accent" : "plain"}>{s.source === "CONFIGURED" ? "Configured" : "Default"}</Chip>
                  {s.developer_only && <Chip tone="plain">Developer</Chip>}
                </div>
                <p className="setting-help">{s.help}</p>
                <p className="setting-meta">
                  <Code>{s.key}</Code> · default {s.default === null ? "none" : String(s.default)} {range}
                </p>
                {s.warning && <Banner tone="warn">{s.warning}</Banner>}
              </div>
              <div className="setting-control">
                {s.type === "bool" ? (
                  <Toggle checked={Boolean(v)} onChange={(x) => setDraft({ ...draft, [s.key]: x })} label={<span className="sr-only">{s.label}</span>} />
                ) : s.type === "model" ? (
                  // A model of the other vendor (phase 7's fallback); empty picks one automatically.
                  <Select value={v === null || v === undefined ? "" : String(v)} onChange={(e) => setDraft({ ...draft, [s.key]: e.target.value })} aria-label={s.label}>
                    <option value="">Automatic</option>
                    {(s.model_choices ?? []).map((c) => <option key={c.key} value={c.key}>{c.display_name}</option>)}
                  </Select>
                ) : s.type === "choice" ? (
                  <Select value={String(v)} onChange={(e) => setDraft({ ...draft, [s.key]: e.target.value })} aria-label={s.label}>
                    {(s.choices ?? []).map((c) => <option key={c} value={c}>{c}</option>)}
                  </Select>
                ) : (
                  <div>
                    <Input
                      value={String(v)}
                      mono={s.type === "text"}
                      inputMode={numeric ? "decimal" : undefined}
                      placeholder={s.nullable ? "No limit" : undefined}
                      onChange={(e) => setDraft({ ...draft, [s.key]: e.target.value })}
                      aria-label={s.label}
                      aria-invalid={bad || undefined}
                    />
                    {bad && <div className="field-error">Enter a number.</div>}
                  </div>
                )}
              </div>
            </div>
          );
        })}
      </div>
      <div className="settings-save">
        <span className="muted">{dirty.length ? `${pluralize(dirty.length, "unsaved change")}` : "All changes saved"}</span>
        <span className="spacer" />
        <Button variant="ghost" icon={RotateCcw} disabled={!dirty.length || busy} onClick={() => setDraft({})}>Discard</Button>
        <Button variant="primary" icon={Save} loading={busy} disabled={!dirty.length} onClick={save}>Save changes</Button>
      </div>
    </div>
  );
}

/* ---------------- Repository ---------------- */

function Repository({ project }: { project: string }) {
  const config = useResource(`p:${project}:config`, () => api.config(project));
  if (config.error) return <div className="card"><ErrorState error={config.error} onRetry={config.reload} /></div>;
  if (!config.data) return <div className="card"><SkeletonRows rows={5} cols={2} /></div>;
  const r = config.data.repo;
  const langs = (config.data.stack?.languages as string[] | undefined) ?? [];
  return (
    <div className="stack-lg">
      <Card title="Repository" icon={FolderGit2} actions={<Chip icon={Lock}>Read-only</Chip>}>
        <KeyValues
          items={[
            ["Path", <Code title={r.path}>{r.path}</Code>],
            ["Found on disk", r.exists ? "Yes" : <span className="danger-text">No: the folder is missing</span>],
            ["Default branch", <Code>{r.default_branch}</Code>],
            ["Current branch", r.current_branch ? <Code>{r.current_branch}</Code> : "—"],
            ["Head", r.head ? <Code>{shortSha(r.head)}</Code> : "—"],
            ["Detected stack", langs.length ? <span className="row-wrap">{langs.map((l) => <Chip key={l}>{l}</Chip>)}</span> : <span className="muted">Nothing detected</span>],
          ]}
        />
        <p className="field-help" style={{ marginTop: 16 }}>{r.why_read_only}</p>
      </Card>
    </div>
  );
}

/* ---------------- Verification ---------------- */

function Verification({ project }: { project: string }) {
  const key = `p:${project}:config`;
  const config = useResource(key, () => api.config(project));
  const detected = useResource(`p:${project}:detected`, () => api.detected(project), { staleMs: 60000 });
  const [kind, setKind] = useState("TEST");
  const [command, setCommand] = useState("");
  const [dir, setDir] = useState("");
  const [timeout, setTimeoutS] = useState("1800");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [removing, setRemoving] = useState<VerificationCommand | null>(null);
  const [capturing, setCapturing] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const toast = useToast();

  useEffect(() => {
    if (!capturing) return;
    const start = Date.now();
    const t = window.setInterval(() => setElapsed((Date.now() - start) / 1000), 500);
    return () => window.clearInterval(t);
  }, [capturing]);

  const add = async (body: { kind: string; command: string; working_dir?: string; timeout_seconds?: number }) => {
    setBusy(true);
    setError(null);
    try {
      await api.addCommand(project, body);
      invalidate(key);
      setCommand("");
      setDir("");
      toast.success("Check added");
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const capture = async () => {
    setCapturing(true);
    setElapsed(0);
    try {
      await api.captureBaseline(project);
      toast.success("Baseline captured", "Tasks are now judged against what was already failing at this commit.");
      invalidate(`p:${project}:`);
    } catch (e) {
      toast.error("Couldn't capture the baseline", e);
    } finally {
      setCapturing(false);
    }
  };

  if (config.error) return <div className="card"><ErrorState error={config.error} onRetry={config.reload} /></div>;
  if (!config.data) return <div className="card"><SkeletonRows rows={5} cols={3} /></div>;
  const c = config.data;
  const existing = new Set(c.verification_commands.map((v) => `${v.kind}:${v.command}`));
  const suggestions = (detected.data?.commands ?? []).filter((s) => !existing.has(`${s.kind}:${s.command}`));
  const b = c.baseline;

  return (
    <div className="stack-lg">
      {!c.can_complete_tasks && (
        <Banner tone="warn">
          <strong>Tasks can't complete yet.</strong> {c.why_not ?? "Add at least one check."} "Nothing to check" is never treated as a pass.
        </Banner>
      )}

      <Card padded={false} title="Checks" icon={FlaskConical}>
        {c.verification_commands.length === 0 ? (
          <EmptyState icon={FlaskConical} title="No checks configured" compact>Add the commands that prove a change works: tests first, then lint, typecheck or build.</EmptyState>
        ) : (
          <div className="card-table">
            <DataTable<VerificationCommand>
              dense
              rows={c.verification_commands}
              rowKey={(v) => v.id}
              columns={[
                { key: "kind", header: "Kind", width: 120, render: (v) => <Chip tone="info">{v.kind.toLowerCase()}</Chip> },
                { key: "cmd", header: "Command", primary: true, render: (v) => <span className="mono">{v.command}</span> },
                { key: "dir", header: "Directory", hideBelow: "lg", render: (v) => (v.working_dir ? <span className="mono">{v.working_dir}</span> : <span className="faint">root</span>) },
                { key: "timeout", header: "Timeout", hideBelow: "md", width: 110, render: (v) => duration(v.timeout_seconds) },
                { key: "src", header: "Source", width: 120, render: (v) => <Chip tone={v.source === "CONFIGURED" ? "accent" : "plain"}>{v.source === "CONFIGURED" ? "Configured" : "Detected"}</Chip> },
                { key: "x", header: "", width: 52, render: (v) => <IconButton icon={Trash2} size="sm" label={`Remove ${v.command}`} onClick={() => setRemoving(v)} /> },
              ]}
            />
          </div>
        )}
        <form
          className="add-check"
          onSubmit={(e) => {
            e.preventDefault();
            if (!command.trim()) return setError("Enter the command to run.");
            void add({ kind, command: command.trim(), working_dir: dir.trim() || undefined, timeout_seconds: Number(timeout) || 1800 });
          }}
        >
          <Field label="Kind">
            <Select value={kind} onChange={(e) => setKind(e.target.value)}>
              {(c.check_kinds.length ? c.check_kinds : ["TEST", "LINT", "TYPECHECK", "BUILD", "E2E"]).map((k) => <option key={k} value={k}>{k.toLowerCase()}</option>)}
            </Select>
          </Field>
          <Field label="Command" error={error}>
            <Input mono value={command} onChange={(e) => setCommand(e.target.value)} placeholder="python -m pytest -q" />
          </Field>
          <Field label="Directory" optional>
            <Input mono value={dir} onChange={(e) => setDir(e.target.value)} placeholder="root" />
          </Field>
          <Field label="Timeout (s)">
            <Input inputMode="numeric" value={timeout} onChange={(e) => setTimeoutS(e.target.value)} />
          </Field>
          <Button type="submit" variant="primary" icon={Plus} loading={busy}>Add check</Button>
        </form>
      </Card>

      {suggestions.length > 0 && (
        <Card title="Detected in the repository" icon={Sparkles}>
          <p className="muted" style={{ marginBottom: 12 }}>Suggestions only; nothing runs until you add it.</p>
          <ul className="suggest-list">
            {suggestions.map((s) => (
              <li key={`${s.kind}:${s.command}`}>
                <Chip tone="info">{s.kind.toLowerCase()}</Chip>
                <span className="mono grow truncate" title={s.command}>{s.command}</span>
                <Button size="sm" icon={Plus} onClick={() => add({ kind: s.kind, command: s.command, working_dir: s.working_dir ?? undefined })}>Add</Button>
              </li>
            ))}
          </ul>
        </Card>
      )}

      <Card
        title="Baseline"
        icon={Camera}
        actions={
          <Button icon={Camera} loading={capturing} disabled={!c.verification_commands.length} onClick={capture}>
            {capturing ? `Running checks… ${Math.round(elapsed)} s` : b ? "Capture again" : "Capture baseline"}
          </Button>
        }
      >
        {capturing && <Banner tone="info">The whole suite is running at the current commit. This can take minutes; you can keep using the app.</Banner>}
        {b ? (
          <KeyValues
            items={[
              ["Commit", <Code>{shortSha(b.commit_sha)}</Code>],
              ["Captured", <span title={absoluteTime(b.captured_at)}>{relativeTime(b.captured_at)}</span>],
              ["Took", duration(b.duration_seconds)],
              ["Already failing", b.failing.length ? <span className="danger-text">{pluralize(b.failing.length, "check")}</span> : <span className="success-text">None</span>],
            ]}
          />
        ) : (
          <p className="muted">No baseline yet. A task is blamed only for checks that pass here and fail after its change, so capture one before running agents.</p>
        )}
        {b && b.failing.length > 0 && (
          <ul className="check-failing" style={{ marginTop: 12 }}>
            {b.failing.map((f) => <li key={f} className="mono">{f}</li>)}
          </ul>
        )}
      </Card>

      <ConfirmDialog
        open={!!removing}
        onClose={() => setRemoving(null)}
        danger
        title="Remove this check?"
        confirmLabel="Remove"
        onConfirm={async () => {
          if (!removing) return;
          try {
            await api.deleteCommand(project, removing.id);
            invalidate(key);
          } catch (e) {
            toast.error("Couldn't remove", e);
          }
        }}
      >
        <Code>{removing?.command}</Code> will no longer decide whether tasks complete.
      </ConfirmDialog>
    </div>
  );
}

/* ---------------- Providers ---------------- */

function Providers({ project }: { project: string }) {
  const agents = useResource(`p:${project}:agents`, () => api.agents(project));
  const providers = useMemo(() => {
    const m = new Map<number, Provider>();
    for (const a of agents.data ?? []) m.set(a.provider.id, a.provider);
    return [...m.values()];
  }, [agents.data]);
  if (agents.error) return <div className="card"><ErrorState error={agents.error} onRetry={agents.reload} /></div>;
  if (!agents.data) return <div className="card"><SkeletonRows rows={3} cols={3} /></div>;
  if (!providers.length) {
    return (
      <div className="card">
        <EmptyState icon={Bot} title="No provider accounts yet" compact>Accounts are created when you register an agent.</EmptyState>
      </div>
    );
  }
  return (
    <div className="stack-lg">
      {providers.map((p) => <ProviderForm key={p.id} p={p} project={project} />)}
    </div>
  );
}

function ProviderForm({ p, project }: { p: Provider; project: string }) {
  const [conc, setConc] = useState(String(p.max_concurrent));
  const [tokens, setTokens] = useState(toInput(p.daily_token_budget));
  const [cost, setCost] = useState(toInput(p.daily_cost_budget));
  const [reports, setReports] = useState(p.reports_usage);
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const dirty = conc !== String(p.max_concurrent) || tokens !== toInput(p.daily_token_budget) || cost !== toInput(p.daily_cost_budget) || reports !== p.reports_usage;
  return (
    <Card title={<span className="mono">{p.name}/{p.account_label}</span>} icon={Bot}>
      <div className="form-grid">
        <Field label="Runs at a time" help="Parallel runs spend the same quota faster.">
          <Input inputMode="numeric" value={conc} onChange={(e) => setConc(e.target.value)} />
        </Field>
        <Field label="Daily token budget" optional help="Empty means unlimited.">
          <Input inputMode="numeric" value={tokens} onChange={(e) => setTokens(e.target.value)} placeholder="Unlimited" />
        </Field>
        <Field label="Daily cost budget (USD)" optional help="Empty means unlimited.">
          <Input inputMode="decimal" value={cost} onChange={(e) => setCost(e.target.value)} placeholder="Unlimited" />
        </Field>
        <div className="field">
          <div className="field-label-row"><span className="field-label">Usage reporting</span></div>
          <Toggle checked={reports} onChange={setReports} label="Provider reports usage" description="The runtime prices its own turns." />
        </div>
      </div>
      <div className="settings-save compact">
        <span className="spacer" />
        <Button
          variant="primary"
          icon={Save}
          disabled={!dirty}
          loading={busy}
          onClick={async () => {
            setBusy(true);
            try {
              await api.updateProvider({
                name: p.name,
                account: p.account_label,
                max_concurrent: Number(conc) || 1,
                daily_token_budget: tokens.trim() === "" ? null : Number(tokens),
                daily_cost_budget: cost.trim() === "" ? null : Number(cost),
                reports_usage: reports,
              });
              toast.success("Account updated");
              invalidate(`p:${project}:`);
            } catch (e) {
              toast.error("Couldn't update the account", e);
            } finally {
              setBusy(false);
            }
          }}
        >
          Save
        </Button>
      </div>
    </Card>
  );
}
