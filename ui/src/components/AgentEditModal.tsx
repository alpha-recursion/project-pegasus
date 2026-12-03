/**
 * Edit agent — the manage flow the Agents screen was missing.
 *
 * The screen could list agents and re-probe them, and that was all: an agent's
 * account, adapter and provider could only be changed by re-running a CLI
 * command. This is the form for that.
 *
 * Two rules shape it, and both come from what the backend can actually do:
 *
 *   * **Nothing here is a control the server would refuse.** `name` is not
 *     editable because `run.agent_id` was written against it and `register_agent`
 *     upserts on it, so a rename would create a second agent and strand the
 *     history. It is shown, read-only, saying that — not greyed out with no
 *     explanation, and not omitted as though an agent had no name.
 *   * **Shared fields are labelled shared.** Concurrency and the daily token
 *     budget live on the *provider account*, not the agent, so changing them
 *     here changes them for every agent on that account. The form says which
 *     ones, because a limit that silently moves for three other agents is the
 *     kind of surprise that makes people distrust a settings screen.
 *
 * The account is expressed as "which Claude account is this?", not as
 * CLAUDE_CONFIG_DIR. The variable is real and is shown under Advanced, but a
 * person managing two accounts should not have to learn an environment variable
 * to do it.
 */

import { useEffect, useMemo, useState } from "react";
import { api, type AdapterItem, type AgentRow,
  errorText,
} from "../api";
import { Icon } from "./Icon";
import { StatusBanner } from "./StatusBanner";

interface AgentEditModalProps {
  row: AgentRow;
  /** Every agent, so the form can name who else a shared limit affects. */
  allRows: AgentRow[];
  adapters: AdapterItem[];
  onClose: () => void;
  onSaved: (message: string) => void;
}

export function AgentEditModal({
  row,
  allRows,
  adapters,
  onClose,
  onSaved,
}: AgentEditModalProps) {
  const caps = row.agent.capabilities ?? {};
  const initialConfigDir = String(caps.config_dir ?? "");

  const [adapter, setAdapter] = useState(row.agent.adapter);
  const [providerName, setProviderName] = useState(row.provider.name);
  const [account, setAccount] = useState(row.provider.account_label);
  const [maxConcurrent, setMaxConcurrent] = useState(row.provider.max_concurrent);
  const [configDir, setConfigDir] = useState(initialConfigDir);
  const [advanced, setAdvanced] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const accountKey = `${row.provider.name}/${row.provider.account_label}`;
  const sharedWith = useMemo(
    () =>
      allRows
        .filter(
          (r) =>
            r.agent.id !== row.agent.id &&
            `${r.provider.name}/${r.provider.account_label}` === accountKey,
        )
        .map((r) => r.agent.name),
    [allRows, row.agent.id, accountKey],
  );

  const dirty =
    adapter !== row.agent.adapter ||
    providerName !== row.provider.name ||
    account !== row.provider.account_label ||
    maxConcurrent !== row.provider.max_concurrent ||
    configDir !== initialConfigDir;

  const signedIn = Boolean(caps.account_email);
  const enforcesScope = caps.permission_hook === true;

  async function save() {
    setBusy(true);
    setError(null);
    try {
      // config_dir is only sent when it changed, so an edit to concurrency
      // cannot silently re-point the agent at a different account.
      const result = await api.updateAgent(row.agent.name, {
        adapter,
        provider: providerName.trim(),
        account: account.trim(),
        max_concurrent: maxConcurrent,
        ...(configDir !== initialConfigDir ? { config_dir: configDir.trim() } : {}),
      });
      const email = result.capabilities?.account_email;
      onSaved(
        email
          ? `Saved ${row.agent.name} — signed in as ${email}`
          : `Saved ${row.agent.name}`,
      );
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setBusy(false);
    }
  }

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, busy]);

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="edit-agent-title"
      onClick={() => !busy && onClose()}
    >
      <div className="modal edit-modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <h2 id="edit-agent-title" className="modal-title">Edit agent</h2>
          <button type="button" className="icon-button" onClick={onClose} aria-label="Close">
            <Icon name="close" />
          </button>
        </div>

        <div className="modal-body">
          {error && <StatusBanner variant="error">{error}</StatusBanner>}

          {/* ── Identity ────────────────────────────────────────────────── */}
          <section className="field-group">
            <h3 className="field-group-title">Identity</h3>

            <div className="field">
              <span className="field-label">Name</span>
              <output className="field-static mono">{row.agent.name}</output>
              <p className="field-help">
                Fixed after registration — every run is recorded against this name.
                To use a different one, register a new agent and disable this one.
              </p>
            </div>

            <div className="field">
              <label className="field-label" htmlFor="agent-adapter">Adapter</label>
              <select
                id="agent-adapter"
                className="field-control"
                value={adapter}
                onChange={(e) => setAdapter(e.target.value)}
              >
                {adapters.map((a) => (
                  <option key={a.key} value={a.key}>{a.display_name}</option>
                ))}
                {!adapters.some((a) => a.key === adapter) && (
                  <option value={adapter}>{adapter}</option>
                )}
              </select>
              <p className="field-help">Which CLI drives this agent.</p>
            </div>
          </section>

          {/* ── Account ─────────────────────────────────────────────────── */}
          <section className="field-group">
            <h3 className="field-group-title">Claude account</h3>

            <div className="field">
              <span className="field-label">Signed in as</span>
              <output className={`field-static ${signedIn ? "" : "is-warn"}`}>
                {signedIn ? (
                  <span className="account-line">
                    <Icon name="mail" />
                    <span className="mono">{String(caps.account_email)}</span>
                  </span>
                ) : (
                  <span className="account-line">
                    <Icon name="alert-triangle" />
                    No signed-in account found
                  </span>
                )}
              </output>
              {caps.organization ? (
                <p className="field-help">{String(caps.organization)}</p>
              ) : (
                <p className="field-help">
                  Sign in for this account with the Claude CLI, then use Check
                  account below to pick it up.
                </p>
              )}
            </div>

            <div className="field">
              <label className="field-label" htmlFor="agent-config-dir">
                Account configuration folder
              </label>
              <input
                id="agent-config-dir"
                className="field-control mono"
                value={configDir}
                placeholder="Leave empty to use the default account"
                onChange={(e) => setConfigDir(e.target.value)}
              />
              <p className="field-help">
                Give each account its own folder to run two Claude accounts side
                by side. Empty means this agent uses whichever account the
                machine is signed in to.
              </p>
            </div>
          </section>

          {/* ── Provider account (shared) ───────────────────────────────── */}
          <section className="field-group">
            <h3 className="field-group-title">
              Provider account
              <span className="field-group-note">shared</span>
            </h3>

            <div className="field-row">
              <div className="field">
                <label className="field-label" htmlFor="agent-provider">Provider</label>
                <input
                  id="agent-provider"
                  className="field-control"
                  value={providerName}
                  onChange={(e) => setProviderName(e.target.value)}
                />
              </div>
              <div className="field">
                <label className="field-label" htmlFor="agent-account">Account label</label>
                <input
                  id="agent-account"
                  className="field-control"
                  value={account}
                  onChange={(e) => setAccount(e.target.value)}
                />
              </div>
            </div>

            <div className="field">
              <label className="field-label" htmlFor="agent-concurrency">
                Tasks at once
              </label>
              <input
                id="agent-concurrency"
                type="number"
                min={1}
                className="field-control field-control-narrow"
                value={maxConcurrent}
                onChange={(e) => setMaxConcurrent(Math.max(1, Number(e.target.value) || 1))}
              />
              <p className="field-help">
                How many tasks this provider account runs at the same time.
                {sharedWith.length > 0 ? (
                  <>
                    {" "}This limit is shared with{" "}
                    <strong>{sharedWith.join(", ")}</strong>, so changing it
                    changes it for them too.
                  </>
                ) : (
                  " Only this agent uses the account right now."
                )}
              </p>
            </div>
          </section>

          {/* ── Advanced ────────────────────────────────────────────────── */}
          <section className="field-group">
            <button
              type="button"
              className="disclosure"
              aria-expanded={advanced}
              onClick={() => setAdvanced((v) => !v)}
            >
              {advanced ? "Hide" : "Show"} advanced details
            </button>

            {advanced && (
              <dl className="detail-list">
                <dt>File scope</dt>
                <dd>
                  {enforcesScope ? "Enforced" : "Not enforced"} — probed from this
                  CLI, not configurable. An agent that cannot enforce scope is
                  refused at launch unless scope is explicitly waived.
                </dd>
                <dt>Permission hook</dt>
                <dd className="mono">{String(caps.permission_hook ?? "unknown")}</dd>
                <dt>CLAUDE_CONFIG_DIR</dt>
                <dd className="mono wrap-anywhere">{configDir || "(unset — ambient account)"}</dd>
                <dt>Executable</dt>
                <dd className="mono wrap-anywhere">{String(caps.executable ?? "unknown")}</dd>
                <dt>Version</dt>
                <dd className="mono">{row.agent.version ?? "unknown"} — set by discovery</dd>
                {Array.isArray(caps.notes) && caps.notes.length > 0 && (
                  <>
                    <dt>Probe notes</dt>
                    <dd>{(caps.notes as string[]).join("; ")}</dd>
                  </>
                )}
              </dl>
            )}
          </section>
        </div>

        <div className="modal-foot">
          <span className="small muted">
            {dirty ? "Unsaved changes" : "No changes"}
          </span>
          <span className="spacer" />
          <button type="button" className="act act-neutral" onClick={onClose} disabled={busy}>
            Cancel
          </button>
          <button
            type="button"
            className="act act-primary"
            onClick={save}
            disabled={busy || !dirty}
            aria-busy={busy}
          >
            {busy ? "Saving…" : "Save changes"}
          </button>
        </div>
      </div>
    </div>
  );
}
