import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ChevronDown, ChevronRight, GitBranch, RotateCw, ShieldCheck, ShieldAlert } from "lucide-react";
import { Drawer } from "../../components/ui/Dialog";
import { Button } from "../../components/ui/Button";
import { Checkbox, Field, Input, SearchInput, Textarea } from "../../components/ui/Form";
import { Chip, RiskBadge } from "../../components/ui/Badge";
import { Banner, ErrorState, Skeleton, Spinner, errorText } from "../../components/ui/Feedback";
import { taskHref } from "../../components/domain/TaskBits";
import { useToast } from "../../components/ui/Toast";
import { ApiError, api } from "../../api/client";
import { invalidate } from "../../api/resource";
import { STATE_META, type Tone } from "../../lib/states";
import type { AdoptFile, AdoptPreview } from "../../api/types";

/*
 * Turning a conversation's working-tree changes into a task.
 *
 * Everything this drawer *says* about the outcome - the risk tier, whether the
 * task will wait for approval and why, the commits that would ride along - comes
 * from the backend's preview, re-asked on every change of selection. The drawer
 * computes none of it: a second copy of the review gate's rules in the browser
 * is exactly the copy that drifts (the "never predict a state" rule).
 */

const CHANGE_META: Record<string, { word: string; tone: Tone }> = {
  A: { word: "added", tone: "success" },
  M: { word: "modified", tone: "info" },
  D: { word: "deleted", tone: "danger" },
  R: { word: "renamed", tone: "violet" },
  C: { word: "copied", tone: "violet" },
  T: { word: "type changed", tone: "info" },
  U: { word: "conflicted", tone: "danger" },
};

/** Groups this long start collapsed; past this many files a filter appears. */
const COLLAPSE_AFTER = 20;
const FILTER_AFTER = 50;

function middle(path: string, max = 64): string {
  if (path.length <= max) return path;
  const keep = max - 1;
  return `${path.slice(0, Math.ceil(keep * 0.35))}…${path.slice(path.length - Math.floor(keep * 0.65))}`;
}

export function AdoptDrawer({
  project,
  threadRef,
  defaultTitle,
  open,
  onClose,
}: {
  project: string;
  threadRef: string;
  defaultTitle: string;
  open: boolean;
  onClose: () => void;
}) {
  const [preview, setPreview] = useState<AdoptPreview | null>(null);
  const [previewError, setPreviewError] = useState<unknown>(null);
  const [repricing, setRepricing] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [title, setTitle] = useState(defaultTitle);
  const [titleTouched, setTitleTouched] = useState(false);
  const [objective, setObjective] = useState("");
  const [filter, setFilter] = useState("");
  const [busy, setBusy] = useState(false);
  const [formError, setFormError] = useState<ApiError | Error | null>(null);
  const request = useRef(0);
  const userChanged = useRef(false);
  const toast = useToast();

  const loadDefault = async () => {
    const id = ++request.current;
    setPreviewError(null);
    setFormError(null);
    try {
      const shown = await api.adoptPreview(project, threadRef);
      if (id !== request.current) return;
      userChanged.current = false;
      setPreview(shown);
      setSelected(new Set(shown.selected));
    } catch (e) {
      if (id === request.current) setPreviewError(e);
    }
  };

  // A fresh look every time the drawer opens: the working tree moves under it.
  useEffect(() => {
    if (!open) return;
    setPreview(null);
    setTitle(defaultTitle);
    setTitleTouched(false);
    setObjective("");
    setFilter("");
    void loadDefault();
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  // Re-ask the backend what the *current* selection means, debounced.
  useEffect(() => {
    if (!open || !preview || !userChanged.current) return;
    const id = ++request.current;
    setRepricing(true);
    const timer = window.setTimeout(async () => {
      try {
        const shown = await api.adoptPreview(project, threadRef, [...selected]);
        if (id !== request.current) return;
        setPreview(shown);
        // The server keeps only what is still adoptable; follow it if a file vanished.
        if (shown.selected.length !== selected.size) setSelected(new Set(shown.selected));
      } catch (e) {
        if (id === request.current) setPreviewError(e);
      } finally {
        if (id === request.current) setRepricing(false);
      }
    }, 250);
    return () => window.clearTimeout(timer);
  }, [selected]); // eslint-disable-line react-hooks/exhaustive-deps

  const change = (next: Set<string>) => {
    userChanged.current = true;
    setSelected(next);
  };

  const files = preview?.files ?? [];
  const groups = useMemo(() => {
    const q = filter.trim().toLowerCase();
    const shown = q ? files.filter((f) => f.path.toLowerCase().includes(q)) : files;
    return {
      inside: shown.filter((f) => !f.refused && f.in_scope),
      outside: shown.filter((f) => !f.refused && !f.in_scope),
      refused: shown.filter((f) => f.refused),
    };
  }, [files, filter]);

  const count = selected.size;
  const needsApproval = preview?.needs_approval ?? false;
  // Shown only once the person has edited the title or tried to submit - never
  // on a bare blur. A blur-time error inserted above the file list moved every
  // row under the pointer between mousedown and mouseup, so the first click on
  // a file toggled nothing (caught in the browser, not by the type checker).
  const titleError = titleTouched && !title.trim() ? "Give the task a short title." : undefined;
  const canSubmit = !!preview?.available && count > 0 && !!title.trim() && !busy;

  const submit = async () => {
    setTitleTouched(true);
    if (!preview || !canSubmit) return;
    setBusy(true);
    setFormError(null);
    try {
      const picks = preview.files
        .filter((f) => selected.has(f.path))
        .map((f) => ({ path: f.path, fingerprint: f.fingerprint }));
      const result = await api.adopt(project, threadRef, {
        title: title.trim(),
        objective: objective.trim() || undefined,
        head: preview.head,
        paths: picks,
      });
      invalidate(`p:${project}:`);
      if (result.settle.started) {
        toast.success(`${result.ref} created — running its checks`, "Your working tree was not changed. Follow it from this chat's task list.");
      } else {
        toast.error(`${result.ref} created, but its checks didn't start`, `${result.settle.reason}. Open the task and choose Re-run checks.`);
      }
      onClose();
    } catch (e) {
      setFormError(e instanceof Error ? e : new Error(errorText(e)));
    } finally {
      setBusy(false);
    }
  };

  const duplicateOf = formError instanceof ApiError ? (formError.extra.task_ref as string | undefined) : undefined;
  const stale = formError ? /reload|moved since/i.test(formError.message) : false;

  return (
    <Drawer
      open={open}
      onClose={() => !busy && onClose()}
      title="Turn changes into a task"
      description="Copies the selected files into an isolated task worktree, then runs the project's checks, review and integration. Your working tree is not changed."
      width={640}
      footer={
        <>
          <span className="adopt-foot-note muted">
            {count > 0 ? `${count} file${count === 1 ? "" : "s"} selected` : "Nothing selected"}
          </span>
          <Button variant="ghost" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button variant="primary" loading={busy} disabled={!canSubmit} onClick={submit}>
            {needsApproval ? "Create task · needs your approval" : `Create task · ${count} file${count === 1 ? "" : "s"}`}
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
        {formError && (
          <Banner
            tone="danger"
            action={
              duplicateOf ? (
                <Link className="btn btn-secondary btn-sm" to={taskHref(project, duplicateOf)} onClick={onClose}>
                  Open {duplicateOf}
                </Link>
              ) : stale ? (
                <Button size="sm" icon={RotateCw} onClick={() => void loadDefault()}>
                  Reload changes
                </Button>
              ) : undefined
            }
          >
            {formError.message}
          </Banner>
        )}

        <Field
          label="Title"
          htmlFor="adopt-title"
          error={titleError}
          help="Shown in the task list and in the commit that carries these changes."
        >
          <Input
            id="adopt-title"
            data-autofocus
            value={title}
            onChange={(e) => {
              setTitle(e.target.value);
              setTitleTouched(true);
            }}
            placeholder="What these changes do"
          />
        </Field>

        <Field
          label="Objective"
          optional
          htmlFor="adopt-objective"
          help="Shown to an agent if this task later needs fixing. Left empty, it says the change must pass its checks without being widened."
        >
          <Textarea id="adopt-objective" rows={3} value={objective} onChange={(e) => setObjective(e.target.value)} />
        </Field>

        {previewError && !preview ? (
          <ErrorState error={previewError} onRetry={() => void loadDefault()} compact />
        ) : !preview ? (
          <div className="stack" aria-busy="true">
            <Skeleton w="40%" />
            <Skeleton />
            <Skeleton />
            <Skeleton w="70%" />
          </div>
        ) : !preview.available ? (
          <Banner tone="info">{preview.reason}</Banner>
        ) : (
          <>
            <section className="stack" aria-labelledby="adopt-files-title">
              <div className="row">
                <h3 id="adopt-files-title" className="mini-title grow">Files</h3>
                {preview.branch && (
                  <span className="muted adopt-branch">
                    <GitBranch size={14} aria-hidden /> branches from {preview.branch}
                  </span>
                )}
              </div>
              {files.length > FILTER_AFTER && <SearchInput value={filter} onChange={setFilter} placeholder="Filter files" />}
              <FileGroup
                title="Inside this conversation's grants"
                note="What the conversation was allowed to write."
                files={groups.inside}
                selected={selected}
                onChange={change}
              />
              <FileGroup
                title="Outside the grants"
                note="Selecting one widens the task's scope to that exact file, and the task will wait for your approval before it merges."
                files={groups.outside}
                selected={selected}
                onChange={change}
              />
              <FileGroup title="Can't be adopted" files={groups.refused} selected={selected} onChange={change} />
            </section>

            <Consequences preview={preview} repricing={repricing} count={count} project={project} />
          </>
        )}
        <button type="submit" hidden />
      </form>
    </Drawer>
  );
}

export function FileGroup({
  title,
  note,
  files,
  selected,
  onChange,
}: {
  title: string;
  note?: string;
  files: AdoptFile[];
  selected: Set<string>;
  onChange: (next: Set<string>) => void;
}) {
  const [open, setOpen] = useState(files.length <= COLLAPSE_AFTER);
  if (!files.length) return null;
  const selectable = files.filter((f) => !f.refused);
  const chosen = selectable.filter((f) => selected.has(f.path)).length;
  const all = selectable.length > 0 && chosen === selectable.length;
  const toggleAll = (v: boolean) => {
    const next = new Set(selected);
    for (const f of selectable) (v ? next.add(f.path) : next.delete(f.path));
    onChange(next);
  };
  return (
    <div className="adopt-group">
      <div className="adopt-group-head">
        {selectable.length > 0 ? (
          <Checkbox
            checked={all}
            indeterminate={chosen > 0 && !all}
            onChange={toggleAll}
            ariaLabel={`Select all: ${title}`}
            label={<span className="adopt-group-title">{title}</span>}
            description={note}
          />
        ) : (
          <div className="adopt-group-static">
            <span className="adopt-group-title">{title}</span>
            {note && <span className="checkbox-desc">{note}</span>}
          </div>
        )}
        <span className="adopt-group-count tabular muted">
          {selectable.length ? `${chosen} of ${selectable.length} selected` : `${files.length}`}
        </span>
        <button type="button" className="disclosure adopt-group-toggle" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
          {open ? <ChevronDown size={16} aria-hidden /> : <ChevronRight size={16} aria-hidden />}
          <span className="sr-only">{open ? `Hide ${title}` : `Show ${title}`}</span>
        </button>
      </div>
      {open && (
        <div className="adopt-files">
          {files.map((f) => (
            <FileRow
              key={f.path}
              file={f}
              checked={selected.has(f.path)}
              onChange={(v) => {
                const next = new Set(selected);
                if (v) next.add(f.path);
                else next.delete(f.path);
                onChange(next);
              }}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function FileRow({ file, checked, onChange }: { file: AdoptFile; checked: boolean; onChange: (v: boolean) => void }) {
  const meta = CHANGE_META[file.change] ?? { word: file.change, tone: "neutral" as Tone };
  return (
    <Checkbox
      className="adopt-file"
      checked={checked && !file.refused}
      disabled={!!file.refused}
      onChange={onChange}
      label={
        <span className="adopt-file-line">
          <Chip tone={meta.tone}>
            <span aria-hidden>{file.change}</span>
            <span className="sr-only">{meta.word}</span>
          </Chip>
          <span className="adopt-file-path mono" title={file.orig_path ? `${file.orig_path} → ${file.path}` : file.path}>
            {file.orig_path ? `${middle(file.orig_path, 28)} → ${middle(file.path, 32)}` : middle(file.path)}
          </span>
          {(file.insertions > 0 || file.deletions > 0) && (
            <span className="diff-stat tabular adopt-file-counts">
              {file.insertions > 0 && <span className="diff-plus">+{file.insertions}</span>}
              {file.deletions > 0 && <span className="diff-minus">−{file.deletions}</span>}
            </span>
          )}
        </span>
      }
      description={file.refused ? `Can't be adopted: ${file.refused}` : undefined}
    />
  );
}

/** What the selection commits the task to - every word of it from the backend. */
export function Consequences({
  preview,
  repricing,
  count,
  project,
}: {
  preview: AdoptPreview;
  repricing: boolean;
  count: number;
  project: string;
}) {
  const [showRiders, setShowRiders] = useState(false);
  const notes: string[] = [];
  if (preview.no_checks) notes.push("No checks are configured, so this task will stop at \"No checks configured\" until you add some in Settings and re-run them.");
  if (preview.baseline === "none") notes.push("No baseline is recorded, so the checks are judged against all-green: a check that was already failing will fail this task.");
  if (preview.baseline === "fallback" && preview.baseline_commit) notes.push(`Judged against the baseline recorded at ${preview.baseline_commit.slice(0, 12)}, not at your HEAD.`);
  notes.push("A working-tree diff can't say which edits were the model's: your own uncommitted edits in these files are included.");

  return (
    <section className="adopt-consequences" aria-labelledby="adopt-outcome-title" aria-live="polite" aria-busy={repricing}>
      <div className="row">
        <h3 id="adopt-outcome-title" className="mini-title grow">What happens next</h3>
        {repricing && <Spinner size={14} />}
        <RiskBadge risk={preview.risk.tier} />
      </div>
      {count === 0 ? (
        <p className="muted">Select at least one file to see what this task would do.</p>
      ) : preview.needs_approval ? (
        <div className="adopt-outcome is-review">
          <ShieldAlert size={18} aria-hidden />
          <div className="grow">
            <div className="adopt-outcome-title">Waits for your approval before it merges</div>
            <ul className="adopt-reasons">
              {preview.approval_reasons.map((r) => <li key={r}>{r}</li>)}
            </ul>
          </div>
        </div>
      ) : (
        <div className="adopt-outcome is-auto">
          <ShieldCheck size={18} aria-hidden />
          <div className="adopt-outcome-title">Merges into the integration branch automatically once its checks pass</div>
        </div>
      )}

      {preview.riders_total > 0 && count > 0 && (
        <div>
          <button type="button" className="disclosure" aria-expanded={showRiders} onClick={() => setShowRiders((s) => !s)}>
            {showRiders ? <ChevronDown size={16} aria-hidden /> : <ChevronRight size={16} aria-hidden />}
            {preview.riders_total} commit{preview.riders_total === 1 ? "" : "s"} on {preview.branch ?? "your branch"} that{" "}
            {preview.riders_total === 1 ? "isn't" : "aren't"} on {preview.default_branch}
          </button>
          {showRiders && (
            <ul className="adopt-riders disclosure-body">
              {preview.riders.map((c) => (
                <li key={c.sha}>
                  <span className="mono muted">{c.short_sha}</span> {c.subject}
                </li>
              ))}
              {preview.riders_total > preview.riders.length && (
                <li className="muted">and {preview.riders_total - preview.riders.length} more</li>
              )}
            </ul>
          )}
        </div>
      )}

      {preview.open_tasks.length > 0 && (
        <p className="muted adopt-open">
          Still open from this conversation:{" "}
          {preview.open_tasks.map((t, i) => (
            <span key={t.ref}>
              {i > 0 && ", "}
              <Link to={taskHref(project, t.ref)}>{t.ref}</Link> ({STATE_META[t.state]?.label ?? t.state})
            </span>
          ))}
        </p>
      )}

      <ul className="adopt-notes">
        {notes.map((n) => <li key={n}>{n}</li>)}
      </ul>
    </section>
  );
}
