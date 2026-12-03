import { forwardRef, useEffect, useId, useRef, useState, type InputHTMLAttributes, type ReactNode, type SelectHTMLAttributes, type TextareaHTMLAttributes } from "react";
import type { LucideIcon } from "lucide-react";
import { ChevronDown, Search, X } from "lucide-react";

/** A visible label, helper text and an error placed next to the field. */
export function Field({
  label,
  help,
  error,
  children,
  optional,
  htmlFor,
  aside,
}: {
  label: ReactNode;
  help?: ReactNode;
  error?: ReactNode;
  children: ReactNode;
  optional?: boolean;
  htmlFor?: string;
  aside?: ReactNode;
}) {
  return (
    <div className={`field${error ? " has-error" : ""}`}>
      <div className="field-label-row">
        <label className="field-label" htmlFor={htmlFor}>
          {label}
          {optional && <span className="field-optional">Optional</span>}
        </label>
        {aside}
      </div>
      {children}
      {error ? <div className="field-error">{error}</div> : help ? <div className="field-help">{help}</div> : null}
    </div>
  );
}

export const Input = forwardRef<HTMLInputElement, InputHTMLAttributes<HTMLInputElement> & { mono?: boolean; icon?: LucideIcon }>(
  function Input({ className, mono, icon: Icon, ...rest }, ref) {
    const input = <input ref={ref} className={`input${mono ? " mono" : ""}${Icon ? " has-icon" : ""}${className ? ` ${className}` : ""}`} {...rest} />;
    if (!Icon) return input;
    return (
      <span className="input-wrap">
        <Icon size={16} strokeWidth={1.6} className="input-icon" aria-hidden />
        {input}
      </span>
    );
  },
);

export const Textarea = forwardRef<HTMLTextAreaElement, TextareaHTMLAttributes<HTMLTextAreaElement> & { mono?: boolean }>(
  function Textarea({ className, mono, ...rest }, ref) {
    return <textarea ref={ref} className={`input textarea${mono ? " mono" : ""}${className ? ` ${className}` : ""}`} {...rest} />;
  },
);

export function Select({ className, children, ...rest }: SelectHTMLAttributes<HTMLSelectElement>) {
  return (
    <span className="select-wrap">
      <select className={`input select${className ? ` ${className}` : ""}`} {...rest}>
        {children}
      </select>
      <ChevronDown size={16} strokeWidth={1.6} className="select-chevron" aria-hidden />
    </span>
  );
}

export function Toggle({
  checked,
  onChange,
  label,
  disabled,
  description,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label: ReactNode;
  disabled?: boolean;
  description?: ReactNode;
}) {
  const id = useId();
  return (
    <label className={`toggle${disabled ? " is-disabled" : ""}`} htmlFor={id}>
      <span className="toggle-text">
        <span className="toggle-label">{label}</span>
        {description && <span className="toggle-desc">{description}</span>}
      </span>
      <input id={id} type="checkbox" role="switch" checked={checked} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
      <span className="toggle-track" aria-hidden>
        <span className="toggle-thumb" />
      </span>
    </label>
  );
}

export function Checkbox({
  checked,
  onChange,
  label,
  description,
  count,
  disabled,
  indeterminate,
  describedBy,
  ariaLabel,
  className,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label: ReactNode;
  description?: ReactNode;
  count?: number;
  /** Disabled rows still say why, in `description` - never by opacity alone. */
  disabled?: boolean;
  /** "Some of these": a group's select-all when only part of it is chosen. */
  indeterminate?: boolean;
  describedBy?: string;
  ariaLabel?: string;
  className?: string;
}) {
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = Boolean(indeterminate) && !checked;
  }, [indeterminate, checked]);
  return (
    <label className={`checkbox${disabled ? " is-disabled" : ""}${className ? ` ${className}` : ""}`}>
      <input
        ref={ref}
        type="checkbox"
        checked={checked}
        disabled={disabled}
        aria-describedby={describedBy}
        aria-label={ariaLabel}
        onChange={(e) => onChange(e.target.checked)}
      />
      <span className="checkbox-box" aria-hidden />
      <span className="checkbox-text">
        <span className="checkbox-label">{label}</span>
        {description && <span className="checkbox-desc">{description}</span>}
      </span>
      {count !== undefined && <span className="checkbox-count tabular">{count}</span>}
    </label>
  );
}

/** "All models / My models" style segmented control. */
export function SegmentedTabs<T extends string>({
  value,
  onChange,
  options,
  size = "md",
  ariaLabel,
}: {
  value: T;
  onChange: (v: T) => void;
  options: { value: T; label: ReactNode; count?: number; icon?: LucideIcon }[];
  size?: "sm" | "md";
  ariaLabel?: string;
}) {
  return (
    <div className={`segmented segmented-${size}`} role="tablist" aria-label={ariaLabel}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="tab"
          aria-selected={o.value === value}
          className={`segmented-item${o.value === value ? " is-active" : ""}`}
          onClick={() => onChange(o.value)}
        >
          {o.icon && <o.icon size={15} strokeWidth={1.7} aria-hidden />}
          {o.label}
          {o.count !== undefined && <span className="segmented-count tabular">{o.count}</span>}
        </button>
      ))}
    </div>
  );
}

/** Underlined tabs for switching sections of one object (e.g. task detail). */
export function Tabs<T extends string>({
  value,
  onChange,
  options,
  extra,
}: {
  value: T;
  onChange: (v: T) => void;
  options: { value: T; label: ReactNode; count?: number; icon?: LucideIcon; tone?: "danger" }[];
  extra?: ReactNode;
}) {
  return (
    <div className="tabs" role="tablist">
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="tab"
          aria-selected={o.value === value}
          className={`tab${o.value === value ? " is-active" : ""}`}
          onClick={() => onChange(o.value)}
        >
          {o.icon && <o.icon size={15} strokeWidth={1.7} aria-hidden />}
          {o.label}
          {o.count !== undefined && o.count > 0 && (
            <span className={`tab-count${o.tone === "danger" ? " is-danger" : ""}`}>{o.count}</span>
          )}
        </button>
      ))}
      {extra && <div className="tab-extra">{extra}</div>}
    </div>
  );
}

export function SearchInput({
  value,
  onChange,
  placeholder = "Search",
  autoFocus,
  className,
}: {
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
  autoFocus?: boolean;
  className?: string;
}) {
  return (
    <span className={`search${className ? ` ${className}` : ""}`}>
      <Search size={16} strokeWidth={1.6} className="search-icon" aria-hidden />
      <input
        className="input has-icon"
        type="search"
        value={value}
        autoFocus={autoFocus}
        placeholder={placeholder}
        aria-label={placeholder}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => e.key === "Escape" && value && (e.stopPropagation(), onChange(""))}
      />
      {value && (
        <button type="button" className="search-clear" aria-label="Clear search" onClick={() => onChange("")}>
          <X size={14} />
        </button>
      )}
    </span>
  );
}

/** A list of short strings (globs, paths), typed and committed with Enter or comma. */
export function TagInput({
  value,
  onChange,
  placeholder,
  mono = true,
  id,
}: {
  value: string[];
  onChange: (v: string[]) => void;
  placeholder?: string;
  mono?: boolean;
  id?: string;
}) {
  const [draft, setDraft] = useState("");
  const commit = () => {
    const parts = draft
      .split(/[,\n]/)
      .map((s) => s.trim())
      .filter(Boolean)
      .filter((s) => !value.includes(s));
    if (parts.length) onChange([...value, ...parts]);
    setDraft("");
  };
  return (
    <div className="tag-input" onClick={(e) => (e.currentTarget.querySelector("input") as HTMLInputElement)?.focus()}>
      {value.map((v) => (
        <span className={`tag${mono ? " mono" : ""}`} key={v}>
          {v}
          <button type="button" aria-label={`Remove ${v}`} onClick={() => onChange(value.filter((x) => x !== v))}>
            <X size={12} />
          </button>
        </span>
      ))}
      <input
        id={id}
        className={mono ? "mono" : undefined}
        value={draft}
        placeholder={value.length ? "" : placeholder}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === ",") {
            e.preventDefault();
            commit();
          } else if (e.key === "Backspace" && !draft && value.length) {
            onChange(value.slice(0, -1));
          }
        }}
        onBlur={commit}
      />
    </div>
  );
}
