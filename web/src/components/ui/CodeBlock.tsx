import { useState, type ReactNode } from "react";
import { Highlight, type PrismTheme } from "prism-react-renderer";
import { Check, Copy } from "lucide-react";

/*
 * Colours come from CSS variables so one theme object serves light and dark.
 * The palette follows the reference: teal keywords, magenta strings.
 */
const theme: PrismTheme = {
  plain: { color: "var(--code-text)", backgroundColor: "transparent" },
  styles: [
    { types: ["comment", "prolog", "doctype", "cdata"], style: { color: "var(--code-comment)", fontStyle: "italic" } },
    { types: ["keyword", "builtin", "important", "atrule", "selector", "tag"], style: { color: "var(--code-kw)" } },
    { types: ["string", "char", "attr-value", "regex", "inserted"], style: { color: "var(--code-str)" } },
    { types: ["number", "boolean", "constant", "symbol"], style: { color: "var(--code-num)" } },
    { types: ["function", "class-name"], style: { color: "var(--code-fn)" } },
    { types: ["punctuation", "operator"], style: { color: "var(--code-punct)" } },
    { types: ["deleted"], style: { color: "var(--danger-text)" } },
  ],
};

const ALIASES: Record<string, string> = {
  py: "python", sh: "bash", shell: "bash", zsh: "bash", console: "bash", ps: "bash", powershell: "bash",
  ts: "typescript", js: "javascript", yml: "yaml", md: "markdown", text: "plain", txt: "plain",
};

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      type="button"
      className="code-copy"
      data-tip={done ? "Copied" : label}
      aria-label={label}
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          setDone(true);
          window.setTimeout(() => setDone(false), 1400);
        } catch {
          /* clipboard blocked; nothing sensible to do */
        }
      }}
    >
      {done ? <Check size={15} strokeWidth={2} /> : <Copy size={15} strokeWidth={1.6} />}
    </button>
  );
}

export interface CodeTab {
  label: string;
  code: string;
  language?: string;
}

export function CodeBlock({
  code,
  language,
  tabs,
  title,
  lineNumbers,
  maxHeight,
  wrap,
  toolbar,
  compact,
}: {
  code?: string;
  language?: string;
  tabs?: CodeTab[];
  title?: ReactNode;
  lineNumbers?: boolean;
  maxHeight?: number;
  wrap?: boolean;
  toolbar?: ReactNode;
  compact?: boolean;
}) {
  const [active, setActive] = useState(0);
  const current = tabs ? tabs[Math.min(active, tabs.length - 1)] : { label: "", code: code ?? "", language };
  const lang = ALIASES[(current.language ?? "").toLowerCase()] ?? (current.language?.toLowerCase() || "plain");
  const text = current.code.replace(/\n$/, "");
  const showHead = !!(tabs || title || toolbar) && !compact;

  return (
    <div className={`code${compact ? " code-compact" : ""}`}>
      {showHead && (
        <div className="code-head">
          {title && <div className="code-title">{title}</div>}
          {toolbar}
          <div className="spacer" />
          <CopyButton text={text} />
          {tabs && (
            <div className="code-tabs" role="tablist">
              {tabs.map((t, i) => (
                <button
                  key={t.label}
                  type="button"
                  role="tab"
                  aria-selected={i === active}
                  className={`code-tab${i === active ? " is-active" : ""}`}
                  onClick={() => setActive(i)}
                >
                  {t.label}
                </button>
              ))}
            </div>
          )}
        </div>
      )}
      <div className="code-scroll" style={{ maxHeight }}>
        {!showHead && <CopyButton text={text} />}
        <Highlight code={text} language={lang === "plain" ? "markup" : lang} theme={theme}>
          {({ tokens, getLineProps, getTokenProps }) => (
            <pre className={`code-pre${wrap ? " is-wrapped" : ""}${lineNumbers ? " has-lines" : ""}`}>
              {tokens.map((line, i) => {
                const { key: _k, ...lineProps } = getLineProps({ line, key: i }) as Record<string, unknown> & { key?: unknown };
                void _k;
                return (
                  <div key={i} {...(lineProps as object)} className="code-line">
                    {lineNumbers && <span className="code-ln">{i + 1}</span>}
                    <span className="code-content">
                      {line.map((token, j) => {
                        const { key: _tk, ...tokenProps } = getTokenProps({ token, key: j }) as Record<string, unknown> & { key?: unknown };
                        void _tk;
                        return lang === "plain" ? <span key={j}>{token.content}</span> : <span key={j} {...(tokenProps as object)} />;
                      })}
                    </span>
                  </div>
                );
              })}
            </pre>
          )}
        </Highlight>
      </div>
    </div>
  );
}

/** Inline monospace for paths, globs, refs and commands in running text. */
export function Code({ children, title }: { children: ReactNode; title?: string }) {
  return (
    <code className="inline-code" title={title}>
      {children}
    </code>
  );
}
