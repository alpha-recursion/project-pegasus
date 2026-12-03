/**
 * The Markdown models actually write, rendered as React elements.
 *
 * Models answer in Markdown whether or not anybody asked, so showing it raw
 * put `**5**` and `### Heading` in front of a person as literal punctuation.
 * This covers what shows up in practice - headings, emphasis, inline code,
 * fenced code, lists (including task lists), quotes, tables, rules and links -
 * and nothing more.
 *
 * It never produces HTML from a string. Every node is a React element built
 * from parsed text, so no model output can become markup or script, and a
 * construct this does not recognise stays literal text rather than being
 * guessed at.
 */

import { useState, type ReactNode } from "react";
import { Icon } from "./Icon";

type Block =
  | { kind: "code"; lang: string; text: string }
  | { kind: "heading"; level: number; text: string }
  | { kind: "list"; ordered: boolean; start: number; items: string[] }
  | { kind: "quote"; text: string }
  | { kind: "table"; head: string[]; rows: string[][] }
  | { kind: "rule" }
  | { kind: "para"; text: string };

const FENCE = /^\s*(```|~~~)\s*([\w+#.-]*)\s*$/;
const HEADING = /^(#{1,6})\s+(.*?)\s*#*\s*$/;
const BULLET = /^\s*[-*+]\s+(.*)$/;
const ORDERED = /^\s*(\d+)[.)]\s+(.*)$/;
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/;
const TABLE_SEP = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

function cells(line: string): string[] {
  return line
    .trim()
    .replace(/^\|/, "")
    .replace(/\|$/, "")
    .split("|")
    .map((cell) => cell.trim());
}

export function parseBlocks(source: string): Block[] {
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  const blocks: Block[] = [];
  let i = 0;

  const startsBlock = (line: string, next?: string) =>
    FENCE.test(line) ||
    HEADING.test(line) ||
    BULLET.test(line) ||
    ORDERED.test(line) ||
    line.trimStart().startsWith(">") ||
    RULE.test(line) ||
    (line.includes("|") && next !== undefined && TABLE_SEP.test(next));

  while (i < lines.length) {
    const line = lines[i];

    if (!line.trim()) {
      i++;
      continue;
    }

    const fence = line.match(FENCE);
    if (fence) {
      const marker = fence[1];
      const body: string[] = [];
      i++;
      // An unclosed fence runs to the end, which is also what a stream cut off
      // mid-block looks like - the code shows as code while it arrives.
      while (i < lines.length && !lines[i].trim().startsWith(marker)) {
        body.push(lines[i]);
        i++;
      }
      i++;
      blocks.push({ kind: "code", lang: fence[2], text: body.join("\n") });
      continue;
    }

    const heading = line.match(HEADING);
    if (heading) {
      blocks.push({ kind: "heading", level: heading[1].length, text: heading[2] });
      i++;
      continue;
    }

    if (RULE.test(line)) {
      blocks.push({ kind: "rule" });
      i++;
      continue;
    }

    if (line.includes("|") && i + 1 < lines.length && TABLE_SEP.test(lines[i + 1])) {
      const head = cells(line);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].includes("|") && lines[i].trim()) {
        rows.push(cells(lines[i]));
        i++;
      }
      blocks.push({ kind: "table", head, rows });
      continue;
    }

    if (line.trimStart().startsWith(">")) {
      const body: string[] = [];
      while (i < lines.length && lines[i].trimStart().startsWith(">")) {
        body.push(lines[i].trimStart().replace(/^>\s?/, ""));
        i++;
      }
      blocks.push({ kind: "quote", text: body.join("\n") });
      continue;
    }

    const bullet = BULLET.test(line);
    const ordered = line.match(ORDERED);
    if (bullet || ordered) {
      const pattern = bullet ? BULLET : ORDERED;
      const items: string[] = [];
      while (i < lines.length) {
        const current = lines[i];
        const match = current.match(pattern);
        if (match) {
          items.push(bullet ? match[1] : match[2]);
        } else if (current.trim() && /^\s{2,}/.test(current) && items.length) {
          // An indented continuation line belongs to the item above it.
          items[items.length - 1] += `\n${current.trim()}`;
        } else {
          break;
        }
        i++;
      }
      blocks.push({
        kind: "list",
        ordered: !bullet,
        start: ordered ? Number(ordered[1]) : 1,
        items,
      });
      continue;
    }

    const para: string[] = [];
    while (i < lines.length && lines[i].trim() && !startsBlock(lines[i], lines[i + 1])) {
      para.push(lines[i]);
      i++;
    }
    if (para.length === 0) {
      // A line that looked like a block opener but matched nothing above.
      para.push(line);
      i++;
    }
    blocks.push({ kind: "para", text: para.join("\n") });
  }
  return blocks;
}

// ---- inline -----------------------------------------------------------------

const INLINE =
  /(`+)([^`]|[^`][\s\S]*?[^`])\1|\*\*([^*\n]+?)\*\*|__([^_\n]+?)__|\*([^*\n]+?)\*|(?<![\w])_([^_\n]+?)_(?![\w])|~~([^~\n]+?)~~|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g;

export function inline(text: string, key = "i"): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let n = 0;
  for (const match of text.matchAll(INLINE)) {
    const at = match.index ?? 0;
    if (at > last) out.push(text.slice(last, at));
    const k = `${key}-${n++}`;
    if (match[2] !== undefined) {
      out.push(<code key={k} className="md-code">{match[2]}</code>);
    } else if (match[3] !== undefined || match[4] !== undefined) {
      out.push(<strong key={k}>{inline(match[3] ?? match[4], k)}</strong>);
    } else if (match[5] !== undefined || match[6] !== undefined) {
      out.push(<em key={k}>{inline(match[5] ?? match[6], k)}</em>);
    } else if (match[7] !== undefined) {
      out.push(<del key={k}>{inline(match[7], k)}</del>);
    } else if (match[8] !== undefined) {
      // Only http(s) links reach here - the pattern refuses anything else, so a
      // `javascript:` URL stays as the literal text it was.
      out.push(
        <a key={k} href={match[9]} target="_blank" rel="noreferrer noopener">
          {inline(match[8], k)}
        </a>,
      );
    }
    last = at + match[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

/** Inline text where a single newline is a line break, as models intend it. */
function lines(text: string, key: string): ReactNode[] {
  return text.split("\n").flatMap((line, i) => (i === 0 ? inline(line, `${key}.${i}`) : [<br key={`${key}.br${i}`} />, ...inline(line, `${key}.${i}`)]));
}

// ---- blocks -----------------------------------------------------------------

function CodeBlock({ lang, text }: { lang: string; text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="md-pre">
      <div className="md-pre-head">
        <span>{lang || "code"}</span>
        <button
          type="button"
          className="md-pre-copy"
          onClick={() => {
            void navigator.clipboard?.writeText(text).then(() => {
              setCopied(true);
              window.setTimeout(() => setCopied(false), 1500);
            });
          }}
        >
          <Icon name={copied ? "check" : "copy"} size="sm" />
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
      <pre>
        <code>{text}</code>
      </pre>
    </div>
  );
}

const TASK = /^\[([ xX])\]\s+(.*)$/s;

function ListBlock({ block, k }: { block: Extract<Block, { kind: "list" }>; k: string }) {
  const hasTasks = block.items.some((item) => TASK.test(item));
  const children = block.items.map((item, i) => {
    const task = item.match(TASK);
    if (task) {
      const done = task[1] !== " ";
      return (
        <li key={i} className={`md-task ${done ? "is-done" : ""}`}>
          <span className="md-task-box" aria-hidden="true">
            {done && <Icon name="check" size="xs" />}
          </span>
          <span>
            <span className="sr-only">{done ? "Done: " : "To do: "}</span>
            {lines(task[2], `${k}.${i}`)}
          </span>
        </li>
      );
    }
    return <li key={i}>{lines(item, `${k}.${i}`)}</li>;
  });
  if (block.ordered) {
    return (
      <ol start={block.start} className="md-list">
        {children}
      </ol>
    );
  }
  return <ul className={`md-list ${hasTasks ? "is-tasks" : ""}`}>{children}</ul>;
}

export function Markdown({ text }: { text: string }) {
  const blocks = parseBlocks(text);
  return (
    <div className="md">
      {blocks.map((block, i) => {
        const k = `b${i}`;
        switch (block.kind) {
          case "code":
            return <CodeBlock key={k} lang={block.lang} text={block.text} />;
          case "heading": {
            // Scaled down one step: an answer's "# Title" is a section inside a
            // conversation, not the page's heading.
            const Tag = `h${Math.min(block.level + 1, 6)}` as "h2";
            return <Tag key={k}>{inline(block.text, k)}</Tag>;
          }
          case "list":
            return <ListBlock key={k} block={block} k={k} />;
          case "quote":
            return <blockquote key={k}>{lines(block.text, k)}</blockquote>;
          case "rule":
            return <hr key={k} />;
          case "table":
            return (
              <div key={k} className="md-table">
                <table>
                  <thead>
                    <tr>
                      {block.head.map((cell, c) => (
                        <th key={c}>{inline(cell, `${k}.h${c}`)}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {block.rows.map((row, r) => (
                      <tr key={r}>
                        {row.map((cell, c) => (
                          <td key={c}>{inline(cell, `${k}.${r}.${c}`)}</td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            );
          default:
            return <p key={k}>{lines(block.text, k)}</p>;
        }
      })}
    </div>
  );
}
