import { useCallback, useEffect, useState } from "react";
import {
  api,
  type ThreadDetail,
  type LiveActivity,
  type LiveTurnUsage,
  type ThreadCheckRun,
  type ModelOption,
  errorText,
} from "../api";
import { DiffViewer } from "./DiffViewer";
import { Icon } from "./Icon";
import { compact } from "../usage";
import type { RuntimeSnapshot } from "../runtime";
import { useCurrency } from "../context/CurrencyContext";
import type { DiffView } from "../api";

/** Which half of the panel is on screen. The *state* of the run is a separate
 *  question, answered by `RuntimeSnapshot` - conflating the two is what made
 *  five different situations render as one. */
export type InspectorMode = "runtime" | "review";

interface InspectorPanelProps {
  mode: InspectorMode;
  /** What the agent is doing, derived in [runtime.ts](../runtime.ts). */
  runtime: RuntimeSnapshot;
  /** Resume a paused turn. Drawn only in the paused state. */
  onContinue?: () => void;
  /** Send the failed message again. Drawn only in the failed state. */
  onRetry?: () => void;
  /** The error the last turn ended on, where there was one. */
  errorText?: string | null;
  /** Switch which half is showing. Without it, opening the working-tree view
   *  was a one-way door: the panel used to reset itself when a turn ended, and
   *  now that it stays, there has to be a way back. */
  onSelectMode?: (mode: InspectorMode) => void;
  detail: ThreadDetail | null;
  activity: LiveActivity[];
  status: string;
  /** Which repository and conversation the review mode reads. Without them it
   *  has nothing to ask about, which is what it had before. */
  project: string | null;
  threadRef: string | null;
  /** The model answering, for the context window a percentage is measured
   *  against. Null when the registry has no row for it, and then the context
   *  meter is omitted rather than measured against a guess. */
  model: ModelOption | null;
  /** When the turn in flight started, as `Date.now()`. Null between turns. */
  turnStartedAt: number | null;
  /** What the running turn has spent, as the provider last reported it. Null
   *  until its first `usage` event, and null between turns. */
  liveUsage: LiveTurnUsage | null;
}

/**
 * The right-hand panel, for the two modes that still have something to say.
 *
 * It used to carry a chat mode as well - a model selector and the plan
 * consumption block. Both moved to where they are acted on: the model to the
 * composer, beside the message it governs, and plan consumption to the side
 * panel, where it is visible from every screen instead of only while a
 * conversation happens to be open. An idle panel repeating two controls that
 * exist elsewhere is width the transcript should have.
 *
 * Nothing renders while a conversation is merely open, so the panel appears
 * when a turn starts and goes when it ends.
 */
export function InspectorPanel({
  mode,
  runtime,
  onContinue,
  onRetry,
  errorText: turnError,
  onSelectMode,
  detail,
  activity,
  status,
  project,
  threadRef,
  model,
  turnStartedAt,
  liveUsage,
}: InspectorPanelProps) {
  // Lifted out of the review panel so a verification result survives a switch
  // back to the running view. The panel element stays mounted across modes, so
  // state here outlives the mode; state inside a mode's component would be
  // thrown away and the runtime view would have to claim it did not know.
  const checks = useChecks(project, threadRef);

  // Nothing has run, so there is nothing to describe. Every other state has
  // something worth saying, including the ones that used to render as an empty
  // panel or as no panel at all.
  if (runtime.state === "idle" && mode !== "review") return null;

  return (
    <aside className="inspector-panel">
      {onSelectMode && (
        <div className="inspector-tabs" role="tablist" aria-label="Inspector view">
          <button
            type="button"
            role="tab"
            aria-selected={mode === "runtime"}
            className={`inspector-tab ${mode === "runtime" ? "is-on" : ""}`}
            onClick={() => onSelectMode("runtime")}
          >
            Run
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === "review"}
            className={`inspector-tab ${mode === "review" ? "is-on" : ""}`}
            onClick={() => onSelectMode("review")}
          >
            Working tree
          </button>
        </div>
      )}
      {mode === "runtime" && (
        <RuntimeInspector
          runtime={runtime}
          activity={activity}
          status={status}
          detail={detail}
          model={model}
          turnStartedAt={turnStartedAt}
          liveUsage={liveUsage}
          checks={checks}
          onContinue={onContinue}
          onRetry={onRetry}
          turnError={turnError ?? null}
        />
      )}
      {mode === "review" && (
        <ReviewInspector project={project} threadRef={threadRef} checks={checks} />
      )}
    </aside>
  );
}

/** The one-line heading each state gets, so the panel says which it is in. */
const STATE_LABEL: Record<RuntimeSnapshot["state"], string> = {
  idle: "Idle",
  running: "Working",
  paused: "Paused",
  waiting: "Blocked on a write grant",
  failed: "The turn failed",
  completed: "Finished",
};

const TOOL_VERBS: Record<string, string> = {
  Read: "Reading",
  read_file: "Reading",
  Write: "Writing",
  write_file: "Writing",
  Edit: "Editing",
  edit_file: "Editing",
  MultiEdit: "Editing",
  NotebookEdit: "Editing notebook",
  Bash: "Running",
  terminal: "Running",
  Glob: "Finding files",
  Grep: "Searching",
  search: "Searching",
  list_files: "Listing",
  git_status: "Checking git status",
  git_diff: "Reading changes",
  run_checks: "Running verification",
  WebSearch: "Searching the web",
  WebFetch: "Fetching",
  Task: "Delegating",
};

function label(tool: string): string {
  return TOOL_VERBS[tool] ?? tool;
}

/**
 * What the agent is doing, and what it has already done.
 *
 * The outcome of a past call is read from its `TOOL_RESULT`, never assumed. An
 * earlier version pushed every `TOOL_USE` block with a literal `result: "done"`
 * and drew a tick beside it, so a tool that had errored, and a tool whose
 * result had not arrived, both rendered as a success. That is the failure this
 * whole pass exists to find: a status the backend never asserted, displayed as
 * though it had.
 *
 * A call with no result yet is shown as pending rather than dropped - the model
 * issued it, and "we do not know how that ended" is the true statement.
 */
function RuntimeInspector({
  runtime,
  activity,
  status,
  detail,
  model,
  turnStartedAt,
  liveUsage,
  checks,
  onContinue,
  onRetry,
  turnError,
}: {
  runtime: RuntimeSnapshot;
  activity: LiveActivity[];
  status: string;
  detail: ThreadDetail | null;
  model: ModelOption | null;
  turnStartedAt: number | null;
  liveUsage: LiveTurnUsage | null;
  checks: ChecksState;
  onContinue?: () => void;
  onRetry?: () => void;
  turnError: string | null;
}) {
  const pastCalls = completedCalls(detail);
  const running = activity.find((row) => row.state === "running");
  const state = runtime.state;
  const live = state === "running";

  return (
    <div className="inspector-executing">
      {/* Which of the six this is, said in words. The panel used to look the
          same whether a turn was streaming, had been stopped, had failed, or
          had finished ten minutes ago. */}
      <div className="inspector-section">
        <h3>{STATE_LABEL[state]}</h3>

        {live && (
          <p className="inspector-step">
            {running
              ? `${label(running.tool)}${running.subject ? ` ${running.subject}` : ""}`
              : status || "Thinking"}
          </p>
        )}

        {/* Paused is deliberate, so it does not get a spinner. It gets what was
            reached and the way back in. */}
        {state === "paused" && (
          <>
            <p className="inspector-step">
              Stopped at your request. Everything the turn had written is kept.
            </p>
            {onContinue && (
              <div className="inspector-actions">
                <button type="button" className="inspector-action is-primary" onClick={onContinue}>
                  Continue
                </button>
              </div>
            )}
          </>
        )}

        {/* Not "working", and not an error either: the product said no, and the
            person reading this is the one who can say yes. */}
        {state === "waiting" && (
          <>
            <p className="inspector-step">
              The model asked for {runtime.denials.length === 1 ? "a path" : "paths"} this
              conversation may not change.
            </p>
            <ul className="inspector-denials">
              {runtime.denials.map((denial, i) => (
                <li key={i}>
                  <span className="inspector-denial-tool">{label(denial.tool)}</span>
                  <span className="inspector-denial-detail">{denial.detail}</span>
                </li>
              ))}
            </ul>
            <p className="faint small">
              Grant write access beside the composer, then ask again.
            </p>
          </>
        )}

        {state === "failed" && (
          <>
            <p className="inspector-step is-bad">{turnError ?? "The turn ended on an error."}</p>
            {pastCalls.length > 0 && (
              <p className="faint small">
                {pastCalls.filter((c) => c.state === "done").length} of {pastCalls.length} tool
                calls had completed.
              </p>
            )}
            {onRetry && (
              <div className="inspector-actions">
                <button type="button" className="inspector-action is-primary" onClick={onRetry}>
                  Retry
                </button>
              </div>
            )}
          </>
        )}

        <RuntimeFacts
          detail={detail}
          model={model}
          turnStartedAt={turnStartedAt}
          liveUsage={liveUsage}
        />
      </div>

      <div className="inspector-section">
        <h3>Tool activity</h3>
        {/* The live status line belongs to a live turn. Showing it afterwards
            described work that had already stopped. */}
        {live && status ? (
          <div className="chat-working">{status}…</div>
        ) : activity.length === 0 && pastCalls.length === 0 ? (
          <p className="faint">No tool activity{live ? " yet" : ""}.</p>
        ) : null}

        {/* The turn in flight. */}
        {activity.length > 0 && (
          <div className="chat-live-activity">
            {activity.map((row) => (
              <div key={row.id} className={`chat-activity is-${row.state}`}>
                <span className="chat-activity-mark" aria-hidden="true">
                  <Icon name={markFor(row.state)} size="sm" />
                </span>
                <span className="chat-activity-tool">{label(row.tool)}</span>
                {row.subject && <span className="chat-activity-subject">{row.subject}</span>}
                {row.state === "denied" && (
                  <span className="chat-activity-subject">out of scope</span>
                )}
              </div>
            ))}
          </div>
        )}

        {/* Turns already stored. */}
        {activity.length === 0 && pastCalls.length > 0 && (
          <div className="chat-live-activity">
            {pastCalls.map((call) => (
              <div key={call.id} className={`chat-activity is-${call.state}`}>
                <span className="chat-activity-mark" aria-hidden="true">
                  <Icon name={markFor(call.state)} size="sm" />
                </span>
                <span className="chat-activity-tool">{label(call.tool)}</span>
                {call.state === "failed" && <span className="chat-activity-subject">failed</span>}
                {call.state === "denied" && (
                  <span className="chat-activity-subject">out of scope</span>
                )}
                {call.state === "pending" && (
                  <span className="chat-activity-subject">no result recorded</span>
                )}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Verification, only ever as strong as what was actually run. Nothing
          here infers a pass from a turn ending. */}
      <div className="inspector-section">
        <h3>Verification</h3>
        <ChecksSummary checks={checks} />
        {state === "completed" && !checks.result && (
          <div className="inspector-actions">
            <button
              type="button"
              className="inspector-action"
              onClick={checks.run}
              disabled={checks.running}
            >
              {checks.running && <span className="act-spinner" aria-hidden="true" />}
              {checks.running ? "Running…" : "Run checks"}
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

/**
 * The mark beside a tool call.
 *
 * A denial is its own mark. Drawing it with the failure cross said the tool
 * broke, when what happened is that the boundary held.
 */
function markFor(state: CallState | LiveActivity["state"]): "spinner" | "close" | "check" | "shield" {
  if (state === "running" || state === "pending") return "spinner";
  if (state === "denied") return "shield";
  if (state === "failed") return "close";
  return "check";
}

/**
 * The numbers a person watching a turn actually wants: how long it has been
 * going, how full the context is, what it has cost.
 *
 * Every figure names the thing it measures, because they do not all measure the
 * same thing and the version this replaces did not say so. It read the context
 * off the last stored assistant message and the tokens and cost off the
 * thread's running totals - neither of which moves until `turn_end`. So for the
 * entire time somebody was watching a turn, all three described the turn
 * *before* it: stale, plausible, and impossible to tell apart from live. That
 * is the same class of fabrication as a tick beside a tool call that errored.
 *
 * Now `liveUsage` carries what the provider has reported for the turn in
 * flight, arriving once per provider round. Where it exists a figure is live and
 * unqualified. Where it does not yet, the context row says which turn it is
 * describing, and the per-turn rows are simply absent - an omitted row is a
 * true statement and a zero is not.
 *
 * Cost is shown only where somebody already priced it: the thread's total comes
 * from the store, and a live turn's comes from a runtime that prices its own.
 * Multiplying tokens by a registry rate here would be a second pricer that
 * disagrees with the first the moment a provider reports cache-creation tokens.
 */
function RuntimeFacts({
  detail,
  model,
  turnStartedAt,
  liveUsage,
}: {
  detail: ThreadDetail | null;
  model: ModelOption | null;
  turnStartedAt: number | null;
  liveUsage: LiveTurnUsage | null;
}) {
  const { formatCost } = useCurrency();
  const [, tick] = useState(0);

  useEffect(() => {
    if (turnStartedAt == null) return;
    const clock = window.setInterval(() => tick((n) => n + 1), 1000);
    return () => window.clearInterval(clock);
  }, [turnStartedAt]);

  const usage = detail?.thread?.usage;
  const messages = detail?.messages ?? [];
  const lastAssistant = [...messages].reverse().find((m) => m.role !== "USER");

  // What the model was handed. Live where the turn has reported, otherwise the
  // last one that did - which is a different measurement and labelled as one.
  const contextUsed = liveUsage
    ? liveUsage.input_tokens + liveUsage.cache_read_tokens
    : lastAssistant
      ? lastAssistant.input_tokens + lastAssistant.cache_read_tokens
      : 0;
  const window_ = model?.context_window ?? null;
  const contextPct =
    window_ && contextUsed ? Math.min(100, (contextUsed / window_) * 100) : null;

  const turnTokens = liveUsage
    ? liveUsage.input_tokens + liveUsage.output_tokens + liveUsage.cache_read_tokens
    : null;

  const total =
    (usage?.input_tokens ?? 0) + (usage?.output_tokens ?? 0) + (usage?.cache_read_tokens ?? 0);

  return (
    <dl className="inspector-facts">
      {turnStartedAt != null && (
        <div className="inspector-fact">
          <dt>Elapsed</dt>
          <dd>{elapsed(turnStartedAt)}</dd>
        </div>
      )}
      {contextPct != null && (
        <div className="inspector-fact">
          <dt>Context</dt>
          <dd>
            {Math.round(contextPct)}% of {compact(window_ as number)}
            {/* Said out loud rather than left to be assumed. A turn that has
                not reported yet has no context figure of its own, and the one
                on screen belongs to the turn before it. */}
            {!liveUsage && <span className="inspector-fact-note">at last turn</span>}
          </dd>
        </div>
      )}
      {turnTokens != null && turnTokens > 0 && (
        <div className="inspector-fact">
          <dt>This turn</dt>
          <dd>{compact(turnTokens)} tokens</dd>
        </div>
      )}
      {liveUsage?.cost != null && liveUsage.cost > 0 && (
        <div className="inspector-fact">
          <dt>Turn cost</dt>
          <dd>{formatCost(liveUsage.cost)}</dd>
        </div>
      )}
      {total > 0 && (
        <div className="inspector-fact">
          {/* Cumulative over the thread, which is why it is not called "Tokens"
              beside a panel about one turn. */}
          <dt>Conversation</dt>
          <dd>{compact(total)} tokens</dd>
        </div>
      )}
      {usage != null && usage.cost > 0 && (
        <div className="inspector-fact">
          <dt>Total cost</dt>
          <dd>{formatCost(usage.cost)}</dd>
        </div>
      )}
    </dl>
  );
}

/** "0:07" / "1:42" / "12:03" - seconds matter while you are waiting on them. */
function elapsed(since: number): string {
  const seconds = Math.max(0, Math.floor((Date.now() - since) / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

type CallState = "done" | "failed" | "denied" | "pending";

/**
 * Every tool call in the stored transcript, paired with how it ended.
 *
 * `TOOL_USE` and `TOOL_RESULT` are separate blocks joined by `tool_id`, and a
 * result carries `is_error`. Both halves are needed: the use gives the name,
 * the result gives the outcome, and neither can be inferred from the other.
 */
function completedCalls(
  detail: ThreadDetail | null,
): { id: string; tool: string; state: CallState }[] {
  if (!detail?.messages) return [];

  const outcome = new Map<string, CallState>();
  for (const message of detail.messages) {
    for (const block of message.content) {
      if (block.kind === "TOOL_RESULT" && block.tool_id) {
        // Three outcomes, not two. A denial is the boundary working and a
        // failure is the work going wrong; the same cross for both said the
        // tool broke when nothing had.
        outcome.set(block.tool_id, block.denied ? "denied" : block.is_error ? "failed" : "done");
      }
    }
  }

  const calls: { id: string; tool: string; state: CallState }[] = [];
  for (const message of detail.messages) {
    for (const block of message.content) {
      if (block.kind !== "TOOL_USE" || !block.tool_name) continue;
      const id = block.tool_id ?? `${message.id}:${calls.length}`;
      const ended = block.tool_id ? outcome.get(block.tool_id) : undefined;
      calls.push({ id, tool: block.tool_name, state: ended ?? "pending" });
    }
  }
  return calls;
}

/**
 * The shared verification state.
 *
 * One reader, two views: the running panel reports the last result and the
 * review panel runs a new one. Both must agree, and they will, because there is
 * one piece of state rather than a copy per mode.
 *
 * `ran` is never inferred. Until somebody runs the checks this says so, because
 * "no checks have been run" and "the checks passed" are the two things a
 * verification line must never confuse.
 */
interface ChecksState {
  result: ThreadCheckRun | null;
  running: boolean;
  error: string | null;
  run: () => void;
}

function useChecks(project: string | null, threadRef: string | null): ChecksState {
  const [result, setResult] = useState<ThreadCheckRun | null>(null);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // A result belongs to the conversation it was run in, so opening another one
  // clears it rather than carrying somebody else's pass across.
  useEffect(() => {
    setResult(null);
    setError(null);
  }, [project, threadRef]);

  const run = useCallback(() => {
    if (!project || !threadRef) return;
    setRunning(true);
    void (async () => {
      try {
        setResult(await api.runThreadChecks(project, threadRef));
        setError(null);
      } catch (exc) {
        setError(errorText(exc));
      } finally {
        setRunning(false);
      }
    })();
  }, [project, threadRef]);

  return { result, running, error, run };
}

/** The verdict, in the same words wherever it is shown. */
function ChecksSummary({ checks }: { checks: ChecksState }) {
  const { result, running, error } = checks;

  if (running) return <p className="faint small">Running the project&rsquo;s checks…</p>;
  if (error) return <p className="small bad">{error}</p>;
  if (!result) {
    return (
      <p className="faint small">
        Not run for this conversation. A turn ending is not a pass.
      </p>
    );
  }
  if (!result.ran) return <p className="faint small">{result.reason}</p>;

  return (
    <>
      <p className={`small ${result.passed ? "ok" : "bad"}`}>
        {result.passed ? "All checks passed" : "Something is failing"} &middot;{" "}
        {result.seconds.toFixed(1)}s
      </p>
      <ul className="check-list">
        {result.checks.map((check) => (
          <li key={check.command} className={check.passed ? "is-ok" : "is-bad"}>
            <Icon name={check.passed ? "check" : "close"} size="sm" />
            <span className="check-command">{check.command}</span>
            {check.flaky && <span className="check-note">flaky</span>}
            {check.timed_out && <span className="check-note">timed out</span>}
          </li>
        ))}
      </ul>
    </>
  );
}

/**
 * Review: what is different in the working tree, and whether the checks pass.
 *
 * The caption matters more than the diff. A conversation edits the working tree
 * the person is also editing, so git cannot separate the model's changes from
 * their own - the panel says that rather than titling this "what the model
 * changed", which would be a claim nothing here can support. The control that
 * opens it is worded the same way, for the same reason.
 *
 * There is no Approve or Reject. A chat edit passes through no gate: the file
 * is already changed on disk, and a button that pretends to admit or refuse it
 * would describe a review step that does not exist. Approval lives on tasks,
 * where a branch, a verification run and an integration gate actually stand
 * between a change and `COMPLETED`.
 */
function ReviewInspector({
  project,
  threadRef,
  checks,
}: {
  project: string | null;
  threadRef: string | null;
  checks: ChecksState;
}) {
  const [diff, setDiff] = useState<DiffView | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    if (!project || !threadRef) return;
    setLoading(true);
    try {
      setDiff(await api.threadDiff(project, threadRef));
      setError(null);
    } catch (exc) {
      setError(errorText(exc));
    } finally {
      setLoading(false);
    }
  }, [project, threadRef]);

  useEffect(() => {
    void load();
  }, [load]);

  // The checks can change the tree (a formatter, a snapshot update), so the
  // diff is re-read once a run finishes rather than left describing the tree as
  // it was before.
  useEffect(() => {
    if (!checks.running && checks.result) void load();
  }, [checks.running, checks.result, load]);

  return (
    <div className="inspector-review">
      <div className="inspector-section is-fill">
        <h3>Current working-tree changes</h3>
        <p className="faint small">
          Everything uncommitted in this repository, including your own edits -
          git cannot tell them apart from the model&rsquo;s.
        </p>
        {error && <p className="small bad">{error}</p>}
        <div className="inspector-fill">
          <DiffViewer
            diff={
              diff ?? {
                available: false,
                reason: error ? "The working tree could not be read." : "Reading the working tree…",
                base: null,
                head: null,
                files: [],
                text: "",
              }
            }
          />
        </div>
      </div>

      <div className="inspector-section">
        <h3>Verification</h3>
        <ChecksSummary checks={checks} />
        <p className="faint small">
          Runs the project&rsquo;s allowlisted commands - never one typed here.
        </p>
        <div className="inspector-actions">
          <button
            type="button"
            className="inspector-action is-primary"
            onClick={checks.run}
            disabled={checks.running || !project || !threadRef}
          >
            {checks.running && <span className="act-spinner" aria-hidden="true" />}
            {checks.running ? "Running…" : "Run checks"}
          </button>
          <button
            type="button"
            className="inspector-action"
            onClick={() => void load()}
            disabled={loading || checks.running}
          >
            {loading ? "Refreshing…" : "Refresh diff"}
          </button>
        </div>
      </div>
    </div>
  );
}
