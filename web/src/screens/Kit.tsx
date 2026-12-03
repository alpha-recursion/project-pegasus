import { useState } from "react";
import { Bot, CheckCircle2, CircleDot, ListChecks, Play, Plus, Settings, Trash2, Zap, Inbox, Moon } from "lucide-react";
import { Button, IconButton } from "../components/ui/Button";
import { Chip, RiskBadge, StateBadge, Kbd } from "../components/ui/Badge";
import { Banner, EmptyState, ErrorState, Meter, SkeletonRows, Spinner } from "../components/ui/Feedback";
import { Card, PageHeader, Section, StatCard, KeyValues } from "../components/ui/Layout";
import { Checkbox, Field, Input, SearchInput, SegmentedTabs, Select, Tabs, TagInput, Textarea, Toggle } from "../components/ui/Form";
import { CodeBlock } from "../components/ui/CodeBlock";
import { DiffView } from "../components/ui/DiffView";
import { Markdown } from "../components/ui/Markdown";
import { DataTable } from "../components/ui/DataTable";
import { Popover, MenuItem, MenuDivider } from "../components/ui/Popover";
import { ConfirmDialog } from "../components/ui/Dialog";
import { useToast } from "../components/ui/Toast";
import { Page } from "../components/ui/Page";
import { STATE_META } from "../lib/states";
import type { AdoptFile, AdoptPreview, TaskState } from "../api/types";
import { Consequences, FileGroup } from "./chat/AdoptDrawer";
import { ApiError } from "../api/client";
import { useTheme } from "../shell/layout";

const DIFF = `diff --git a/src/reports.py b/src/reports.py
index 1111111..2222222 100644
--- a/src/reports.py
+++ b/src/reports.py
@@ -1,2 +1,6 @@
-def total(rows):
-    return sum(r['amount'] for r in rows)
+from decimal import Decimal
+
+def total(rows):
+    return sum(Decimal(str(r['amount'])) for r in rows)
+
`;

const ADOPT_FILES: AdoptFile[] = [
  { path: "src/reports/export.py", change: "A", orig_path: null, insertions: 42, deletions: 0, untracked: true, in_scope: true, fingerprint: "1:1", refused: null },
  { path: "src/reports/api.py", change: "M", orig_path: null, insertions: 6, deletions: 2, untracked: false, in_scope: true, fingerprint: "1:2", refused: null },
  { path: "docs/reports.md", change: "R", orig_path: "docs/old-reports.md", insertions: 0, deletions: 0, untracked: false, in_scope: false, fingerprint: "1:3", refused: null },
  { path: ".env", change: "M", orig_path: null, insertions: 1, deletions: 1, untracked: false, in_scope: false, fingerprint: "1:4", refused: "a protected path - secrets and git's own files are never adopted" },
];

const ADOPT_PREVIEW: AdoptPreview = {
  available: true, reason: "", head: "a1b2c3d4e5f6", branch: "feature/export", default_branch: "main",
  files: ADOPT_FILES, selected: ["src/reports/export.py", "src/reports/api.py", "docs/reports.md"],
  write_scope: ["src/reports/**"], widened: ["docs/old-reports.md", "docs/reports.md"],
  riders: [{ sha: "f00dfeed", short_sha: "f00dfee", subject: "feature: groundwork for exports" }], riders_total: 1,
  risk: { tier: "MEDIUM", declared: "MEDIUM", reasons: [], requires_human: true },
  needs_approval: true,
  approval_reasons: [
    "scope widened beyond this conversation's grants: docs/old-reports.md, docs/reports.md",
    "your branch has 1 commit(s) not on main; merging would bring them too",
  ],
  no_checks: false, baseline: "fallback", baseline_commit: "0badc0de1234", open_tasks: [{ ref: "T-012", title: "Land totals fix", state: "VERIFYING" }], max_files: 200,
};

/** The adopt drawer's two halves, fed from fixtures: the drawer itself fetches. */
function KitAdopt() {
  const [selected, setSelected] = useState(new Set(ADOPT_PREVIEW.selected));
  const inside = ADOPT_FILES.filter((f) => !f.refused && f.in_scope);
  const outside = ADOPT_FILES.filter((f) => !f.refused && !f.in_scope);
  const refused = ADOPT_FILES.filter((f) => f.refused);
  return (
    <div className="card-grid">
      <Card>
        <div className="stack">
          <FileGroup title="Inside this conversation's grants" note="What the conversation was allowed to write." files={inside} selected={selected} onChange={setSelected} />
          <FileGroup title="Outside the grants" note="Selecting one widens the task's scope to that exact file." files={outside} selected={selected} onChange={setSelected} />
          <FileGroup title="Can't be adopted" files={refused} selected={selected} onChange={setSelected} />
        </div>
      </Card>
      <Card>
        <div className="stack">
          <Consequences preview={ADOPT_PREVIEW} repricing={false} count={selected.size} project="demo" />
          <Consequences
            preview={{ ...ADOPT_PREVIEW, needs_approval: false, approval_reasons: [], riders: [], riders_total: 0, widened: [], risk: { tier: "LOW", declared: "LOW", reasons: [], requires_human: false }, baseline: "exact", open_tasks: [], no_checks: true }}
            repricing
            count={2}
            project="demo"
          />
        </div>
      </Card>
    </div>
  );
}

/** Every component in one place, for visual QA in both themes. */
export default function Kit() {
  const [tab, setTab] = useState<"all" | "mine">("all");
  const [t2, setT2] = useState<"a" | "b">("a");
  const [on, setOn] = useState(true);
  const [check, setCheck] = useState(true);
  const [tags, setTags] = useState(["src/**", "tests/*.py"]);
  const [q, setQ] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [, toggleTheme] = useTheme();
  const toast = useToast();

  return (
    <div style={{ minHeight: "100vh", background: "var(--bg)" }}>
      <Page>
        <PageHeader
          icon={Zap}
          title="Component kit"
          description="Every building block, in the current theme."
          actions={<Button icon={Moon} onClick={toggleTheme}>Toggle theme</Button>}
        />

        <Section title="Buttons" icon={CircleDot}>
          <div className="row-wrap">
            <Button variant="primary" icon={Play}>Run task</Button>
            <Button icon={Plus}>Secondary</Button>
            <Button variant="ghost">Ghost</Button>
            <Button variant="soft">Soft</Button>
            <Button variant="danger" icon={Trash2}>Delete</Button>
            <Button variant="primary" loading>Saving</Button>
            <Button disabled>Disabled</Button>
            <Button size="sm">Small</Button>
            <IconButton icon={Settings} label="Settings" />
            <IconButton icon={Bot} label="Active" active />
            <Popover trigger={<Button>Menu</Button>}>
              <MenuItem icon={Play}>Run</MenuItem>
              <MenuItem icon={Settings} checked>Checked</MenuItem>
              <MenuDivider />
              <MenuItem icon={Trash2} danger>Delete</MenuItem>
            </Popover>
            <Button onClick={() => setConfirm(true)}>Confirm dialog</Button>
            <Button onClick={() => toast.success("Task started", "T-008 is running on claude")}>Toast</Button>
            <Button onClick={() => toast.error("Couldn't pause", new ApiError(409, "T-002 is COMPLETED; it cannot be paused from there"))}>Error toast</Button>
            <Kbd>Ctrl K</Kbd>
          </div>
        </Section>

        <Section title="States and risk" icon={ListChecks}>
          <div className="row-wrap">
            {(Object.keys(STATE_META) as TaskState[]).map((s) => (
              <StateBadge key={s} state={s} />
            ))}
            <StateBadge state="RUNNING" stop="pause" />
          </div>
          <div className="row-wrap" style={{ marginTop: 12 }}>
            <RiskBadge risk="LOW" />
            <RiskBadge risk="MEDIUM" />
            <RiskBadge risk="HIGH" />
            <Chip>Chat</Chip>
            <Chip>Tool Calling</Chip>
            <Chip tone="plain" mono>src/**</Chip>
            <Chip tone="success" icon={CheckCircle2}>passed</Chip>
            <Chip tone="danger">out of scope</Chip>
            <Chip tone="accent" onRemove={() => {}}>removable</Chip>
          </div>
        </Section>

        <Section title="Stats and cards">
          <div className="stat-grid">
            <StatCard label="Active tasks" value="3" sub="2 running · 1 verifying" icon={Play} tone="accent" />
            <StatCard label="Needs attention" value="4" icon={Inbox} tone="danger" />
            <StatCard label="Completed" value="12" sub="of 19 total" icon={CheckCircle2} tone="success" />
            <StatCard label="Spend today" value="$4.18" sub="of $25.00" />
          </div>
          <div className="card-grid" style={{ marginTop: 16 }}>
            <Card title="Card with title" icon={Bot}>
              <KeyValues items={[["Adapter", "claude_code"], ["Account", "anthropic/default"], ["Runs", "14"]]} />
            </Card>
            <Card interactive onClick={() => {}}>
              <div className="card-title">Interactive card</div>
              <p className="muted">Hover lifts it with a soft, offset shadow.</p>
              <div style={{ marginTop: 12 }}>
                <Meter value={62} max={100} label="usage" />
              </div>
            </Card>
            <Card>
              <Meter value={null} max={null} label="unknown" />
              <p className="muted" style={{ marginTop: 8 }}>Not measured (striped)</p>
              <div style={{ marginTop: 12 }}><Meter value={95} max={100} /></div>
            </Card>
          </div>
        </Section>

        <Section title="Banners">
          <div className="stack">
            <Banner tone="warn" action={<Button variant="primary" size="sm">Register an agent</Button>}>
              No coding agents are registered, so tasks can't run yet.
            </Banner>
            <Banner tone="danger"><strong>Scheduling is halted.</strong> 5 consecutive failures.</Banner>
            <Banner tone="info">Live updates paused. Reconnecting…</Banner>
          </div>
        </Section>

        <Section title="Forms">
          <div className="form-grid">
            <Field label="Title" help="What the task should achieve, in one line.">
              <Input placeholder="Add CSV export" />
            </Field>
            <Field label="Risk" optional>
              <Select defaultValue="LOW">
                <option>LOW</option>
                <option>MEDIUM</option>
              </Select>
            </Field>
            <Field label="Write scope" error="At least one glob is required.">
              <TagInput value={tags} onChange={setTags} placeholder="src/**" />
            </Field>
            <Field label="Objective">
              <Textarea placeholder="Describe the outcome" />
            </Field>
            <div className="stack">
              <Toggle checked={on} onChange={setOn} label="Strict reads" description="Also limit what agents may read." />
              <Checkbox checked={check} onChange={setCheck} label="Serverless" description="Only in Default Project" count={4} />
              <SearchInput value={q} onChange={setQ} placeholder="Search models" />
            </div>
            <div className="stack">
              <SegmentedTabs value={tab} onChange={setTab} options={[{ value: "all", label: "All models" }, { value: "mine", label: "My models", count: 3 }]} />
              <Tabs value={t2} onChange={setT2} options={[{ value: "a", label: "Overview" }, { value: "b", label: "Verification", count: 2, tone: "danger" }]} />
            </div>
          </div>
        </Section>

        <Section title="Code">
          <CodeBlock
            tabs={[
              { label: "CLI", language: "bash", code: "pegasus task create \"Fix Reports page\" --scope 'src/reports/**'\npegasus run T-001 --agent claude" },
              { label: "curl", language: "bash", code: "curl -X POST http://127.0.0.1:8787/api/projects/demo/tasks \\\n  -H 'Content-Type: application/json' \\\n  -d '{\"title\": \"Fix Reports page\"}'" },
            ]}
            title="Quick start"
          />
          <div style={{ height: 12 }} />
          <CodeBlock language="python" lineNumbers code={"from decimal import Decimal\n\ndef total(rows):\n    # money never touches float\n    return sum(Decimal(str(r['amount'])) for r in rows)\n"} />
        </Section>

        <Section title="Diff">
          <DiffView
            diff={{
              available: true, reason: null, base: "abc", head: "def", text: DIFF, path: null,
              insertions: 4, deletions: 2,
              files: [{ path: "src/reports.py", change: "M", insertions: 4, deletions: 2, in_scope: true }, { path: "src/app.py", change: "M", insertions: 1, deletions: 0, in_scope: false }],
            }}
          />
        </Section>

        <Section title="Turn changes into a task">
          <KitAdopt />
        </Section>

        <Section title="Markdown">
          <Card>
            <Markdown text={"`total()` sums floats, so error accumulates.\n\n```python\nreturn sum(r['amount'] for r in rows)\n```\n\n| Month | Float | Decimal |\n|---|---|---|\n| March | 1204.1899 | 1204.19 |\n\n- one\n- two"} />
          </Card>
        </Section>

        <Section title="Table">
          <DataTable
            rows={[
              { ref: "T-001", title: "Add CSV export", state: "RUNNING" as TaskState, agent: "claude" },
              { ref: "T-004", title: "Add pagination to the audit log", state: "TEST_FAILURE" as TaskState, agent: "—" },
            ]}
            rowKey={(r) => r.ref}
            onRowClick={() => {}}
            columns={[
              { key: "t", header: "Task", primary: true, render: (r) => <><div className="cell-title">{r.title}</div><div className="cell-ref">{r.ref}</div></> },
              { key: "s", header: "State", render: (r) => <StateBadge state={r.state} /> },
              { key: "a", header: "Agent", hideBelow: "md", render: (r) => r.agent },
            ]}
          />
        </Section>

        <Section title="Loading, empty, error">
          <div className="card-grid">
            <Card padded={false}><SkeletonRows rows={3} cols={3} /></Card>
            <Card><EmptyState icon={Inbox} title="Nothing needs you" compact action={<Button size="sm">Go to tasks</Button>}>Reviews and escalations show up here.</EmptyState></Card>
            <Card><ErrorState error={new ApiError(0, "Can't reach the Pegasus backend.")} onRetry={() => {}} compact /></Card>
            <Card><div className="row"><Spinner /> Loading…</div></Card>
          </div>
        </Section>
      </Page>
      <ConfirmDialog open={confirm} onClose={() => setConfirm(false)} onConfirm={() => new Promise((r) => setTimeout(r, 600))} title="Cancel T-001?" confirmLabel="Cancel task" danger>
        The run stops, in-scope work is committed and a checkpoint is saved.
      </ConfirmDialog>
    </div>
  );
}
