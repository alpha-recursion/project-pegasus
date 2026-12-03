import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ChevronDown, ChevronRight, FolderPlus, Info } from "lucide-react";
import { Drawer } from "../../components/ui/Dialog";
import { Button } from "../../components/ui/Button";
import { Field, Input, SearchInput, SegmentedTabs, TagInput, Textarea, Checkbox } from "../../components/ui/Form";
import { Chip } from "../../components/ui/Badge";
import { Banner, errorText } from "../../components/ui/Feedback";
import { PathPicker } from "../../components/domain/PathPicker";
import { taskHref } from "../../components/domain/TaskBits";
import { api, type CreateTaskBody } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import { useToast } from "../../components/ui/Toast";
import { RISK_META } from "../../lib/states";
import type { RiskTier } from "../../api/types";

export function CreateTaskDrawer({ project, open, onClose }: { project: string; open: boolean; onClose: () => void }) {
  const [title, setTitle] = useState("");
  const [objective, setObjective] = useState("");
  const [scope, setScope] = useState<string[]>([]);
  const [readScope, setReadScope] = useState<string[]>([]);
  const [deps, setDeps] = useState<string[]>([]);
  const [depQuery, setDepQuery] = useState("");
  const [risk, setRisk] = useState<RiskTier>("LOW");
  const [context, setContext] = useState<string[]>([]);
  const [advanced, setAdvanced] = useState(false);
  const [maxRuntime, setMaxRuntime] = useState("");
  const [maxRetries, setMaxRetries] = useState("2");
  const [maxTokens, setMaxTokens] = useState("");
  const [maxCost, setMaxCost] = useState("");
  const [picking, setPicking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [formError, setFormError] = useState<string | null>(null);
  const tasks = useResource(open ? `p:${project}:tasks:all` : null, () => api.tasks(project));
  const navigate = useNavigate();
  const toast = useToast();

  const candidates = useMemo(() => {
    const q = depQuery.trim().toLowerCase();
    return (tasks.data ?? [])
      .filter((t) => !["CANCELLED", "SUPERSEDED"].includes(t.state))
      .filter((t) => !q || `${t.ref} ${t.title}`.toLowerCase().includes(q))
      .slice(0, 30);
  }, [tasks.data, depQuery]);

  const reset = () => {
    setTitle("");
    setObjective("");
    setScope([]);
    setReadScope([]);
    setDeps([]);
    setRisk("LOW");
    setContext([]);
    setErrors({});
    setFormError(null);
  };

  const num = (v: string) => (v.trim() === "" ? undefined : Number(v));

  const submit = async () => {
    const e: Record<string, string> = {};
    if (!title.trim()) e.title = "Give the task a short title.";
    for (const [k, v] of Object.entries({ maxRuntime, maxRetries, maxTokens, maxCost })) {
      if (v.trim() && (Number.isNaN(Number(v)) || Number(v) < 0)) e[k] = "Enter a positive number.";
    }
    setErrors(e);
    if (Object.keys(e).length) return;
    setBusy(true);
    setFormError(null);
    const body: CreateTaskBody = {
      title: title.trim(),
      objective: objective.trim() || undefined,
      scope,
      read_scope: readScope,
      depends_on: deps,
      risk,
      context,
      max_runtime: num(maxRuntime),
      max_retries: num(maxRetries),
      max_tokens: num(maxTokens),
      max_cost: num(maxCost),
    };
    try {
      const detail = await api.createTask(project, body);
      invalidate(`p:${project}:`);
      toast.success(`${detail.task.ref} created`, detail.task.state === "BLOCKED" ? "Blocked until its dependencies complete." : "Ready to run.");
      reset();
      onClose();
      navigate(taskHref(project, detail.task.ref));
    } catch (err) {
      setFormError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Drawer
      open={open}
      onClose={() => !busy && onClose()}
      title="New task"
      description="A scoped piece of work an agent runs in its own worktree."
      width={600}
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button variant="primary" loading={busy} onClick={submit}>
            Create task
          </Button>
        </>
      }
    >
      <form
        className="stack-lg"
        onSubmit={(ev) => {
          ev.preventDefault();
          void submit();
        }}
      >
        {formError && <Banner tone="danger">{formError}</Banner>}

        <Field label="Title" htmlFor="task-title" error={errors.title}>
          <Input id="task-title" value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Add CSV export to the Reports page" autoFocus />
        </Field>

        <Field label="Objective" optional htmlFor="task-objective" help="What done looks like. The agent is judged by the project's checks, not by its own report.">
          <Textarea id="task-objective" value={objective} onChange={(e) => setObjective(e.target.value)} rows={4} placeholder="Users can download the current report as CSV, with the same column order as the table." />
        </Field>

        <Field
          label="Write scope"
          htmlFor="task-scope"
          help={
            scope.length
              ? "The agent may only write paths matching these globs. * stays inside a folder, ** crosses folders."
              : undefined
          }
        >
          <TagInput id="task-scope" value={scope} onChange={setScope} placeholder="src/reports/**  (Enter to add)" />
        </Field>
        {!scope.length && (
          <Banner tone="info" icon={Info}>
            With no write scope, the agent can read the repository but every write is refused.
          </Banner>
        )}

        <Field label="Read scope" optional htmlFor="task-read" help="Extra read-only globs. Reads are open by default unless strict reads is on.">
          <TagInput id="task-read" value={readScope} onChange={setReadScope} placeholder="docs/**" />
        </Field>

        <Field label="Risk" help={RISK_META[risk].hint + ". Risk can rise automatically from what the diff touches, never fall."}>
          <SegmentedTabs
            size="sm"
            value={risk}
            onChange={setRisk}
            options={[
              { value: "LOW", label: "Low" },
              { value: "MEDIUM", label: "Medium" },
              { value: "HIGH", label: "High" },
            ]}
          />
        </Field>

        <Field
          label="Context"
          optional
          help="Files and folders the agent should be handed. Attaching context does not grant a write."
          aside={
            <Button size="sm" variant="ghost" icon={FolderPlus} onClick={() => setPicking(true)}>
              Browse
            </Button>
          }
        >
          {context.length ? (
            <div className="row-wrap">
              {context.map((c) => (
                <Chip key={c} mono tone="plain" onRemove={() => setContext(context.filter((x) => x !== c))}>
                  {c}
                </Chip>
              ))}
            </div>
          ) : (
            <div className="muted field-empty">Nothing attached.</div>
          )}
        </Field>

        <Field label="Depends on" optional help="The task stays blocked until these complete.">
          <div className="dep-picker">
            <SearchInput value={depQuery} onChange={setDepQuery} placeholder="Search tasks" />
            <div className="dep-list">
              {candidates.length === 0 && <div className="muted field-empty">No tasks to depend on.</div>}
              {candidates.map((t) => (
                <Checkbox
                  key={t.id}
                  checked={deps.includes(t.ref)}
                  onChange={(v) => setDeps(v ? [...deps, t.ref] : deps.filter((d) => d !== t.ref))}
                  label={
                    <span className="row">
                      <span className="cell-ref">{t.ref}</span>
                      <span className="truncate">{t.title}</span>
                    </span>
                  }
                />
              ))}
            </div>
          </div>
        </Field>

        <div>
          <button type="button" className="disclosure" onClick={() => setAdvanced((a) => !a)} aria-expanded={advanced}>
            {advanced ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
            Budget and retries
          </button>
          {advanced && (
            <div className="form-grid disclosure-body">
              <Field label="Max runtime" optional help="Seconds of wall-clock per run." error={errors.maxRuntime}>
                <Input inputMode="numeric" value={maxRuntime} onChange={(e) => setMaxRuntime(e.target.value)} placeholder="Default" />
              </Field>
              <Field label="Max retries" error={errors.maxRetries} help="Also the flake-confirmation budget.">
                <Input inputMode="numeric" value={maxRetries} onChange={(e) => setMaxRetries(e.target.value)} />
              </Field>
              <Field label="Max tokens" optional error={errors.maxTokens}>
                <Input inputMode="numeric" value={maxTokens} onChange={(e) => setMaxTokens(e.target.value)} placeholder="Default" />
              </Field>
              <Field label="Max cost (USD)" optional error={errors.maxCost}>
                <Input inputMode="decimal" value={maxCost} onChange={(e) => setMaxCost(e.target.value)} placeholder="Default" />
              </Field>
            </div>
          )}
        </div>
        <button type="submit" hidden />
      </form>
      <PathPicker
        project={project}
        open={picking}
        onClose={() => setPicking(false)}
        already={context}
        onPick={(paths) => setContext([...context, ...paths.filter((p) => !context.includes(p))])}
      />
    </Drawer>
  );
}
