/**
 * New work — "what do you want done, and what should the agent look at?"
 *
 * The previous version of this screen was a configuration form with a prompt
 * preview rendered in the browser, and it made three statements the backend
 * disagreed with: it computed a risk tier from scope glob strings (the server
 * computes it from the actual diff), it said MEDIUM merges automatically (only
 * LOW does), and it said a scheduler would pick the task up on its own (nothing
 * is resident). All three are gone, and the reason they were possible is gone
 * with them: **this screen computes no policy.**
 *
 * What it collects is four things, in the order a person thinks of them:
 *
 *   1. What do you want to accomplish?   -> objective
 *   2. What should it look at?           -> context
 *   3. What may it change?               -> write scope
 *   4. Who does it?                      -> agent
 *
 * Everything else - budgets, risk, dependencies - is behind "More options",
 * because it has a working default and asking about it up front turns a
 * two-minute request into a form.
 *
 * The prompt is not previewed here. It is rendered by the server, and the server
 * cannot render it until the task exists; a browser-side approximation is what
 * the old screen had, and it drifted. Instead the created task lands on Task
 * Detail, where the real instructions are shown.
 */

import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api, ApiError, type ContextItem, type Task,
  errorText,
} from "../api";
import { StatusBanner } from "./StatusBanner";
import { ContextPicker } from "./ContextPicker";
import { Icon } from "./Icon";
import { ScreenHeader } from "./ScreenHeader";

interface TaskComposerScreenProps {
  project: string | null;
  existingTasks: Task[];
  developerMode?: boolean;
}

export function TaskComposerScreen({
  project,
  existingTasks,
  developerMode = false,
}: TaskComposerScreenProps) {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  // The Work composer hands the sentence over rather than creating a task from
  // it, so whatever was typed there arrives as the objective and is not retyped.
  // Read once as the initial value: this is the user's text, and a later URL
  // change must not overwrite what they have since edited.
  const initialObjective = searchParams.get("objective") ?? "";
  const [objective, setObjective] = useState(initialObjective);
  const [title, setTitle] = useState(() => {
    if (!initialObjective.trim()) return "";
    const firstLine = initialObjective.trim().split("\n")[0].trim();
    return firstLine.length > 70 ? `${firstLine.slice(0, 67)}...` : firstLine;
  });
  const [context, setContext] = useState<ContextItem[]>([]);
  const [writeScopes, setWriteScopes] = useState<string[]>([]);
  const [newWriteGlob, setNewWriteGlob] = useState("");

  const [agents, setAgents] = useState<
    { name: string; adapter: string; enabled: boolean; enforcesScope: boolean }[]
  >([]);
  const [selectedAgent, setSelectedAgent] = useState<string>("");

  const [advanced, setAdvanced] = useState(false);
  const [risk, setRisk] = useState<"LOW" | "MEDIUM" | "HIGH">("LOW");
  const [maxTokens, setMaxTokens] = useState<string>("");
  const [maxWall, setMaxWall] = useState<string>("");
  const [maxRetries, setMaxRetries] = useState<string>("2");
  const [selectedDeps, setSelectedDeps] = useState<string[]>([]);

  const [busy, setBusy] = useState<null | "create" | "create_and_run">(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!project) return;
    api
      .agents(project)
      .then((rows) => {
        // Capability comes from the stored probe, not from the adapter's name.
        // Guessing it from the string "claude" was how the old Settings screen
        // ended up asserting a capability nobody had measured.
        const list = rows.map((r) => ({
          name: r.agent.name,
          adapter: r.agent.adapter,
          enabled: (r.agent as { enabled?: boolean }).enabled !== false,
          enforcesScope:
            ((r.agent as { capabilities?: Record<string, unknown> }).capabilities?.[
              "permission_hook"
            ] ?? false) === true,
        }));
        setAgents(list);
        const usable = list.find((a) => a.enabled);
        if (usable) setSelectedAgent(usable.name);
      })
      .catch(() => {
        /* the picker degrades to "no agents"; the create path still works */
      });
  }, [project]);

  const chosenAgent = agents.find((a) => a.name === selectedAgent) ?? null;

  const addContext = async (paths: string[]) => {
    if (!project) return;
    try {
      const resolved = await api.resolveContext(project, paths);
      setContext((current) => {
        const seen = new Set(current.map((c) => c.path));
        return [...current, ...resolved.items.filter((i) => !seen.has(i.path))];
      });
    } catch (exc) {
      setError(errorText(exc));
    }
  };

  const removeContext = (path: string) =>
    setContext((current) => current.filter((c) => c.path !== path));

  const addWriteGlob = () => {
    const trimmed = newWriteGlob.trim();
    if (trimmed && !writeScopes.includes(trimmed)) {
      setWriteScopes([...writeScopes, trimmed]);
      setNewWriteGlob("");
    }
  };

  /**
   * The one thing worth blocking on, and it is the backend's rule not ours: the
   * scheduler skips a task with no write scope saying "every write would be
   * denied". Letting it be created and stall later is a worse way to learn that.
   */
  const scopeWarning = writeScopes.length === 0;

  const invalidContext = useMemo(() => context.filter((c) => !c.valid), [context]);

  const submit = async (autoRun: boolean) => {
    if (!project) {
      setError("No project selected");
      return;
    }
    if (!title.trim()) {
      setError("Give the task a short title so it can be found later");
      return;
    }
    setBusy(autoRun ? "create_and_run" : "create");
    setError(null);
    try {
      const created = await api.createTask(project, {
        title: title.trim(),
        objective: objective.trim(),
        context: context.map((c) => c.path),
        scope: writeScopes,
        depends_on: selectedDeps,
        risk,
        max_tokens: maxTokens ? Number(maxTokens) : undefined,
        max_runtime: maxWall ? Number(maxWall) : undefined,
        max_retries: maxRetries ? Number(maxRetries) : undefined,
      });

      if (autoRun) {
        // Deliberately after creation and not folded into it: if the run is
        // refused - no agents, a duplicate, a state that will not start - the
        // task still exists and the user is taken to it with the real reason,
        // rather than losing what they typed to a failed compound action.
        try {
          await api.runTask(project, created.task.ref, {
            ...(selectedAgent ? { agent: selectedAgent } : {}),
          });
        } catch (exc) {
          navigate(`/tasks/${created.task.ref}`, {
            state: { notice: describeRunFailure(exc) },
          });
          return;
        }
      }
      navigate(`/tasks/${created.task.ref}`);
    } catch (exc) {
      setError(errorText(exc));
      setBusy(null);
    }
  };

  return (
    <div className="composer">
      <div className="breadcrumb">
        <Link to="/tasks">Tasks</Link> <span aria-hidden="true">/</span> <span>New task</span>
      </div>

      <ScreenHeader title="New task" subtitle="Work the orchestrator runs on its own, in its own branch" />

      {error && <StatusBanner variant="error">{error}</StatusBanner>}

      <form
        className="composer-form"
        onSubmit={(e) => {
          e.preventDefault();
          void submit(false);
        }}
      >
        {/* ── 1. What do you want to accomplish? ────────────────────── */}
        <section className="panel">
          <div className="panel-header">
            <h2 className="section-label">What do you want to accomplish?</h2>
          </div>
          <div className="panel-body composer-field">
            <label className="field-label" htmlFor="composer-title">
              Short name
            </label>
            <input
              id="composer-title"
              type="text"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              placeholder="Cache the aggregate query"
              required
            />

            <label className="field-label" htmlFor="composer-objective">
              What you want done
            </label>
            <p className="small muted field-help">
              Written in your words and sent to the agent unchanged. Say what done
              looks like rather than how to get there.
            </p>
            <textarea
              id="composer-objective"
              rows={5}
              value={objective}
              onChange={(e) => setObjective(e.target.value)}
              placeholder="Wide date ranges on the Reports page take about nine seconds. Get them under 400ms, and cover the boundary cases with tests."
            />
          </div>
        </section>

        {/* ── 2. Context ─────────────────────────────────────────────── */}
        <section className="panel">
          <div className="panel-body">
            <ContextPicker
              project={project}
              selected={context}
              onAdd={addContext}
              onRemove={removeContext}
              developerMode={developerMode}
            />
            {invalidContext.length > 0 && (
              <StatusBanner variant="warn">
                {invalidContext.length} attachment
                {invalidContext.length === 1 ? "" : "s"} could not be found and will
                be refused on create. Remove them or fix the path.
              </StatusBanner>
            )}
          </div>
        </section>

        {/* ── 3. What may it change? ─────────────────────────────────── */}
        <section className="panel">
          <div className="panel-header">
            <h2 className="section-label">What may it change?</h2>
            <span className="section-subtitle">
              enforced as the agent writes, not checked afterwards
            </span>
          </div>
          <div className="panel-body composer-field">
            {writeScopes.map((glob) => (
              <div key={glob} className="scope-item write editable">
                <span>{glob}</span>
                <button
                  type="button"
                  className="context-chip-x"
                  onClick={() => setWriteScopes(writeScopes.filter((g) => g !== glob))}
                  aria-label={`Remove ${glob}`}
                >
                  ×
                </button>
              </div>
            ))}
            <div className="inline-add">
              <input
                type="text"
                value={newWriteGlob}
                onChange={(e) => setNewWriteGlob(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    addWriteGlob();
                  }
                }}
                placeholder="src/reports/**"
              />
              <button type="button" className="ghost" onClick={addWriteGlob}>
                Add
              </button>
            </div>
            {scopeWarning && (
              <StatusBanner variant="warn">
                With nothing here the task can be created but will never run — the
                scheduler skips a task that declares no write scope, because every
                write would be refused.
              </StatusBanner>
            )}
          </div>
        </section>

        {/* ── 4. Who does it? ────────────────────────────────────────── */}
        <section className="panel">
          <div className="panel-header">
            <h2 className="section-label">Agent</h2>
          </div>
          <div className="panel-body composer-field">
            {agents.length === 0 ? (
              <p className="small muted note-flush">
                No agents are registered. You can still create the task; it will wait
                until one exists. Register one on the <Link to="/agents">Agents</Link>{" "}
                screen.
              </p>
            ) : (
              <>
                <select
                  value={selectedAgent}
                  onChange={(e) => setSelectedAgent(e.target.value)}
                >
                  {agents.map((a) => (
                    <option key={a.name} value={a.name} disabled={!a.enabled}>
                      {a.name} ({a.adapter}){a.enabled ? "" : " — disabled"}
                    </option>
                  ))}
                </select>
                {chosenAgent && !chosenAgent.enforcesScope && (
                  <StatusBanner variant="warn">
                    {chosenAgent.name} reports that it cannot enforce file scope, so
                    it will be refused at launch unless the safety override is turned
                    off in Settings. That is the intended behaviour, not a fault.
                  </StatusBanner>
                )}
              </>
            )}
          </div>
        </section>

        {/* ── More options ───────────────────────────────────────────── */}
        <section className="panel">
          <div className="panel-header">
            <h2 className="section-label">More options</h2>
            <button
              type="button"
              className="ghost"
              onClick={() => setAdvanced((a) => !a)}
            >
              {advanced ? "Hide" : "Show"}
            </button>
          </div>
          {advanced && (
            <div className="panel-body composer-advanced">
              <div className="composer-field">
                <label className="field-label">Risk tier</label>
                <p className="small muted field-help">
                  A starting point, not the verdict. Once there is a diff the server
                  assesses risk from what actually changed, and it only ever
                  escalates — a migration, an auth file, a dependency manifest or a
                  large diff forces a human gate regardless of what is chosen here.
                  Only LOW is merged without asking.
                </p>
                <div className="segmented">
                  {(["LOW", "MEDIUM", "HIGH"] as const).map((t) => (
                    <button
                      key={t}
                      type="button"
                      className={risk === t ? "active" : ""}
                      onClick={() => setRisk(t)}
                    >
                      {t}
                    </button>
                  ))}
                </div>
              </div>

              <div className="composer-field">
                <label className="field-label">Budgets for this task</label>
                <p className="small muted field-help">
                  Leave empty to use the project defaults from Settings. Hitting a
                  budget stops the run as resumable, not as failed.
                </p>
                <div className="grid grid-3">
                  <label className="small">
                    tokens
                    <input
                      type="number"
                      value={maxTokens}
                      placeholder="default"
                      onChange={(e) => setMaxTokens(e.target.value)}
                    />
                  </label>
                  <label className="small">
                    seconds
                    <input
                      type="number"
                      value={maxWall}
                      placeholder="default"
                      onChange={(e) => setMaxWall(e.target.value)}
                    />
                  </label>
                  <label className="small">
                    retries
                    <input
                      type="number"
                      value={maxRetries}
                      onChange={(e) => setMaxRetries(e.target.value)}
                    />
                  </label>
                </div>
              </div>

              {existingTasks.length > 0 && (
                <div className="composer-field">
                  <label className="field-label">Wait for</label>
                  <p className="small muted field-help">
                    This task will not start until these finish.
                  </p>
                  <div className="chip-row">
                    {existingTasks.map((t) => {
                      const on = selectedDeps.includes(t.ref);
                      return (
                        <button
                          key={t.ref}
                          type="button"
                          className={`chip${on ? " on" : ""}`}
                          onClick={() =>
                            setSelectedDeps(
                              on
                                ? selectedDeps.filter((d) => d !== t.ref)
                                : [...selectedDeps, t.ref],
                            )
                          }
                        >
                          <Icon name={on ? "check" : "plus"} size="xs" />
                          {t.ref}
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          )}
        </section>

        {/* ── Review, then create ────────────────────────────────────── */}
        <section className="panel composer-review">
          <div className="panel-header">
            <h2 className="section-label">What will happen</h2>
          </div>
          <div className="panel-body">
            <ul className="plain small review-list">
              <li>
                A task called <strong>{title.trim() || "(untitled)"}</strong> is
                created and queued.
              </li>
              <li>
                {context.length > 0
                  ? `${context.length} attachment${context.length === 1 ? "" : "s"} ` +
                    "are recorded against it and named in the instructions the agent receives."
                  : "No context is attached; the agent starts from the objective and its worktree."}
              </li>
              <li>
                {writeScopes.length > 0
                  ? `It may write to ${writeScopes.join(", ")} and nothing else.`
                  : "It declares no write scope, so it will not start until one is added."}
              </li>
              <li>
                {selectedDeps.length > 0
                  ? `It waits for ${selectedDeps.join(", ")}.`
                  : "It has no dependencies."}
              </li>
              <li>
                Nothing starts on its own. Use <em>Create &amp; start</em>, or start it
                from the task screen when you are ready.
              </li>
            </ul>

            <div className="composer-actions">
              <button
                type="button"
                className="act act-primary"
                disabled={busy !== null || !title.trim()}
                onClick={() => void submit(true)}
              >
                {busy === "create_and_run" ? "Starting…" : "Create & start"}
              </button>
              <button
                type="submit"
                className="act act-neutral"
                disabled={busy !== null || !title.trim()}
              >
                {busy === "create" ? "Creating…" : "Create only"}
              </button>
            </div>
          </div>
        </section>
      </form>
    </div>
  );
}

/** The server's own words, with the status turned into something readable. */
function describeRunFailure(exc: unknown): string {
  if (exc instanceof ApiError) {
    if (exc.conflict) return `The task was created but did not start: ${exc.message}`;
    if (exc.offline)
      return "The task was created. The request to start it never reached the backend — try Start from here.";
    return `The task was created but did not start: ${exc.message}`;
  }
  return `The task was created but did not start: ${errorText(exc)}`;
}
