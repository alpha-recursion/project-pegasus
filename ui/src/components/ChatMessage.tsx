/**
 * One turn in the transcript.
 */

import { useState } from "react";
import type { ChatMessage as Message, ContentBlock } from "../api";
import { useCurrency } from "../context/CurrencyContext";
import { Icon } from "./Icon";
import { Markdown } from "./Markdown";
import { ThoughtProcess, splitTurn } from "./ThoughtProcess";

/** Providers whose shown reasoning is a summary requested from the API
 *  (`display: "summarized"`), not the model's raw chain of thought. */
const SUMMARIZED_THINKING = new Set(["claude_code", "anthropic"]);

/**
 * The tools that can leave a change behind.
 *
 * Named rather than derived: a tool this list does not know about is treated as
 * read-only, so a future tool is under-reported rather than over-claimed. `Bash`
 * is here because `echo x > file` writes as surely as an edit does - the same
 * reason it is in the scope hook's matcher and not in its path-carrying set.
 */
const WRITE_TOOLS = new Set([
  "Write",
  "write_file",
  "Edit",
  "edit_file",
  "MultiEdit",
  "NotebookEdit",
  "Bash",
  "terminal",
]);

export function ChatMessageView({
  message,
  modelLabel,
  onReview,
  onRetry,
  isLatest = false,
  developerMode = false,
}: {
  message: Message;
  modelLabel?: string;
  onReview?: () => void;
  /** Present only on the newest reply, and only between turns. Sends the
   *  question before it again - a new turn, not a rewrite of this one, which
   *  is why it is not called "Regenerate": this answer stays in the history. */
  onRetry?: () => void;
  /** The newest turn keeps its actions visible; older ones show them on hover,
   *  so a long transcript is not a column of repeated buttons. */
  isLatest?: boolean;
  /** The shell's developer switch. On this surface it reveals the stored row
   *  behind a turn - the normalized blocks, the sequence number, the state -
   *  which is what somebody debugging a provider actually needs and what the
   *  switch previously did nothing about here. */
  developerMode?: boolean;
}) {
  const { formatCost } = useCurrency();
  const isUser = message.role === "USER";
  // One ordered timeline - reasoning, tool calls and what was said between
  // them - and then the answer. A user turn has no process, so all of it is
  // the body.
  const { steps, answer: body } = splitTurn(message.content);
  const tools = message.content.filter(
    (b) => b.kind === "TOOL_USE" || b.kind === "TOOL_RESULT",
  );
  // Only a turn that could have written offers the working-tree link. A turn
  // that only read files changed nothing, and putting the control on it implies
  // there is something of its to look at.
  const mayHaveWritten = message.content.some(
    (b) => b.kind === "TOOL_USE" && b.tool_name != null && WRITE_TOOLS.has(b.tool_name),
  );
  const plain = body
    .filter((b) => b.kind === "TEXT" || b.kind === "CODE")
    .map((b) => b.text ?? "")
    .join("\n\n");

  const time = new Date(message.created_at).toLocaleString([], {
    hour: "2-digit",
    minute: "2-digit",
    day: "numeric",
    month: "short",
  });

  // A row holding only tool results (the API path's tool round-trip) has
  // nothing a person reads; its calls are already in the reply's timeline.
  if (!isUser && steps.length === 0 && body.length === 0 && !message.error && !developerMode) {
    return null;
  }

  if (isUser) {
    return (
      <article className="msg is-user" title={time}>
        <div className="msg-bubble">
          {body.map((block, i) =>
            block.kind === "TEXT" ? (
              <p key={i} className="msg-user-text">{block.text}</p>
            ) : (
              <Block key={i} block={block} />
            ),
          )}
        </div>
        <div className="msg-actions">
          <CopyButton text={plain} label="Copy message" />
        </div>
      </article>
    );
  }

  const finished = message.state !== "STREAMING";
  const meta = [
    modelLabel,
    message.output_tokens > 0 &&
      `${message.input_tokens.toLocaleString()} in · ${message.output_tokens.toLocaleString()} out`,
    message.cost > 0 && formatCost(message.cost),
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <article className={`msg is-assistant ${isLatest ? "is-latest" : ""}`} title={time}>
      {steps.length > 0 && (
        <ThoughtProcess
          steps={steps}
          summarized={SUMMARIZED_THINKING.has(message.provider ?? "")}
        />
      )}

      {tools.length > 0 && (
        <StagedChangesCard
          calls={tools.filter((b) => b.kind === "TOOL_USE")}
          results={new Map(tools.filter((b) => b.kind === "TOOL_RESULT").map((b) => [b.tool_id ?? "", b]))}
        />
      )}

      <div className="msg-body">
        {body.map((block, i) => (
          <Block key={i} block={block} />
        ))}
      </div>

      {message.error && (
        <div className="chat-error" role="alert">
          {message.state === "FAILED" && <strong>This turn failed. </strong>}
          {message.error}
        </div>
      )}

      {developerMode && (
        <details className="chat-raw">
          <summary>
            seq {message.seq} · {message.state}
            {message.provider ? ` · ${message.provider}` : ""}
            {message.model_key ? ` · ${message.model_key}` : ""}
          </summary>
          <pre>{JSON.stringify(message.content, null, 2)}</pre>
        </details>
      )}

      {finished && (
        <div className="msg-actions">
          {plain && <CopyButton text={plain} label="Copy reply" />}
          {onRetry && (
            <button
              type="button"
              className="msg-action"
              onClick={onRetry}
              aria-label="Ask again"
              title="Send your last message again as a new turn"
            >
              <Icon name="refresh" size="sm" />
            </button>
          )}
          {mayHaveWritten && onReview && (
            /* Named for what it opens, not for what produced it. The panel
               shows the whole working tree - this turn's edits, earlier
               turns', and the person's own - and git cannot separate them, so
               a label like "Review changes" sitting in one turn's footer
               would assert an attribution nothing here can support. */
            <button
              type="button"
              className="msg-action has-label"
              onClick={onReview}
              title="Show every uncommitted change in this repository"
            >
              <Icon name="git-branch" size="sm" />
              Working tree
            </button>
          )}
          {/* Which model answered is said on every reply, because a thread can
              switch model mid-conversation and the answer belongs to the one
              that wrote it, not to whatever is selected now. */}
          {meta && <span className="msg-meta">{meta}</span>}
        </div>
      )}
    </article>
  );
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      className="msg-action"
      aria-label={copied ? "Copied" : label}
      title={copied ? "Copied" : label}
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(() => {
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1500);
        });
      }}
    >
      <Icon name={copied ? "check" : "copy"} size="sm" />
    </button>
  );
}

function getTargetFile(call: ContentBlock): string | null {
  const input = call.tool_input;
  if (!input || typeof input !== "object") return null;
  const raw = input.TargetFile ?? input.file_path ?? input.path ?? input.notebook_path;
  return typeof raw === "string" && raw.trim() ? raw.trim() : null;
}

function StagedChangesCard({ calls, results }: { calls: ContentBlock[]; results: Map<string, ContentBlock> }) {
  const writeCalls = calls.filter((c) =>
    c.tool_name === "write_to_file" ||
    c.tool_name === "replace_file_content" ||
    c.tool_name === "multi_replace_file_content" ||
    c.tool_name === "Write" ||
    c.tool_name === "write_file" ||
    c.tool_name === "Edit" ||
    c.tool_name === "edit_file" ||
    c.tool_name === "MultiEdit" ||
    c.tool_name === "NotebookEdit"
  );

  if (writeCalls.length === 0) return null;

  return (
    <div className="staged-changes-premium">
      <div className="staged-head">
        {/* No insertion/deletion counts: the tool calls say which files were
            touched, not by how many lines. The figures that used to sit here
            were hardcoded, so every turn reported the same invented +182/-47. */}
        <span className="staged-label">Staged changes</span>
        <span className="staged-count">
          {writeCalls.length} {writeCalls.length === 1 ? "file" : "files"}
        </span>
      </div>
      <div className="staged-files">
        {writeCalls.map((call, i) => {
          const isAdd =
            call.tool_name === "write_to_file" ||
            call.tool_name === "Write" ||
            call.tool_name === "write_file";
          const failed = results.get(call.tool_id ?? "")?.is_error ?? false;
          const targetPath = getTargetFile(call);
          const target = targetPath ? targetPath.split(/[\\/]/).pop() ?? "file" : "file";
          return (
            <span key={i} className={`staged-file ${failed ? "is-failed" : ""}`} title={targetPath ?? undefined}>
              <span className={`staged-mark ${failed ? "is-failed" : isAdd ? "is-add" : "is-mod"}`}>
                {failed ? "!" : isAdd ? "A" : "M"}
              </span>
              {target}
            </span>
          );
        })}
      </div>
    </div>
  );
}

function Block({ block }: { block: ContentBlock }) {
  if (block.kind === "TEXT") {
    return <Markdown text={block.text || ""} />;
  }
  if (block.kind === "CODE") {
    return <Markdown text={"```" + (block.language ?? "") + "\n" + (block.text ?? "") + "\n```"} />;
  }
  if (block.kind === "IMAGE") {
    const source = block.data
      ? `data:${block.media_type ?? "image/png"};base64,${block.data}`
      : block.path ?? "";
    return <img className="chat-image" src={source} alt="attached" />;
  }
  if (block.kind === "FILE") {
    return <div className="chat-file">{block.path ?? block.media_type ?? "file"}</div>;
  }
  return null;
}
