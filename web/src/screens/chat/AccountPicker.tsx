import { useState } from "react";
import { Check, ChevronDown, UserRound } from "lucide-react";
import type { AccountStatus } from "../../api/types";
import { Popover, MenuItem, MenuLabel } from "../../components/ui/Popover";
import { ConfirmDialog } from "../../components/ui/Dialog";

/**
 * Which of this tier's Claude accounts answers the chat (phase 3.5c). Shown only
 * when there is a choice - the tier holds more than one Claude account and the
 * chat is on a Claude model - so most chats never see it.
 *
 * Switching is always this deliberate act. Nothing switches on its own, and the
 * usage-limit card points here rather than offering a shortcut past the limit.
 */
export function AccountPicker({
  accounts,
  value,
  hasHistory,
  onChange,
}: {
  accounts: AccountStatus[];
  /** The chat's chosen account key; null means the tier's default. */
  value: string | null;
  /** A chat with messages re-sends them to an account that has not seen them. */
  hasHistory: boolean;
  onChange: (key: string) => Promise<void> | void;
}) {
  const [pending, setPending] = useState<AccountStatus | null>(null);
  const claude = accounts.filter((a) => a.provider === "claude_code");
  if (claude.length < 2) return null;
  const current = claude.find((a) => a.key === value) ?? claude.find((a) => a.is_default) ?? claude[0];

  const pick = (a: AccountStatus) => {
    if (a.key === current.key) return;
    if (hasHistory) setPending(a);
    else void onChange(a.key);
  };

  return (
    <>
      <Popover
        width={320}
        trigger={
          <button type="button" className="cchip cchip-account" aria-label={`Account: ${current.name}. Choose account`}>
            <UserRound size={15} strokeWidth={1.8} aria-hidden />
            <span className="cchip-text truncate">{current.name}</span>
            <ChevronDown size={13} strokeWidth={1.8} aria-hidden className="cchip-caret" />
          </button>
        }
      >
        <MenuLabel>Claude account for this chat</MenuLabel>
        {claude.map((a) => (
          <MenuItem
            key={a.key}
            bare
            className={`model-option${a.key === current.key ? " is-selected" : ""}`}
            onSelect={() => pick(a)}
          >
            <span className="model-option-row">
              <UserRound size={18} strokeWidth={1.6} aria-hidden />
              <span className="model-option-text">
                <span className="model-option-name">
                  {a.name}
                  {a.is_default && <span className="faint"> · default</span>}
                </span>
                <span className="model-option-sub">
                  {a.signed_in === true ? (a.account ?? "Signed in") : a.signed_in === false ? "Not signed in" : a.detail}
                </span>
              </span>
              {a.key === current.key && <Check size={15} strokeWidth={2} className="model-option-check" aria-hidden />}
            </span>
          </MenuItem>
        ))}
      </Popover>
      <ConfirmDialog
        open={pending !== null}
        onClose={() => setPending(null)}
        onConfirm={async () => {
          if (pending) await onChange(pending.key);
          setPending(null);
        }}
        title={`Continue on ${pending?.name ?? "another account"}?`}
        confirmLabel="Switch account"
      >
        From your next message, {pending?.name} answers this chat. If it hasn't answered here before, that message
        re-sends the conversation so far to start its own session, which uses more of its allowance than a normal
        message. Switching back later picks up where the other account left off.
      </ConfirmDialog>
    </>
  );
}
