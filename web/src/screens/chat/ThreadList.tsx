import { useEffect, useMemo, useState } from "react";
import { NavLink, useNavigate } from "react-router-dom";
import { Archive, ArchiveRestore, MessageSquarePlus, MoreHorizontal, Pencil, Pin, PinOff, Trash2, MessagesSquare } from "lucide-react";
import { Button, IconButton } from "../../components/ui/Button";
import { SearchInput, SegmentedTabs, Field, Input } from "../../components/ui/Form";
import { Popover, MenuItem, MenuDivider } from "../../components/ui/Popover";
import { ConfirmDialog, Dialog } from "../../components/ui/Dialog";
import { EmptyState, ErrorState, Skeleton } from "../../components/ui/Feedback";
import { useToast } from "../../components/ui/Toast";
import { api } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import { relativeTime } from "../../lib/format";
import type { Thread } from "../../api/types";
import { ChatBotAnimation } from "../../components/ui/ChatBotAnimation";

export function ThreadList({
  project,
  activeRef,
  onNew,
  onNavigate,
  variant = "panel",
}: {
  project: string;
  activeRef?: string;
  onNew: () => void;
  onNavigate?: () => void;
  /** "sidebar": inside the app sidebar, which has its own New chat button. */
  variant?: "panel" | "sidebar";
}) {
  const inSidebar = variant === "sidebar";
  const [tab, setTab] = useState<"active" | "archived">("active");
  const [q, setQ] = useState("");
  const [renaming, setRenaming] = useState<Thread | null>(null);
  const [deleting, setDeleting] = useState<Thread | null>(null);
  const threads = useResource(`p:${project}:threads:${tab === "archived"}`, () => api.threads(project, tab === "archived"));
  const toast = useToast();
  const navigate = useNavigate();
  const base = `/p/${encodeURIComponent(project)}/chat`;

  const [editing, setEditing] = useState<string | null>(null);

  const groups = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const shown = (threads.data ?? [])
      // The server's archived listing includes live chats too; each tab shows only its own.
      .filter((t) => (tab === "archived" ? !!t.archived_at : !t.archived_at))
      .filter((t) => !needle || `${t.title} ${t.ref}`.toLowerCase().includes(needle))
      .sort((a, b) => b.updated_at.localeCompare(a.updated_at));
    return tab === "archived" ? [{ label: "", rows: shown }].filter((g) => g.rows.length) : groupThreads(shown);
  }, [threads.data, q, tab]);
  const empty = groups.length === 0;

  const pin = async (t: Thread, pinned: boolean) => {
    try {
      await api.updateThread(project, t.ref, { pinned });
      invalidate(`p:${project}:threads`);
    } catch (e) {
      toast.error("Couldn't update the chat", e);
    }
  };

  const rename = async (t: Thread, title: string) => {
    setEditing(null);
    const next = title.trim();
    if (!next || next === t.title) return;
    try {
      await api.updateThread(project, t.ref, { title: next });
      invalidate(`p:${project}:thread`);
    } catch (e) {
      toast.error("Couldn't rename", e);
    }
  };

  const archive = async (t: Thread, archived: boolean) => {
    try {
      await api.updateThread(project, t.ref, { archived });
      invalidate(`p:${project}:threads`);
      toast.success(archived ? "Chat archived" : "Chat restored");
      if (archived && t.ref === activeRef) navigate(`/p/${encodeURIComponent(project)}/home`);
    } catch (e) {
      toast.error("Couldn't update the chat", e);
    }
  };

  return (
    <div className={`threads${inSidebar ? " threads-in-sidebar" : ""}`}>
      <div className="threads-head">
        {!inSidebar && (
          <Button variant="secondary" icon={MessageSquarePlus} onClick={onNew} className="threads-new">
            New chat
          </Button>
        )}
        <SearchInput value={q} onChange={setQ} placeholder="Search chats" />
        <SegmentedTabs
          size="sm"
          value={tab}
          onChange={setTab}
          options={[
            { value: "active", label: "Active" },
            { value: "archived", label: "Archived" },
          ]}
        />
      </div>
      <div className="threads-list">
        {threads.error ? (
          <ErrorState error={threads.error} onRetry={threads.reload} compact />
        ) : !threads.data ? (
          Array.from({ length: 5 }).map((_, i) => (
            <div className="thread-skel" key={i}>
              <Skeleton w="75%" />
              <Skeleton w="35%" h={11} />
            </div>
          ))
        ) : empty ? (
          <EmptyState icon={MessagesSquare} title={q ? "No chats match" : tab === "archived" ? "Nothing archived" : "No chats yet"} compact>
            {tab === "active" && !q ? "A chat keeps its history when you switch models." : undefined}
          </EmptyState>
        ) : (
          groups.map((g) => (
            <div key={g.label || "all"} className="thread-group">
              {g.label && <div className="thread-group-label">{g.label}</div>}
              {g.rows.map((t) => (
                <div className="thread-row" key={t.id}>
                  {editing === t.ref ? (
                    <div className="thread-link thread-editing">
                      <input
                        className="thread-rename"
                        defaultValue={t.title}
                        autoFocus
                        aria-label="Chat title"
                        onFocus={(e) => e.currentTarget.select()}
                        onBlur={(e) => rename(t, e.currentTarget.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") e.currentTarget.blur();
                          if (e.key === "Escape") setEditing(null);
                        }}
                      />
                    </div>
                  ) : (
                    <NavLink
                      to={`${base}/${encodeURIComponent(t.ref)}`}
                      className={({ isActive }) => `thread-link${isActive ? " is-active" : ""}`}
                      onClick={onNavigate}
                      onDoubleClick={(e) => {
                        e.preventDefault();
                        setEditing(t.ref);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === "F2") setEditing(t.ref);
                      }}
                    >
                      <span className="thread-title truncate">
                        {t.pinned_at && <Pin size={11} aria-label="Pinned" className="thread-pin" />}
                        {t.title || "Untitled chat"}
                      </span>
                      <span className="thread-sub">
                        {relativeTime(t.updated_at)}
                        {t.usage && t.usage.turns > 0 ? ` · ${t.usage.turns} ${t.usage.turns === 1 ? "turn" : "turns"}` : ""}
                      </span>
                    </NavLink>
                  )}
                  <Popover align="end" width={200} trigger={<IconButton icon={MoreHorizontal} label={`Actions for ${t.title || t.ref}`} size="sm" className="thread-menu" />}>
                    {!t.archived_at && (
                      <MenuItem icon={t.pinned_at ? PinOff : Pin} onSelect={() => pin(t, !t.pinned_at)}>
                        {t.pinned_at ? "Unpin" : "Pin"}
                      </MenuItem>
                    )}
                    <MenuItem icon={Pencil} onSelect={() => setEditing(t.ref)}>Rename</MenuItem>
                    {t.archived_at ? (
                      <MenuItem icon={ArchiveRestore} onSelect={() => archive(t, false)}>Restore</MenuItem>
                    ) : (
                      <MenuItem icon={Archive} onSelect={() => archive(t, true)}>Archive</MenuItem>
                    )}
                    <MenuDivider />
                    <MenuItem icon={Trash2} danger onSelect={() => setDeleting(t)}>Delete</MenuItem>
                  </Popover>
                </div>
              ))}
            </div>
          ))
        )}
      </div>
      {!inSidebar && (
        <div className="threads-footer">
          <ChatBotAnimation />
        </div>
      )}
      <RenameDialog project={project} thread={renaming} onClose={() => setRenaming(null)} />
      <ConfirmDialog
        open={!!deleting}
        onClose={() => setDeleting(null)}
        danger
        title="Delete this chat?"
        confirmLabel="Delete chat"
        onConfirm={async () => {
          if (!deleting) return;
          try {
            await api.deleteThread(project, deleting.ref);
            // Leave the deleted chat first. Going to the chat index would redirect
            // to the newest chat in the still-cached list - possibly this one.
            if (deleting.ref === activeRef) navigate(`/p/${encodeURIComponent(project)}/home`);
            invalidate(`p:${project}:threads`);
            toast.success("Chat deleted");
          } catch (e) {
            toast.error("Couldn't delete the chat", e);
          }
        }}
      >
        “{deleting?.title || "Untitled chat"}” and all its messages are removed. Archive it instead if you might need it again.
      </ConfirmDialog>
    </div>
  );
}

/** Pinned first, then by how recently each chat was used. Input is already newest-first. */
function groupThreads(rows: Thread[]): { label: string; rows: Thread[] }[] {
  const startOfDay = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const today = startOfDay(new Date());
  const DAY = 86400000;
  const order = ["Pinned", "Today", "Yesterday", "Previous 7 days", "Older"];
  const buckets = new Map<string, Thread[]>();
  for (const t of rows) {
    const day = startOfDay(new Date(t.updated_at));
    const label = t.pinned_at
      ? "Pinned"
      : day >= today
        ? "Today"
        : day >= today - DAY
          ? "Yesterday"
          : day >= today - 7 * DAY
            ? "Previous 7 days"
            : "Older";
    buckets.set(label, [...(buckets.get(label) ?? []), t]);
  }
  return order.filter((l) => buckets.has(l)).map((label) => ({ label, rows: buckets.get(label)! }));
}

function RenameDialog({ project, thread, onClose }: { project: string; thread: Thread | null; onClose: () => void }) {
  const [title, setTitle] = useState("");
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const open = !!thread;
  useEffect(() => setTitle(thread?.title ?? ""), [thread]);
  return (
    <Dialog
      open={open}
      onClose={onClose}
      title="Rename chat"
      width={440}
      footer={
        <>
          <Button variant="ghost" onClick={onClose}>Cancel</Button>
          <Button
            variant="primary"
            loading={busy}
            onClick={async () => {
              if (!thread) return;
              setBusy(true);
              try {
                await api.updateThread(project, thread.ref, { title: title.trim() });
                invalidate(`p:${project}:thread`);
                onClose();
              } catch (e) {
                toast.error("Couldn't rename", e);
              } finally {
                setBusy(false);
              }
            }}
          >
            Save
          </Button>
        </>
      }
    >
      <Field label="Title">
        <Input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Untitled chat" autoFocus />
      </Field>
    </Dialog>
  );
}
