import { useState, type ReactNode } from "react";
import { ChevronDown, ChevronRight, Check } from "lucide-react";
import type { ModelInfo } from "../../api/types";
import { Popover, MenuItem, MenuLabel } from "../../components/ui/Popover";
import { ProviderMark, providerName } from "../../components/domain/ProviderMark";

/**
 * "Claude Code · Sonnet" is "Sonnet 5" once the CLI has said which model the
 * alias resolves to, and "Sonnet" until then. The provider is already named by
 * the group heading.
 */
export function shortModelName(m: ModelInfo | undefined): string | null {
  if (!m) return null;
  const alias = typeof m.capabilities.alias === "string" ? m.capabilities.alias : "";
  if (m.provider === "claude_code" && alias) {
    const name = alias[0].toUpperCase() + alias.slice(1);
    return m.version ? `${name} ${m.version}` : name;
  }
  const parts = m.display_name.split(" · ");
  return parts.length > 1 ? parts.slice(1).join(" · ") : m.display_name;
}

/** One line on what a model is for, instead of its internal key. */
function blurb(m: ModelInfo): string {
  const alias = String(m.capabilities.alias ?? "").toLowerCase();
  if (alias === "opus") return "Most capable, for complex work";
  if (alias === "sonnet") return "Balanced for everyday tasks";
  if (alias === "haiku") return "Fastest, for quick answers";
  if (/flash/i.test(m.display_name)) return "Fast and light";
  if (/thinking/i.test(m.display_name)) return "Reasons before answering";
  if (/gpt|oss/i.test(m.display_name)) return "Open-weight model";
  return `Through ${providerName(m.provider)}`;
}

/**
 * The model choice, as plain text in the composer bar like Claude Code's. Usable
 * models are listed by provider; the ones that need setup collapse into one row
 * that says why, so they stay findable without crowding the list. The model's
 * key is a tooltip, not a subtitle.
 */
export function ModelPicker({
  models,
  value,
  onChange,
  footer,
  extra,
}: {
  models: ModelInfo[];
  value: string | null;
  onChange: (key: string) => void;
  footer?: ReactNode;
  /** Rendered under the list, above the footer: the effort control lives here. */
  extra?: ReactNode;
}) {
  const [showSetup, setShowSetup] = useState(false);
  const current = models.find((m) => m.key === value);
  const usable = models.filter((m) => m.available);
  const setup = models.filter((m) => !m.available);
  const groups = new Map<string, ModelInfo[]>();
  for (const m of usable) groups.set(m.provider, [...(groups.get(m.provider) ?? []), m]);

  return (
    <Popover
      width={320}
      trigger={
        <button
          type="button"
          className="cchip cchip-model"
          aria-label={`Model: ${current?.display_name ?? "none"}. Choose model`}
          title={current?.key}
        >
          <span className="cchip-text truncate">{shortModelName(current) ?? value ?? "Choose a model"}</span>
          <ChevronDown size={13} strokeWidth={1.8} aria-hidden className="cchip-caret" />
        </button>
      }
    >
      {[...groups.entries()].map(([provider, list]) => (
        <div key={provider}>
          <MenuLabel>{providerName(provider)}</MenuLabel>
          {list.map((m) => (
            <MenuItem
              key={m.key}
              bare
              className={`model-option${m.key === value ? " is-selected" : ""}`}
              onSelect={() => m.key !== value && onChange(m.key)}
            >
              <span className="model-option-row" title={m.key}>
                <ProviderMark provider={m.provider} size={20} />
                <span className="model-option-text">
                  <span className="model-option-name">{shortModelName(m)}</span>
                  <span className="model-option-sub">{m.signed_in === false ? "Sign in needed" : blurb(m)}</span>
                </span>
                {m.key === value && <Check size={15} strokeWidth={2} className="model-option-check" aria-hidden />}
              </span>
            </MenuItem>
          ))}
        </div>
      ))}

      {setup.length > 0 && (
        <div>
          <MenuItem bare keepOpen className="model-setup-toggle" onSelect={() => setShowSetup((v) => !v)}>
            <span className="model-setup-row">
              <ChevronRight size={13} aria-hidden className={`model-setup-caret${showSetup ? " is-open" : ""}`} />
              Needs setup ({setup.length})
            </span>
          </MenuItem>
          {showSetup &&
            setup.map((m) => (
              <MenuItem key={m.key} bare disabled className="model-option" onSelect={() => {}}>
                <span className="model-option-row" title={m.key}>
                  <ProviderMark provider={m.provider} size={20} />
                  <span className="model-option-text">
                    <span className="model-option-name">{m.display_name}</span>
                    <span className="model-option-sub">{m.reason ?? "Unavailable"}</span>
                  </span>
                </span>
              </MenuItem>
            ))}
        </div>
      )}

      {extra}
      {footer && <div className="pop-foot">{footer}</div>}
    </Popover>
  );
}
