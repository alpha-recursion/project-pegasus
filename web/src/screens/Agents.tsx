import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Bot, Plus, MoreHorizontal, Pencil, RefreshCw, Trash2, CircleCheck, CircleSlash, Power } from "lucide-react";
import { Page } from "../components/ui/Page";
import { PageHeader } from "../components/ui/Layout";
import { Button, IconButton } from "../components/ui/Button";
import { Chip } from "../components/ui/Badge";
import { Banner, EmptyState, ErrorState, SkeletonRows, errorText } from "../components/ui/Feedback";
import { DataTable } from "../components/ui/DataTable";
import { Drawer, ConfirmDialog } from "../components/ui/Dialog";
import { Field, Input, Select, Toggle } from "../components/ui/Form";
import { Popover, MenuItem, MenuDivider } from "../components/ui/Popover";
import { taskHref } from "../components/domain/TaskBits";
import { useToast } from "../components/ui/Toast";
import { useProject } from "../shell/ProjectContext";
import { api, ApiError } from "../api/client";
import { invalidate, useResource } from "../api/resource";
import { compact, num } from "../lib/format";
import type { AgentRow } from "../api/types";

export default function Agents() {
  const { project } = useProject();
  const agents = useResource(`p:${project}:agents`, () => api.agents(project));
  const [params, setParams] = useSearchParams();
  const [editing, setEditing] = useState<AgentRow | null>(null);
  const [deleting, setDeleting] = useState<AgentRow | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const toast = useToast();
  const registering = params.get("register") === "1";
  const setRegistering = (v: boolean) => {
    const n = new URLSearchParams(params);
    if (v) n.set("register", "1");
    else n.delete("register");
    setParams(n, { replace: true });
  };

  const refresh = () => {
    invalidate(`p:${project}:agents`);
    invalidate("models");
  };

  const toggle = async (row: AgentRow, enabled: boolean) => {
    setBusy(row.agent.name);
    try {
      await api.setAgentEnabled(row.agent.name, enabled);
      toast.success(enabled ? `${row.agent.name} enabled` : `${row.agent.name} disabled`, enabled ? undefined : "It keeps its history and capability probe.");
      refresh();
    } catch (e) {
      toast.error("Couldn't change the agent", e);
    } finally {
      setBusy(null);
    }
  };

  const discover = async (row: AgentRow) => {
    setBusy(row.agent.name);
    try {
      await api.discoverAgent(row.agent.name);
      toast.success("Capabilities re-probed", `${row.agent.name}'s CLI flags were read again from --help.`);
      refresh();
    } catch (e) {
      toast.error("Couldn't re-probe", e);
    } finally {
      setBusy(null);
    }
  };

  return (
    <Page>
      <PageHeader
        icon={Bot}
        title="Agents"
        description="The coding CLIs tasks run on, each tied to a provider account. Capacity and budgets are per account."
        actions={<Button variant="primary" icon={Plus} onClick={() => setRegistering(true)}>Register agent</Button>}
      />
      {agents.error ? (
        <div className="card"><ErrorState error={agents.error} onRetry={agents.reload} /></div>
      ) : !agents.data ? (
        <div className="table-wrap"><SkeletonRows rows={3} cols={5} /></div>
      ) : agents.data.length === 0 ? (
        <div className="card">
          <EmptyState icon={Bot} title="No agents yet" action={<Button variant="primary" icon={Plus} onClick={() => setRegistering(true)}>Register an agent</Button>}>
            Register the CLI that should run tasks, such as Claude Code. Pegasus probes its flags and refuses to launch one that can't enforce file scope.
          </EmptyState>
        </div>
      ) : (
        <DataTable<AgentRow>
          rows={agents.data}
          rowKey={(r) => r.agent.id}
          onRowClick={(r) => setEditing(r)}
          columns={[
            {
              key: "agent",
              header: "Agent",
              primary: true,
              render: (r) => (
                <div className="row">
                  <span className={`agent-avatar${r.agent.enabled ? "" : " is-off"}`}><Bot size={17} strokeWidth={1.6} /></span>
                  <div>
                    <div className="cell-title">{r.agent.name}</div>
                    <div className="cell-sub">{r.agent.adapter}{r.agent.version ? ` · v${r.agent.version}` : ""}</div>
                  </div>
                </div>
              ),
            },
            { key: "acct", header: "Account", hideBelow: "md", render: (r) => <span className="mono">{r.provider.name}/{r.provider.account_label}</span> },
            {
              key: "status",
              header: "Status",
              render: (r) =>
                !r.agent.enabled ? (
                  <Chip icon={CircleSlash}>Disabled</Chip>
                ) : r.busy && r.task ? (
                  <Link to={taskHref(project, r.task.ref)} onClick={(e) => e.stopPropagation()}>
                    <Chip tone="accent">Running {r.task.ref}</Chip>
                  </Link>
                ) : (
                  <Chip tone="success" icon={CircleCheck}>Idle</Chip>
                ),
            },
            { key: "runs", header: "Runs", width: 90, align: "right", hideBelow: "lg", render: (r) => <span className="tabular">{num(r.run_count)}</span> },
            {
              key: "cap",
              header: "Capacity",
              hideBelow: "lg",
              render: (r) => (
                <span className="muted">
                  {r.provider.max_concurrent} at a time
                  {r.provider.daily_token_budget ? ` · ${compact(r.provider.daily_token_budget)} tokens/day` : ""}
                </span>
              ),
            },
            {
              key: "menu",
              header: "",
              width: 56,
              render: (r) => (
                <span onClick={(e) => e.stopPropagation()}>
                  <Popover align="end" width={230} trigger={<IconButton icon={MoreHorizontal} label={`Actions for ${r.agent.name}`} size="sm" disabled={busy === r.agent.name} />}>
                    <MenuItem icon={Pencil} onSelect={() => setEditing(r)}>Edit</MenuItem>
                    <MenuItem icon={RefreshCw} onSelect={() => discover(r)}>Re-probe capabilities</MenuItem>
                    <MenuItem icon={Power} onSelect={() => toggle(r, !r.agent.enabled)}>{r.agent.enabled ? "Disable" : "Enable"}</MenuItem>
                    <MenuDivider />
                    <MenuItem icon={Trash2} danger onSelect={() => setDeleting(r)}>Delete</MenuItem>
                  </Popover>
                </span>
              ),
            },
          ]}
        />
      )}

      <AgentDrawer open={registering} onClose={() => setRegistering(false)} onSaved={refresh} />
      <AgentDrawer open={!!editing} row={editing} onClose={() => setEditing(null)} onSaved={refresh} onToggle={toggle} />
      <ConfirmDialog
        open={!!deleting}
        onClose={() => setDeleting(null)}
        danger
        title={`Delete ${deleting?.agent.name}?`}
        confirmLabel="Delete agent"
        onConfirm={async () => {
          if (!deleting) return;
          try {
            await api.deleteAgent(deleting.agent.name);
            toast.success("Agent deleted");
            refresh();
          } catch (e) {
            if (e instanceof ApiError && e.status === 409) {
              toast.error("It has run history, so it can't be deleted", "Disable it instead: it stops receiving work and its runs stay attributable.");
            } else toast.error("Couldn't delete", e);
          }
        }}
      >
        {deleting && deleting.run_count > 0
          ? `${deleting.agent.name} has ${deleting.run_count} runs on record. Agents with history can only be disabled, so their runs stay attributable.`
          : "The registration is removed. Its provider account and budgets stay."}
      </ConfirmDialog>
    </Page>
  );
}

function AgentDrawer({
  open,
  row,
  onClose,
  onSaved,
  onToggle,
}: {
  open: boolean;
  row?: AgentRow | null;
  onClose: () => void;
  onSaved: () => void;
  onToggle?: (r: AgentRow, enabled: boolean) => void;
}) {
  const adapters = useResource(open ? "adapters" : null, api.adapters, { staleMs: 60000 });
  const editing = !!row;
  const [name, setName] = useState("");
  const [adapter, setAdapter] = useState("");
  const [provider, setProvider] = useState("anthropic");
  const [account, setAccount] = useState("default");
  const [maxConcurrent, setMaxConcurrent] = useState("1");
  const [dailyTokens, setDailyTokens] = useState("");
  const [configDir, setConfigDir] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();

  useEffect(() => {
    if (!open) return;
    setError(null);
    if (row) {
      setName(row.agent.name);
      setAdapter(row.agent.adapter);
      setProvider(row.provider.name);
      setAccount(row.provider.account_label);
      setMaxConcurrent(String(row.provider.max_concurrent));
      setDailyTokens(row.provider.daily_token_budget ? String(row.provider.daily_token_budget) : "");
      setConfigDir(typeof row.agent.capabilities.config_dir === "string" ? row.agent.capabilities.config_dir : "");
    } else {
      setName("");
      setAdapter("");
      setProvider("anthropic");
      setAccount("default");
      setMaxConcurrent("1");
      setDailyTokens("");
      setConfigDir("");
    }
  }, [open, row]);

  useEffect(() => {
    if (!editing && !adapter && adapters.data?.length) setAdapter(adapters.data[0].key);
  }, [adapters.data, adapter, editing]);

  const save = async () => {
    if (!editing && !name.trim()) return setError("Give the agent a name, for example claude.");
    if (!adapter) return setError("Choose which CLI this agent drives.");
    setBusy(true);
    setError(null);
    try {
      if (editing && row) {
        await api.updateAgent(row.agent.name, {
          adapter,
          provider: provider.trim(),
          account: account.trim(),
          max_concurrent: Number(maxConcurrent) || 1,
          daily_token_budget: dailyTokens.trim() === "" ? null : Number(dailyTokens),
          config_dir: configDir.trim(),
        });
        toast.success("Agent updated", "Its capabilities were probed again.");
      } else {
        await api.registerAgent({
          name: name.trim(),
          adapter,
          provider: provider.trim() || undefined,
          account: account.trim() || undefined,
          max_concurrent: Number(maxConcurrent) || 1,
          daily_tokens: dailyTokens.trim() ? Number(dailyTokens) : undefined,
          config_dir: configDir.trim() || undefined,
        });
        toast.success(`${name.trim()} registered`);
      }
      onSaved();
      onClose();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const caps = row?.agent.capabilities ?? {};
  const capEntries = Object.entries(caps).filter(([k]) => k !== "config_dir");

  return (
    <Drawer
      open={open}
      onClose={() => !busy && onClose()}
      title={editing ? row!.agent.name : "Register agent"}
      description={editing ? "Saving re-probes the CLI, so capabilities always reflect the installed version." : "Pegasus reads the CLI's --help to learn which flags it really supports."}
      width={560}
      footer={
        <>
          {editing && row && onToggle && (
            <Button variant="ghost" icon={Power} onClick={() => { onToggle(row, !row.agent.enabled); onClose(); }}>
              {row.agent.enabled ? "Disable" : "Enable"}
            </Button>
          )}
          <span className="spacer" />
          <Button variant="ghost" onClick={onClose} disabled={busy}>Cancel</Button>
          <Button variant="primary" loading={busy} onClick={save}>{editing ? "Save and re-probe" : "Register"}</Button>
        </>
      }
    >
      <form className="stack-lg" onSubmit={(e) => { e.preventDefault(); void save(); }}>
        {error && <Banner tone="danger">{error}</Banner>}
        {!editing && (
          <Field label="Name" htmlFor="agent-name" help="How tasks refer to it: pegasus run T-001 --agent <name>.">
            <Input id="agent-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="claude" autoFocus />
          </Field>
        )}
        <Field label="CLI adapter" htmlFor="agent-adapter">
          <Select id="agent-adapter" value={adapter} onChange={(e) => setAdapter(e.target.value)}>
            {!adapters.data && <option value="">Loading…</option>}
            {(adapters.data ?? []).map((a) => <option key={a.key} value={a.key}>{a.display_name}</option>)}
          </Select>
        </Field>
        <div className="form-grid">
          <Field label="Provider" htmlFor="agent-provider">
            <Input id="agent-provider" value={provider} onChange={(e) => setProvider(e.target.value)} />
          </Field>
          <Field label="Account" htmlFor="agent-account" help="Separate accounts get separate quotas.">
            <Input id="agent-account" value={account} onChange={(e) => setAccount(e.target.value)} />
          </Field>
          <Field label="Runs at a time" htmlFor="agent-conc">
            <Input id="agent-conc" inputMode="numeric" value={maxConcurrent} onChange={(e) => setMaxConcurrent(e.target.value)} />
          </Field>
          <Field label="Daily token budget" optional htmlFor="agent-daily" help="Empty means unlimited.">
            <Input id="agent-daily" inputMode="numeric" value={dailyTokens} onChange={(e) => setDailyTokens(e.target.value)} placeholder="Unlimited" />
          </Field>
        </div>
        <Field label="Config directory" optional htmlFor="agent-config" help="Point at another CLI profile to use a different login. Empty uses the default account.">
          <Input id="agent-config" mono value={configDir} onChange={(e) => setConfigDir(e.target.value)} placeholder="~/.claude-work" />
        </Field>

        {editing && (
          <div>
            <div className="mini-title">Probed capabilities</div>
            {capEntries.length === 0 ? (
              <p className="muted">Nothing recorded yet.</p>
            ) : (
              <div className="cap-grid">
                {capEntries.map(([k, v]) => (
                  <div className="cap-item" key={k}>
                    <span className="cap-key mono">{k}</span>
                    <CapValue v={v} />
                  </div>
                ))}
              </div>
            )}
            {caps.permission_hook === false && (
              <Banner tone="warn">This CLI can't enforce file scope, so Pegasus refuses to launch it unless scope enforcement is switched off in Settings.</Banner>
            )}
          </div>
        )}
        {editing && row && !row.agent.enabled && <Toggle checked={false} disabled onChange={() => {}} label="Disabled" description="It receives no new work." />}
        <button type="submit" hidden />
      </form>
    </Drawer>
  );
}

function CapValue({ v }: { v: unknown }) {
  if (v === null || v === undefined) return <Chip tone="neutral">not found</Chip>;
  if (v === true) return <Chip tone="success">yes</Chip>;
  if (v === false) return <Chip tone="danger">no</Chip>;
  if (typeof v === "string" || typeof v === "number") return <span className="mono cap-val truncate" title={String(v)}>{String(v)}</span>;
  return <span className="mono cap-val truncate" title={JSON.stringify(v)}>{JSON.stringify(v)}</span>;
}
