/**
 * Who is doing this work (Phase 2A).
 *
 * Agent / Provider / Account are three different things and the workspace has
 * to keep them apart: an agent is a registered worker, a provider account is the
 * quota it spends, and the Claude account is the identity it authenticates as.
 * Two agents can share a provider account, and two agents on the same provider
 * can be different Claude accounts — which is exactly the case this project has.
 *
 * Every value is read from the registered agent record. The run's own `agent`
 * field names who actually ran, which is not necessarily who is selected now.
 */

import { useState } from "react";
import type { AgentRow } from "../api";
import { Icon } from "./Icon";

export function TaskAgentCard({
  row,
  ranAs,
}: {
  /** The registered agent this task is pointed at, if it is still registered. */
  row: AgentRow | null;
  /** Who actually ran the most recent attempt, from the run record. */
  ranAs: string | null;
}) {
  const [advanced, setAdvanced] = useState(false);

  if (!row) {
    return (
      <section className="ws-aside-card">
        <h3 className="ws-aside-title">Agent</h3>
        <p className="small muted">
          {ranAs
            ? `Last run by ${ranAs}, which is no longer registered.`
            : "No agent has been assigned yet."}
        </p>
      </section>
    );
  }

  const caps = row.agent.capabilities ?? {};
  const email = caps.account_email ? String(caps.account_email) : null;
  const enforces = caps.permission_hook === true;
  const busy = row.busy || row.run?.state === "RUNNING";
  const status = !row.agent.enabled ? "Disabled" : busy ? "Working" : "Ready";

  return (
    <section className="ws-aside-card">
      <h3 className="ws-aside-title">Agent</h3>

      <dl className="agent-identity">
        <dt>Agent</dt>
        <dd className="agent-identity-strong">{row.agent.name}</dd>

        <dt>Provider</dt>
        <dd>{row.provider.name} · {row.provider.account_label}</dd>

        <dt>Account</dt>
        <dd className="agent-identity-account">
          {email ? (
            <>
              <Icon name="mail" />
              <span className="mono truncate" title={email}>{email}</span>
            </>
          ) : (
            <span className="warn">
              <Icon name="alert-triangle" /> Not signed in
            </span>
          )}
        </dd>

        <dt>Agent availability</dt>
        <dd>
          <span className={`agent-status ${status.toLowerCase()}`}>{status}</span>
        </dd>
      </dl>

      {/* Named separately from the selected agent: a finished run records who
          ran it, and re-pointing the task later must not rewrite that. */}
      {ranAs && ranAs !== row.agent.name && (
        <p className="small muted note-over">
          The last attempt was run by <strong>{ranAs}</strong>.
        </p>
      )}

      <button
        type="button"
        className="disclosure"
        aria-expanded={advanced}
        onClick={() => setAdvanced((v) => !v)}
      >
        {advanced ? "Hide" : "Show"} configuration
      </button>

      {advanced && (
        <dl className="detail-list">
          <dt>Adapter</dt>
          <dd className="mono">{row.agent.adapter}</dd>
          <dt>Version</dt>
          <dd className="mono">{row.agent.version ?? "unknown"}</dd>
          <dt>File scope</dt>
          <dd>{enforces ? "Enforced" : "Not enforced"}</dd>
          <dt>Config directory</dt>
          <dd className="mono wrap-anywhere">
            {caps.config_dir ? String(caps.config_dir) : "(default account)"}
          </dd>
          <dt>Tasks at once</dt>
          <dd>{row.provider.max_concurrent}</dd>
        </dl>
      )}
    </section>
  );
}
