/**
 * Agents — "Are the agents healthy and productive?"
 *
 * Artboard 1m. Shows all registered agents, their live heartbeat, adapter,
 * provider account concurrency, assigned task, token spend, scope enforcement,
 * plus registering and re-probing agent capabilities directly from the web UI.
 */

import { Fragment, useState, useEffect } from "react";
import { api, ApiError, type AgentRow, type AdapterItem,
  errorText,
} from "../api";
import { TaskRef } from "./TaskRef";
import { EmptyState } from "./EmptyState";
import { StatusBanner } from "./StatusBanner";
import { ScreenHeader } from "./ScreenHeader";
import { Icon } from "./Icon";
import { AgentEditModal } from "./AgentEditModal";
import { ConfirmDialog } from "./ConfirmDialog";
import { AgentRowMenu } from "./AgentRowMenu";
import { tokens, ago } from "../utils/format";
import { useCurrency } from "../context/CurrencyContext";

interface AgentsScreenProps {
  rows: AgentRow[];
  onRefresh?: () => void;
}

export function AgentsScreen({ rows, onRefresh }: AgentsScreenProps) {
  const { formatCost } = useCurrency();
  const [modalOpen, setModalOpen] = useState(false);
  const [name, setName] = useState("");
  const [adapter, setAdapter] = useState("");
  const [provider, setProvider] = useState("anthropic");
  const [account, setAccount] = useState("default");
  const [maxConcurrent, setMaxConcurrent] = useState<number>(1);
  const [dailyTokens, setDailyTokens] = useState<number | undefined>(undefined);
  const [configDir, setConfigDir] = useState("");

  const [adaptersList, setAdaptersList] = useState<AdapterItem[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [editing, setEditing] = useState<AgentRow | null>(null);
  // Disabling takes an agent out of rotation, so it confirms first. Enabling is
  // additive and does not.
  const [confirmDisable, setConfirmDisable] = useState<AgentRow | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<AgentRow | null>(null);
  const [showDisabled, setShowDisabled] = useState(false);

  const handleEnabled = async (agentName: string, enabled: boolean) => {
    setBusy(true);
    setError(null);
    try {
      await api.setAgentEnabled(agentName, enabled);
      setStatusMsg(
        enabled
          ? `${agentName} is back in rotation`
          : `${agentName} is disabled and will not be given new work`,
      );
      // Disabling moves the row into the retired section. Leaving that section
      // collapsed would make the agent somebody just acted on appear to vanish.
      if (!enabled) setShowDisabled(true);
      setConfirmDisable(null);
      onRefresh?.();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  };

  /**
   * Delete is offered only where `run_count` is 0, but the server decides
   * regardless: another process can start a run between this page loading and
   * this click. A 409 is that race, not a fault, so it is answered with the
   * action that does apply instead of a generic failure.
   */
  const handleDelete = async (agentName: string) => {
    setBusy(true);
    setError(null);
    try {
      await api.deleteAgent(agentName);
      setStatusMsg(`${agentName} deleted`);
      setConfirmDelete(null);
      onRefresh?.();
    } catch (exc) {
      setConfirmDelete(null);
      if (exc instanceof ApiError && exc.conflict) {
        setError(
          `${agentName} has run history and can't be deleted — its runs would be ` +
            `orphaned. Disable it instead to take it out of rotation.`,
        );
      } else {
        setError(errorText(exc));
      }
      onRefresh?.();
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    api.adapters()
      .then((items) => {
        setAdaptersList(items);
        if (items.length > 0 && !adapter) {
          setAdapter(items[0].key);
        }
      })
      .catch(() => {});
  }, []);

  const handleRegister = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !adapter) {
      setError("Name and adapter are required");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await api.registerAgent({
        name: name.trim(),
        adapter,
        provider: provider.trim(),
        account: account.trim(),
        max_concurrent: maxConcurrent,
        daily_tokens: dailyTokens,
        config_dir: configDir.trim() || undefined,
      });
      setStatusMsg(`Registered agent ${name}`);
      setModalOpen(false);
      setName("");
      setConfigDir("");
      onRefresh?.();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  };

  const handleDiscover = async (agentName: string) => {
    setBusy(true);
    setError(null);
    try {
      const res = await api.discoverAgent(agentName);
      setStatusMsg(`Probed ${agentName}: version ${res.capabilities.version || "unknown"}`);
      onRefresh?.();
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  };

  const workingCount = rows.filter((r) => r.busy || (r.run && r.run.state === "RUNNING")).length;

  // Provider slot breakdown
  const providerSlots: Record<string, { busy: number; max: number }> = {};
  for (const r of rows) {
    const key = `${r.provider.name}/${r.provider.account_label}`;
    if (!providerSlots[key]) {
      providerSlots[key] = { busy: 0, max: r.provider.max_concurrent };
    }
    if (r.busy || (r.run && r.run.state === "RUNNING")) {
      providerSlots[key].busy += 1;
    }
  }

  // Check for any lost heartbeats (> 60s ago for an active run)
  const staleRuns = rows.filter((r) => {
    if (!r.run || r.run.state !== "RUNNING" || !r.run.heartbeat_at) return false;
    const diffSec = (Date.now() - new Date(r.run.heartbeat_at).getTime()) / 1000;
    return diffSec > 60;
  });

  // Two agents that resolve to the same adapter + Claude account + config
  // directory are not different workers - they will always run as the same
  // signed-in identity, spending the same quota. Registration supports this
  // (a distinct CONFIG_DIR is how a second, genuinely separate account is
  // meant to be added), so this is not merged or blocked - it is flagged, so
  // "which agent/account actually ran" has an honest answer instead of two
  // rows that only differ by name.
  const identityKey = (r: AgentRow) =>
    [
      r.agent.adapter,
      r.agent.capabilities?.account_email ?? "",
      r.agent.capabilities?.config_dir ?? "",
    ].join("|");
  // Grouped by name rather than counted: "two agents below" makes the reader
  // find them, and with several registered that is a scan of every row. It is
  // also what decides which one to remove - the duplicate that never ran is
  // the one that can actually be deleted.
  const identityGroups = new Map<string, AgentRow[]>();
  for (const r of rows) {
    const k = identityKey(r);
    identityGroups.set(k, [...(identityGroups.get(k) ?? []), r]);
  }
  const duplicateGroups = [...identityGroups.values()].filter((group) => group.length > 1);

  // A disabled agent is not part of the working set - it is the one you
  // decided against. It stays listed, because a registration nobody can see is
  // a registration nobody can bring back, but it stops sitting between the
  // agents actually doing work. This is what retires a duplicate whose run
  // history makes it undeletable.
  const enabledRows = rows.filter((r) => r.agent.enabled);
  const disabledRows = rows.filter((r) => !r.agent.enabled);
  const orderedRows = [...enabledRows, ...disabledRows];

  return (
    <div className="agents-screen">
      {statusMsg && <StatusBanner>{statusMsg}</StatusBanner>}
      {error && <StatusBanner variant="error">{error}</StatusBanner>}
      {/* One sentence per group. Two separate collisions joined into a single
          sentence would read as though all four agents shared one identity,
          and the advice differs per group: only the members that never ran can
          be deleted. */}
      {duplicateGroups.length > 0 && (
        <StatusBanner variant="warn">
          {duplicateGroups.map((group) => {
            const names = group.map((r) => r.agent.name);
            const removable = group
              .filter((r) => runsOf(r) === 0)
              .map((r) => r.agent.name);
            return (
              <p className="para-stack" key={names.join("|")}>
                {joinNames(names)} share one adapter, Claude account and config
                directory, so they will always run as the same signed-in
                identity and spend the same quota. Give one a distinct config
                directory (Edit → Config directory) to make it a genuinely
                separate account
                {removable.length > 0
                  ? `, or delete ${joinNames(removable)} outright — ${removable.length === 1 ? "it has" : "they have"} never run anything.`
                  : ", or disable the one you don't use."}
              </p>
            );
          })}
        </StatusBanner>
      )}

      {/* The count used to *be* the heading - "3 registered agents · 1
          working" - so this screen answered "where am I?" with a statistic and
          was the only one whose title changed as data arrived. The name is the
          title now; the count is the subtitle, where a number belongs. */}
      <ScreenHeader
        title="Agents"
        subtitle={`${rows.length} registered · ${workingCount} working. An agent holds at most one task; a task outlives whichever agent is holding it.`}
        actions={
          <div className="agents-head-side">
            <div className="agents-slots">
              {Object.entries(providerSlots).map(([pName, slot]) => (
                <div
                  key={pName}
                  className={`agents-slot ${slot.busy >= slot.max ? "is-full" : ""}`}
                >
                  {pName} {slot.busy} of {slot.max} slots busy
                </div>
              ))}
            </div>
            <button
              type="button"
              className="act act-primary"
              onClick={() => setModalOpen(true)}
            >
              Register agent
            </button>
          </div>
        }
      />

      {/* ── Agents table ──────────────────────────────────────────────── */}
      {rows.length === 0 ? (
        <EmptyState
          title="No agents registered"
          description="Click '+ Register Agent' above to configure an agent instance (e.g. claude, antigravity)."
          linkText="view tasks →"
          linkTo="/tasks"
        />
      ) : (
        <div className="panel is-clipped">
          <table className="agents-table">
            <thead>
              <tr>
                <th className="col-agent">AGENT</th>
                <th className="col-adapter">ADAPTER</th>
                <th className="col-account">PROVIDER ACCOUNT</th>
                <th className="col-alive">ALIVE</th>
                <th className="col-holds">HOLDS</th>
                <th className="col-spend">SPEND (RUN)</th>
                <th>SCOPE ENFORCEMENT</th>
                <th className="col-actions">ACTIONS</th>
              </tr>
            </thead>
            <tbody>
              {orderedRows.map((row, index) => {
                const isWorking = Boolean(row.busy || (row.run && row.run.state === "RUNNING"));
                let isHeartbeatLost = false;
                let heartbeatSec = 0;
                if (row.run?.heartbeat_at) {
                  heartbeatSec = (Date.now() - new Date(row.run.heartbeat_at).getTime()) / 1000;
                  isHeartbeatLost = isWorking && heartbeatSec > 60;
                }

                // Read from the capability probe, never guessed from the
                // adapter's name. `permission_hook` is what `preflight` actually
                // consults before it will launch an agent, and the string
                // "claude" appearing in an adapter key says nothing about
                // whether this installed version delivers a hook.
                const enforcesScope = row.agent.capabilities?.permission_hook === true;
                const isDuplicate = (identityGroups.get(identityKey(row)) ?? []).length > 1;
                const startsDisabled = disabledRows.length > 0 && index === enabledRows.length;

                return (
                  <Fragment key={row.agent.id}>
                    {startsDisabled && (
                      <tr className="agents-section-row">
                        <td colSpan={8}>
                          <button
                            type="button"
                            className="agents-section-toggle"
                            onClick={() => setShowDisabled((v) => !v)}
                            aria-expanded={showDisabled}
                          >
                            <Icon
                              name={showDisabled ? "chevron-down" : "chevron-right"}
                              size="sm"
                            />
                            Disabled ({disabledRows.length})
                            <span className="agents-section-note">
                              out of rotation · history kept
                            </span>
                          </button>
                        </td>
                      </tr>
                    )}
                  <tr
                    className={`agents-row ${isHeartbeatLost ? "is-lost" : ""} ${
                      row.agent.enabled ? "" : "is-retired"
                    } ${row.agent.enabled || showDisabled ? "" : "is-hidden"}`}
                  >
                    <td>
                      <div className="agents-cell">
                        <span className="mono agents-cell-name">{row.agent.name}</span>
                        <div className="agents-badges">
                          <span className="faint small">
                            v{row.agent.version ?? "unknown"}
                          </span>
                          {/* Lifetime, not the live run. HOLDS and SPEND both
                              describe right now, so without this an agent that
                              has finished a hundred tasks reads exactly like one
                              that has never been used - and they are not equally
                              safe to remove. */}
                          {runsOf(row) !== null && (
                            <span className="faint small">
                              {runsOf(row) === 0
                                ? "never run"
                                : `${runsOf(row)} run${runsOf(row) === 1 ? "" : "s"}`}
                            </span>
                          )}
                          {Boolean(row.agent.capabilities?.account_email) && (
                            <span
                              className="account-badge mono"
                              title={
                                [
                                  String(row.agent.capabilities?.account_email),
                                  String(row.agent.capabilities?.organization || ""),
                                ]
                                  .filter(Boolean)
                                  .join(" — ") || undefined
                              }
                            >
                              <Icon name="mail" />
                              <span className="account-badge-text">
                                {String(row.agent.capabilities?.account_email)}
                              </span>
                            </span>
                          )}
                          {Boolean(row.agent.capabilities?.config_dir) && (
                            <span
                              className="config-badge mono"
                              title={String(row.agent.capabilities?.config_dir)}
                            >
                              <Icon name="folder" />
                              custom config
                            </span>
                          )}
                          {isDuplicate && (
                            <span
                              className="account-badge mono is-duplicate"
                              title="Same adapter, account and config directory as another registered agent — this is the same signed-in identity under a different name."
                            >
                              <Icon name="alert-triangle" />
                              <span className="account-badge-text">duplicate configuration</span>
                            </span>
                          )}
                        </div>
                      </div>
                    </td>
                    <td>
                      <span className="mono dim small">{row.agent.adapter}</span>
                    </td>
                    <td>
                      <div className="agents-cell">
                        <span className="mono small agents-cell-strong">
                          {row.provider.name}/{row.provider.account_label}
                        </span>
                        <span className="faint small">
                          max {row.provider.max_concurrent} concurrent
                        </span>
                      </div>
                    </td>
                    <td>
                      {/* One condition, named once. The dot's colour and the
                          word beneath it were two separate three-way ternaries
                          over the same state - two chances to disagree about
                          whether an agent is working. */}
                      <div
                        className={`agents-alive ${
                          isHeartbeatLost ? "is-lost" : isWorking ? "is-working" : "is-idle"
                        }`}
                      >
                        <span className="live-dot" aria-hidden="true" />
                        <span className="mono small agents-alive-text">
                          {isHeartbeatLost ? "lost" : isWorking ? "working" : "idle"}
                        </span>
                      </div>
                      {row.run?.heartbeat_at && (
                        <div className="faint small agents-alive-note">
                          hb {ago(row.run.heartbeat_at)}
                        </div>
                      )}
                    </td>
                    <td>
                      {row.task ? (
                        <div className="agents-cell">
                          <TaskRef taskRef={row.task.ref} />
                          <span
                            className="dim small truncate agents-holds-title"
                            title={row.task.title}
                          >
                            {row.task.title}
                          </span>
                        </div>
                      ) : (
                        <span className="faint small">—</span>
                      )}
                    </td>
                    <td>
                      {row.run ? (
                        <div className="agents-cell">
                          <span className="mono small agents-cell-strong">
                            {formatCost(row.run.cost)}
                          </span>
                          <span className="faint small">
                            {tokens(row.run.input_tokens + row.run.output_tokens)}
                          </span>
                        </div>
                      ) : (
                        <span className="faint small">—</span>
                      )}
                    </td>
                    <td>
                      {/* Primary: the answer. Secondary: the consequence.
                          The mechanism ("permission hook") is a detail for the
                          Edit panel, not the thing to read first. */}
                      <div className="scope-cell">
                        <span className={`scope-state ${enforcesScope ? "on" : "off"}`}>
                          <Icon name={enforcesScope ? "shield" : "shield-off"} />
                          {enforcesScope ? "Enforced" : "Not enforced"}
                        </span>
                        <span className="small dim">
                          {enforcesScope
                            ? "Writes outside the declared scope are blocked."
                            : "This agent cannot be launched until scope is waived."}
                        </span>
                      </div>
                    </td>
                    <td>
                      <div className="row-actions">
                        <button
                          type="button"
                          className="act act-neutral act-sm"
                          onClick={() => setEditing(row)}
                          disabled={busy}
                        >
                          <Icon name="pencil" /> Edit
                        </button>
                        <AgentRowMenu
                          label={row.agent.name}
                          disabled={busy}
                          items={[
                            {
                              // "Check account" rather than "Discover": what this
                              // actually does is re-probe the CLI and re-read which
                              // account the configured folder is signed in to.
                              label: "Check account",
                              icon: "refresh",
                              onSelect: () => void handleDiscover(row.agent.name),
                            },
                            {
                              label: row.agent.enabled ? "Disable" : "Enable",
                              icon: row.agent.enabled ? "shield-off" : "shield",
                              danger: row.agent.enabled,
                              onSelect: () =>
                                row.agent.enabled
                                  ? setConfirmDisable(row)
                                  : void handleEnabled(row.agent.name, true),
                            },
                            {
                              label: "Delete",
                              icon: "trash",
                              danger: true,
                              separated: true,
                              // Offered but refused, rather than hidden: somebody
                              // looking for delete should find it and learn why it
                              // does not apply, not conclude it does not exist.
                              // Unknown counts as "not known to be safe" - the
                              // dialog promises there is no history to lose, and
                              // it must not promise that without having counted.
                              disabled: runsOf(row) !== 0,
                              hint: deleteBlockedReason(row),
                              onSelect: () => setConfirmDelete(row),
                            },
                          ]}
                        />
                      </div>
                    </td>
                  </tr>
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* ── Auxiliary panels ─────────────────────────────────────────── */}
      <div className="agents-health">
        {/* Heartbeat: the policy normally, the breach when there is one. */}
        <div className={"agents-panel" + (staleRuns.length > 0 ? " is-bad" : "")}>
          <div className={"agents-panel-label" + (staleRuns.length > 0 ? " is-bad" : "")}>
            {staleRuns.length > 0 ? "HEARTBEAT LOST" : "HEARTBEAT & RECONCILIATION POLICY"}
          </div>
          {staleRuns.length > 0 ? (
            <div className="agents-stale">
              {staleRuns.map((sr) => (
                <div key={sr.agent.id}>
                  Agent {sr.agent.name} holding {sr.task?.ref} has had no heartbeat for over 60 seconds.
                </div>
              ))}
            </div>
          ) : null}
          <div className="agents-panel-note">
            Past ~60s without a heartbeat the agent is treated as gone. The task
            is not lost: reconciling marks the run INTERRUPTED and the latest
            checkpoint becomes the handoff point for whichever agent takes it next.
          </div>
        </div>

        <div className="agents-panel">
          <div className="agents-panel-label">CAPABILITIES OBSERVED</div>
          <div className="agents-facts">
            <span className="dim">non_interactive</span><span className="text-secondary">supported</span>
            <span className="dim">stream_json</span><span className="text-secondary">supported</span>
            <span className="dim">permission_hook</span><span className="warn">adapter-dependent</span>
            <span className="dim">reports_usage</span><span className="ok">active</span>
          </div>
          <div className="agents-facts-note">
            Spend is calculated from token metrics observed directly from agent
            runs, reflecting real pipeline usage.
          </div>
        </div>
      </div>

      {/* ── Register an agent ─────────────────────────────────────────
          Uses the shared modal and field classes rather than a second
          implementation. This block hand-rolled its own backdrop, panel,
          header, labels and inputs inline - about twenty-five style objects
          describing a dialog the stylesheet already knew how to draw, and
          drawing it slightly differently. `AgentEditModal` sits beside this
          file and had it right. */}
      {modalOpen && (
        <div
          className="modal-backdrop"
          role="presentation"
          onClick={() => setModalOpen(false)}
        >
          <div
            className="modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="register-agent-title"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-head">
              <h2 id="register-agent-title" className="modal-title">Register an agent</h2>
              <button
                type="button"
                className="icon-button"
                aria-label="Close"
                onClick={() => setModalOpen(false)}
              >
                <Icon name="close" size="sm" />
              </button>
            </div>

            <form onSubmit={handleRegister} className="modal-body">
              <div className="field">
                <label className="field-label" htmlFor="register-agent-name">Name</label>
                <input
                  id="register-agent-name"
                  className="field-control mono"
                  type="text"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="e.g. claude, antigravity"
                  required
                />
              </div>

              <div className="field">
                <label className="field-label" htmlFor="register-agent-adapter">Adapter</label>
                <select
                  id="register-agent-adapter"
                  className="field-control"
                  value={adapter}
                  onChange={(e) => setAdapter(e.target.value)}
                  required
                >
                  {adaptersList.map((a) => (
                    <option key={a.key} value={a.key}>
                      {a.display_name} ({a.key})
                    </option>
                  ))}
                </select>
              </div>

              <div className="field-row">
                <div className="field">
                  <label className="field-label" htmlFor="register-agent-provider">Provider</label>
                  <input
                    id="register-agent-provider"
                    className="field-control mono"
                    type="text"
                    value={provider}
                    onChange={(e) => setProvider(e.target.value)}
                    placeholder="anthropic"
                    required
                  />
                </div>
                <div className="field">
                  <label className="field-label" htmlFor="register-agent-account">Account label</label>
                  <input
                    id="register-agent-account"
                    className="field-control mono"
                    type="text"
                    value={account}
                    onChange={(e) => setAccount(e.target.value)}
                    placeholder="default"
                    required
                  />
                </div>
              </div>

              <div className="field-row">
                <div className="field">
                  <label className="field-label" htmlFor="register-agent-concurrent">Max concurrent</label>
                  <input
                    id="register-agent-concurrent"
                    className="field-control mono"
                    type="number"
                    min={1}
                    value={maxConcurrent}
                    onChange={(e) => setMaxConcurrent(Number(e.target.value))}
                    required
                  />
                </div>
                <div className="field">
                  <label className="field-label" htmlFor="register-agent-tokens">Daily tokens</label>
                  <input
                    id="register-agent-tokens"
                    className="field-control mono"
                    type="number"
                    value={dailyTokens || ""}
                    onChange={(e) => setDailyTokens(e.target.value ? Number(e.target.value) : undefined)}
                    placeholder="Unlimited"
                  />
                  <p className="field-help">Optional. Empty means no daily cap.</p>
                </div>
              </div>

              <div className="field">
                <label className="field-label" htmlFor="register-agent-config">Config directory</label>
                <input
                  id="register-agent-config"
                  className="field-control mono"
                  type="text"
                  value={configDir}
                  onChange={(e) => setConfigDir(e.target.value)}
                  placeholder="leaves the default ~/.claude if empty"
                />
                <p className="field-help">
                  Optional. Point a second agent at its own directory to run a
                  separate account, with its own spend, on this machine.
                </p>
              </div>

              <div className="modal-foot">
                <button type="button" className="act act-neutral" onClick={() => setModalOpen(false)}>
                  Cancel
                </button>
                <button type="submit" className="act act-primary" disabled={busy}>
                  {busy ? "Registering…" : "Register"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {editing && (
        <AgentEditModal
          row={editing}
          allRows={rows}
          adapters={adaptersList}
          onClose={() => setEditing(null)}
          onSaved={(message) => {
            setEditing(null);
            setStatusMsg(message);
            onRefresh?.();
          }}
        />
      )}

      {confirmDisable && (
        <ConfirmDialog
          title={`Disable ${confirmDisable.agent.name}?`}
          body="It stops being given new work. Any task it is holding right now is not interrupted, and its run history and capability probe are kept."
          confirmLabel="Disable agent"
          busyLabel="Disabling…"
          busy={busy}
          onCancel={() => setConfirmDisable(null)}
          onConfirm={() => void handleEnabled(confirmDisable.agent.name, false)}
        />
      )}

      {confirmDelete && (
        <ConfirmDialog
          title={`Delete ${confirmDelete.agent.name}?`}
          body={
            <>
              <p className="para-stack">
                This removes the registration. It has never run anything, so there
                is no history to lose.
              </p>
              <p className="para-stack muted">
                It can be registered again later, but its configuration — provider
                account, config directory, capability probe — would need to be
                entered again.
              </p>
            </>
          }
          confirmLabel="Delete agent"
          busyLabel="Deleting…"
          busy={busy}
          onCancel={() => setConfirmDelete(null)}
          onConfirm={() => void handleDelete(confirmDelete.agent.name)}
        />
      )}
    </div>
  );
}

/**
 * Lifetime runs, or null when the backend did not say.
 *
 * A dashboard left running across a backend upgrade serves rows without the
 * field, and `undefined` rendered straight into a template is where "undefined
 * runs" came from. Absent is *unknown*, never zero: zero is a claim that this
 * agent never ran, and that claim is what unlocks deletion.
 */
function runsOf(row: AgentRow): number | null {
  return typeof row.run_count === "number" ? row.run_count : null;
}

/** Why Delete is refused, or undefined when it is not. */
function deleteBlockedReason(row: AgentRow): string | undefined {
  const runs = runsOf(row);
  if (runs === null) {
    return "This dashboard's backend predates delete — restart it to enable this.";
  }
  if (runs === 0) return undefined;
  return `${runs} run${runs === 1 ? "" : "s"} recorded — deleting would orphan them. Disable instead.`;
}

/** "a and b", "a, b and c" - names read as a sentence, not as an array. */
function joinNames(names: string[]): string {
  if (names.length <= 1) return names[0] ?? "";
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}
