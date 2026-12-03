import { useState } from "react";
import { CheckCircle2, CircleHelp, ExternalLink, LogOut, Pencil, Plus, RefreshCw, Trash2, XCircle } from "lucide-react";
import { Card } from "../../components/ui/Layout";
import { Button } from "../../components/ui/Button";
import { ConfirmDialog } from "../../components/ui/Dialog";
import { Input } from "../../components/ui/Form";
import { ErrorState, Spinner } from "../../components/ui/Feedback";
import { useToast } from "../../components/ui/Toast";
import { api } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import type { AccountStatus } from "../../api/types";
import { SignInButton } from "../../shell/Fixes";
import { useActiveTier } from "../../lib/tier";

const INSTALL_URL: Record<string, string> = {
  claude_code: "https://docs.anthropic.com/en/docs/claude-code/setup",
};

const WHAT_IT_DOES: Record<string, string> = {
  claude_code: "Answers chats with Claude models, and runs tasks as a coding agent.",
  gemini_cli: "Answers chats with Gemini models (and others the Antigravity CLI offers).",
};

/**
 * The AI accounts Pegasus drives, and signing in to them without a terminal
 * (pegasus/accounts.py). Each card answers one question - can this be used
 * right now? - and offers the one thing that changes the answer.
 *
 * Every Claude account has a login folder of its own, so signing in here is
 * separate from the Claude desktop app and terminals (phase 3.5a). Chats use
 * the default account until a chat can choose one (phase 3.5c).
 */
export function AccountsSettings() {
  const accounts = useResource("accounts", () => api.accounts(), { staleMs: 0 });
  const [checking, setChecking] = useState(false);
  const tier = useActiveTier();

  const refresh = async () => {
    setChecking(true);
    try {
      await api.accounts(true);
      invalidate("accounts");
      invalidate("models");
    } finally {
      setChecking(false);
    }
  };

  if (accounts.error) return <div className="card"><ErrorState error={accounts.error} onRetry={accounts.reload} /></div>;
  if (!accounts.data) {
    return (
      <div className="row muted">
        <Spinner /> Checking your accounts…
      </div>
    );
  }
  const claudeCount = accounts.data.filter((a) => a.provider === "claude_code").length;
  return (
    <div className="stack">
      {tier === "work" && (
        <p className="muted">
          Work projects are answered only by Work accounts, kept apart from your personal ones. Gemini isn't
          available in Work.
        </p>
      )}
      {accounts.data.map((a) => (
        <AccountCard key={a.key || a.provider} account={a} showName={a.provider === "claude_code" && claudeCount > 1} />
      ))}
      <AddAccount first={tier === "work" && claudeCount === 0} />
      <div>
        <Button variant="ghost" size="sm" icon={RefreshCw} loading={checking} onClick={() => void refresh()}>
          Check again
        </Button>
      </div>
    </div>
  );
}

function AccountCard({ account: a, showName }: { account: AccountStatus; showName: boolean }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [renaming, setRenaming] = useState<string | null>(null);
  const [removing, setRemoving] = useState(false);
  const ref = a.key || a.provider;
  const state = !a.installed ? "missing" : a.signed_in === true ? "in" : a.signed_in === false ? "out" : "unknown";
  const Icon = state === "in" ? CheckCircle2 : state === "unknown" ? CircleHelp : XCircle;
  const title = showName ? `${a.label} – ${a.name}` : a.label;

  const signOut = async () => {
    setBusy(true);
    try {
      await api.signOut(ref);
      invalidate("accounts");
      invalidate("models");
      toast.success(`Signed out of ${title}`);
    } catch (e) {
      toast.error("Couldn't sign out", e);
    } finally {
      setBusy(false);
    }
  };

  const rename = async () => {
    if (renaming === null || !renaming.trim()) return;
    setBusy(true);
    try {
      await api.renameAccount(ref, renaming);
      setRenaming(null);
      invalidate("accounts");
    } catch (e) {
      toast.error("Couldn't rename the account", e);
    } finally {
      setBusy(false);
    }
  };

  const remove = async () => {
    try {
      await api.removeAccount(ref);
      invalidate("accounts");
      invalidate("models");
      toast.success(`Removed ${a.name}`);
      setRemoving(false);
    } catch (e) {
      toast.error("Couldn't remove the account", e);
    }
  };

  return (
    <Card>
      <div className={`account-card is-${state}`}>
        <Icon size={20} aria-hidden className="account-icon" />
        <div className="grow">
          {renaming !== null ? (
            <form
              className="row"
              onSubmit={(e) => {
                e.preventDefault();
                void rename();
              }}
            >
              <Input
                value={renaming}
                onChange={(e) => setRenaming(e.target.value)}
                aria-label="Account name"
                maxLength={60}
                autoFocus
              />
              <Button type="submit" size="sm" loading={busy} disabled={!renaming.trim()}>
                Save
              </Button>
              <Button type="button" size="sm" variant="ghost" onClick={() => setRenaming(null)}>
                Cancel
              </Button>
            </form>
          ) : (
            <div className="account-name">
              {title}
              {a.is_default && showName && <span className="muted"> · default</span>}
            </div>
          )}
          <div className="muted account-what">{WHAT_IT_DOES[a.provider]}</div>
          <div className="account-status">
            {state === "missing" ? "Not installed on this computer." : a.detail}
            {a.account && <span className="mono"> · {a.account}</span>}
          </div>
          {a.own_folder && state === "out" && (
            <div className="muted account-note">
              Pegasus keeps its own sign-in for this account, separate from the Claude app and your terminals.
            </div>
          )}
          {a.overrides_ignored.length > 0 && (
            <div className="muted account-note">
              Ignored for this account: <span className="mono">{a.overrides_ignored.join(", ")}</span> is set in
              Pegasus's environment, and every Claude account uses only its own sign-in.
            </div>
          )}
          {state === "in" && a.sign_in === "window" && (
            <div className="muted account-note">To switch Google accounts, sign out inside the Antigravity CLI.</div>
          )}
        </div>
        <div className="account-actions">
          {state === "missing" ? (
            INSTALL_URL[a.provider] ? (
              <a className="btn btn-secondary btn-sm" href={INSTALL_URL[a.provider]} target="_blank" rel="noreferrer">
                <span className="btn-label">How to install</span>
                <ExternalLink size={14} aria-hidden />
              </a>
            ) : null
          ) : state === "in" ? (
            a.can_sign_out && (
              <Button size="sm" variant="ghost" icon={LogOut} loading={busy} onClick={() => void signOut()}>
                Sign out
              </Button>
            )
          ) : (
            <SignInButton provider={a.provider} account={ref} name={showName ? a.name : undefined} label="Sign in" />
          )}
          {a.provider === "claude_code" && renaming === null && (
            <Button size="sm" variant="ghost" icon={Pencil} aria-label={`Rename ${a.name}`} onClick={() => setRenaming(a.name)} />
          )}
          {a.provider === "claude_code" && !a.is_default && (
            <Button size="sm" variant="ghost" icon={Trash2} aria-label={`Remove ${a.name}`} onClick={() => setRemoving(true)} />
          )}
        </div>
      </div>
      <ConfirmDialog
        open={removing}
        onClose={() => setRemoving(false)}
        onConfirm={remove}
        title={`Remove ${a.name}?`}
        confirmLabel="Remove account"
        danger
      >
        Pegasus signs this account out and deletes its sign-in folder. Chats it answered keep their history.
        Your Claude account itself is not affected.
      </ConfirmDialog>
    </Card>
  );
}

/** Adds another Claude account, signed out until the person signs in to it. */
function AddAccount({ first }: { first: boolean }) {
  const toast = useToast();
  const [name, setName] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const add = async () => {
    if (!name?.trim()) return;
    setBusy(true);
    try {
      await api.addAccount(name);
      setName(null);
      invalidate("accounts");
    } catch (e) {
      toast.error("Couldn't add the account", e);
    } finally {
      setBusy(false);
    }
  };

  if (name === null) {
    return (
      <div>
        <Button variant="secondary" size="sm" icon={Plus} onClick={() => setName("")}>
          {first ? "Add a Work Claude account" : "Add another Claude account"}
        </Button>
      </div>
    );
  }
  return (
    <Card>
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault();
          void add();
        }}
      >
        <div className="account-name">Add a Claude account</div>
        <div className="muted account-what">
          Give it a name you'll recognise, then sign in to it. Each account must be a different Claude login.
        </div>
        <div className="row">
          <Input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="e.g. Side projects"
            aria-label="Account name"
            maxLength={60}
            autoFocus
          />
          <Button type="submit" size="sm" variant="primary" loading={busy} disabled={!name.trim()}>
            Add
          </Button>
          <Button type="button" size="sm" variant="ghost" onClick={() => setName(null)}>
            Cancel
          </Button>
        </div>
      </form>
    </Card>
  );
}
