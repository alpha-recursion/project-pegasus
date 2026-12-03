/**
 * The model selector.
 *
 * Two rules, both from the product direction and both easy to get wrong:
 *
 * **The list comes from the backend.** No model names, prices or capabilities
 * are written here - they arrive from `/api/models`, so adding a model is a row
 * in the registry and never a frontend release.
 *
 * **An unavailable model is shown, not hidden.** It is rendered disabled with
 * the reason the server gave ("set ANTHROPIC_API_KEY"). Filtering it out would
 * leave somebody scanning for a provider that silently isn't there, which is
 * the one failure worse than an explicit instruction.
 *
 * Selecting applies to the *next* turn and never starts a new conversation -
 * the caller posts the intent and re-reads, like every other mutation here.
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from "react";
import type { ModelOption } from "../api";
import { Icon, type IconName } from "./Icon";
import { BrandIcon, type BrandName } from "./BrandIcon";

const MENU_WIDTH = 320;
const GAP = 6;
/** Breathing room between the menu and the edge of the window. */
const MARGIN = 12;
/** The menu scrolls past this rather than growing. Without a cap it measured
 *  the whole distance to the top of the window and became a full-height column
 *  for a list of fifteen. */
const MENU_MAX_HEIGHT = 420;
/** Below this many models a filter box is clutter; above it, scanning is. */
const SEARCH_THRESHOLD = 8;

/**
 * What to call each provider in the list.
 *
 * The heading was the raw `provider.name` - "CLAUDE_CODE", "GEMINI_CLI" - which
 * is a database key rendered at a person. The keys cannot change: they are what
 * `message.provider` recorded on every stored turn, so renaming one would make
 * old transcripts describe a provider that no longer exists.
 *
 * So the key stays and the label is chosen here. `gemini_cli` reads
 * "Antigravity CLI" because that is the binary, and it now serves Claude and
 * GPT models too - a heading saying Gemini above a Claude model would be
 * describing the wrong thing. An unmapped provider falls back to its key, which
 * is ugly but never wrong.
 */
const PROVIDER_LABEL: Record<string, string> = {
  claude_code: "Claude Code",
  gemini_cli: "Antigravity CLI",
  anthropic: "Anthropic API",
  google: "Google API",
  openai: "OpenAI API",
};

/** The vendor a provider serves when the model's own name does not say. */
const PROVIDER_BRAND: Record<string, BrandName> = {
  claude_code: "claude",
  gemini_cli: "gemini",
  anthropic: "claude",
  google: "gemini",
  openai: "openai",
};

/**
 * Whose model this row actually selects.
 *
 * Read from the *model*, not the provider, because one provider serves
 * several vendors: the Antigravity CLI fronts Gemini, Claude and GPT-OSS
 * alike, so keying the mark off `gemini_cli` would put a Gemini logo on a row
 * that runs Claude. The provider is only the fallback, for a model whose name
 * does not say.
 */
function brandFor(model: ModelOption): BrandName {
  // The display name only, never the key. A key carries its provider as a
  // prefix - `gemini-cli/gpt-oss-120b-medium` - so matching on it put a Gemini
  // mark on GPT-OSS, which is the vendor of the *route* rather than of the
  // model. The display name is what the CLI itself calls the thing.
  const name = model.display_name.toLowerCase();
  if (name.includes("claude")) return "claude";
  if (name.includes("gemini")) return "gemini";
  if (name.includes("gpt") || name.includes("openai")) return "openai";
  return PROVIDER_BRAND[model.provider] ?? "openai";
}

/** How the provider is reached - a CLI on this machine, or an API over the
 *  network. Shown on the group heading, where it describes all its rows. */
const PROVIDER_ICON: Record<string, IconName> = {
  claude_code: "terminal",
  gemini_cli: "terminal",
  anthropic: "globe",
  google: "globe",
  openai: "globe",
};

export function ModelPicker({
  models,
  selected,
  onSelect,
  disabled = false,
}: {
  models: ModelOption[];
  selected: string | null;
  onSelect: (key: string) => void;
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [box, setBox] = useState<CSSProperties | null>(null);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);

  /**
   * Where the menu goes, measured against the viewport.
   *
   * It is `position: fixed` and placed from here rather than pinned to the
   * trigger with `right: 0`, because `main` carries `overflow-y: auto` - and
   * CSS computes the *other* axis to `auto` along with it, so `main` clips
   * horizontally too. A 320px menu hung leftward from a trigger near the left
   * of the composer ran under that edge and had its first thirty pixels cut
   * off, which is how "CLAUDE_CODE" came to read "UDE_CODE".
   *
   * Fixed positioning leaves every clipping ancestor behind. The trade is that
   * it does not follow the page, so a scroll or resize closes it rather than
   * leaving it stranded next to nothing.
   */
  const place = useCallback(() => {
    const node = trigger.current;
    if (!node) return;
    const rect = node.getBoundingClientRect();
    const width = Math.min(MENU_WIDTH, window.innerWidth - MARGIN * 2);
    // Left-aligned to the trigger, then pulled back inside the window. Aligning
    // left rather than right is what keeps it clear of the side panel, which is
    // the direction a right-aligned menu grows into.
    const left = Math.max(
      MARGIN,
      Math.min(rect.left, window.innerWidth - width - MARGIN),
    );

    const above = rect.top;
    const below = window.innerHeight - rect.bottom;
    // Opening upward is the norm - the composer sits at the bottom of the page -
    // but a short window can leave more room the other way. The height is the
    // room on the chosen side, capped: measuring to the top of the window and
    // stopping there turned a list of fifteen into a full-height column.
    const room = Math.max(above, below) - GAP - MARGIN;
    const maxHeight = Math.min(MENU_MAX_HEIGHT, Math.max(room, 160));
    const vertical: CSSProperties =
      above >= below
        ? { bottom: window.innerHeight - rect.top + GAP }
        : { top: rect.bottom + GAP };

    setBox({ position: "fixed", left, width, maxHeight, ...vertical });
  }, []);

  useLayoutEffect(() => {
    if (open) place();
  }, [open, place]);

  useEffect(() => {
    if (!open) return;
    const away = (event: MouseEvent) => {
      if (root.current && !root.current.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        trigger.current?.focus();
      }
    };
    // Capture, because a scroll inside `main` never reaches the document by
    // bubbling. The menu's *own* scroll is excluded: it is a fixed element, so
    // the page moving underneath would strand it - but scrolling the list is
    // how somebody reaches the models below the fold, and closing on that made
    // everything past the first screenful unreachable.
    const dismiss = (event: Event) => {
      if (root.current?.contains(event.target as Node)) return;
      setOpen(false);
    };
    const close = () => setOpen(false);
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", escape);
    window.addEventListener("scroll", dismiss, true);
    window.addEventListener("resize", close);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", escape);
      window.removeEventListener("scroll", dismiss, true);
      window.removeEventListener("resize", close);
    };
  }, [open]);

  const current = models.find((m) => m.key === selected) ?? models[0];

  /**
   * Grouped by provider, because that is how a person thinks about the choice
   * ("use Gemini for this") and it is where the availability reason applies.
   *
   * The filter matches the model's name and its provider's *label*, so typing
   * "antigravity" or "api" finds a whole group - the heading is on screen, so
   * it is a reasonable thing to type.
   */
  const groups = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const byProvider = new Map<string, ModelOption[]>();
    for (const model of models) {
      const label = PROVIDER_LABEL[model.provider] ?? model.provider;
      if (
        needle &&
        !model.display_name.toLowerCase().includes(needle) &&
        !label.toLowerCase().includes(needle)
      ) {
        continue;
      }
      const list = byProvider.get(model.provider) ?? [];
      list.push(model);
      byProvider.set(model.provider, list);
    }
    return [...byProvider.entries()];
  }, [models, query]);

  return (
    <div className="model-picker" ref={root}>
      <button
        type="button"
        ref={trigger}
        className="model-trigger"
        // Opening always starts from the whole list: a filter left over from
        // last time hides models somebody never typed anything to exclude.
        onClick={() => {
          setQuery("");
          setOpen((v) => !v);
        }}
        disabled={disabled || models.length === 0}
        aria-haspopup="listbox"
        aria-expanded={open}
      >
        {current && (
          <span className={`model-mark is-${brandFor(current)}`}>
            <BrandIcon name={brandFor(current)} size={14} />
          </span>
        )}
        <span className="model-trigger-name">
          {current?.display_name ?? (models.length ? "Select a model" : "No models")}
        </span>
        {current && !current.available && <span className="model-dot-warn" title={current.reason ?? ""} />}
        <span className="model-caret" aria-hidden="true">▾</span>
      </button>

      {open && box && (
        <div className="model-menu" style={box}>
          {models.length > SEARCH_THRESHOLD && (
            <div className="model-search">
              <Icon name="search" size="sm" />
              <input
                type="text"
                value={query}
                autoFocus
                placeholder="Search models"
                aria-label="Search models"
                onChange={(event) => setQuery(event.target.value)}
                // The list is below; Escape belongs to the menu, not the field.
                onKeyDown={(event) => {
                  if (event.key === "Escape") {
                    event.preventDefault();
                    setOpen(false);
                    trigger.current?.focus();
                  }
                }}
              />
            </div>
          )}

          <div className="model-list" role="listbox">
            {groups.map(([provider, options]) => (
              <div className="model-group" key={provider}>
                <div className="model-group-label">
                  <Icon name={PROVIDER_ICON[provider] ?? "sparkle"} size="xs" />
                  {PROVIDER_LABEL[provider] ?? provider}
                </div>
                {options.map((model) => (
                  <button
                    type="button"
                    key={model.key}
                    role="option"
                    aria-selected={model.key === selected}
                    title={model.available ? model.display_name : model.reason ?? ""}
                    className={`model-option ${model.key === selected ? "is-selected" : ""} ${
                      model.available ? "" : "is-unavailable"
                    }`}
                    disabled={!model.available}
                    onClick={() => {
                      onSelect(model.key);
                      setOpen(false);
                    }}
                  >
                    <span className={`model-mark is-${brandFor(model)}`}>
                      <BrandIcon name={brandFor(model)} />
                    </span>
                    <span className="model-body">
                      <span className="model-name">{model.display_name}</span>
                      <span className="model-meta">
                        {model.available
                          ? describe(model)
                          : model.reason ?? "unavailable"}
                      </span>
                    </span>
                    <span className="model-check" aria-hidden="true">
                      {model.key === selected && <Icon name="check" size="sm" />}
                    </span>
                  </button>
                ))}
              </div>
            ))}

            {groups.length === 0 && (
              <p className="model-empty">No model matches “{query.trim()}”.</p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

/** Context window and price, the two things that actually differ between
 *  models at the moment of choosing one. */
function describe(model: ModelOption): string {
  const parts: string[] = [];
  if (model.context_window) parts.push(`${Math.round(model.context_window / 1000)}K context`);
  if (model.input_price != null && model.output_price != null) {
    parts.push(`$${model.input_price}/$${model.output_price} per M`);
  }
  return parts.join(" · ");
}
