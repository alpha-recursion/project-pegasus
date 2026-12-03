import { useState } from "react";
import { ArchiveRestore, Trash2 } from "lucide-react";
import { Card } from "../../components/ui/Layout";
import { Button } from "../../components/ui/Button";
import { ConfirmDialog } from "../../components/ui/Dialog";
import { Chip } from "../../components/ui/Badge";
import { Banner, errorText } from "../../components/ui/Feedback";
import { useToast } from "../../components/ui/Toast";
import { api } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import { absoluteTime, bytes, relativeTime } from "../../lib/format";
import { TIER_LABEL, useActiveTier } from "../../lib/tier";
import type { ProjectBackup } from "../../api/types";

/**
 * Settings → Advanced: the backups written when projects were removed
 * (pegasus/projects_admin.py), for this window's tier only - a backup never
 * crosses tiers, and a restore goes back into the tier it came from.
 */
export function RecentlyRemoved() {
  const tier = useActiveTier();
  const list = useResource(`project-backups:${tier}`, () => api.projectBackups());
  const [deleting, setDeleting] = useState<ProjectBackup | null>(null);
  const [restoring, setRestoring] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();
  const backups = list.data?.backups ?? [];

  const restore = async (b: ProjectBackup) => {
    setRestoring(b.file);
    setError(null);
    try {
      const r = await api.restoreProjectBackup(b.file);
      invalidate("projects");
      toast.success(`Restored “${r.project.name}”`, "The backup is kept; delete it when you no longer need it.");
    } catch (e) {
      setError(errorText(e));
    } finally {
      setRestoring(null);
    }
  };

  return (
    <Card>
      <div className="account-card">
        <div className="grow stack">
          <div>
            <div className="account-name">Recently removed</div>
            <div className="muted account-what">
              Removing a project saves a backup of its chats, memory and settings first. Restore puts it back exactly as it
              was, in {TIER_LABEL[tier]} only. It's refused if the name or the folder is a project again, in either tier.
              {list.data?.dir && (
                <>
                  {" "}Saved in <span className="mono break-path">{list.data.dir}</span>.
                </>
              )}
            </div>
          </div>
          {list.error ? <Banner tone="danger">{errorText(list.error)}</Banner> : null}
          {error && <Banner tone="danger">{error}</Banner>}
          {list.data && backups.length === 0 && <div className="muted">No removed projects.</div>}
          {backups.map((b) => (
            <div key={b.file} className="account-card">
              <div className="grow">
                <div className="account-name">
                  {b.project} <Chip>{TIER_LABEL[b.tier] ?? b.tier}</Chip>
                </div>
                <div className="muted account-what mono truncate" title={b.repo_path}>
                  {b.repo_path}
                </div>
                <div className="muted account-what" title={absoluteTime(b.created_at)}>
                  Removed {relativeTime(b.created_at)} · {bytes(b.size)}
                </div>
              </div>
              <div className="account-actions row">
                <Button size="sm" icon={ArchiveRestore} loading={restoring === b.file} onClick={() => void restore(b)}>
                  Restore
                </Button>
                <Button size="sm" variant="ghost" icon={Trash2} onClick={() => setDeleting(b)}>
                  Delete backup
                </Button>
              </div>
            </div>
          ))}
        </div>
      </div>
      <ConfirmDialog
        open={deleting !== null}
        onClose={() => setDeleting(null)}
        danger
        title={`Delete the backup of “${deleting?.project}”?`}
        confirmLabel="Delete backup"
        onConfirm={async () => {
          if (!deleting) return;
          try {
            await api.deleteProjectBackup(deleting.file);
            invalidate("project-backups");
            setDeleting(null);
          } catch (e) {
            setError(errorText(e));
            setDeleting(null);
          }
        }}
      >
        This deletes <span className="mono">{deleting?.file}</span> for good. The project can't be restored afterwards. Your
        repository is not affected.
      </ConfirmDialog>
    </Card>
  );
}
