import { useState } from "react";
import { Trash2 } from "lucide-react";
import { Card } from "../../components/ui/Layout";
import { Button } from "../../components/ui/Button";
import { ConfirmDialog } from "../../components/ui/Dialog";
import { useToast } from "../../components/ui/Toast";
import { api } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";

/**
 * Settings → Advanced: delete chats that never got a message - left behind by
 * the old New chat button, which stored a chat on every click. The count is
 * shown first, and each chat is re-checked for messages when it is deleted.
 */
export function EmptyChats() {
  const empty = useResource("chats:empty", api.emptyChats, { staleMs: 5000 });
  const [open, setOpen] = useState(false);
  const toast = useToast();
  const count = empty.data?.count ?? 0;
  const projects = [...new Set((empty.data?.chats ?? []).map((c) => c.project))];

  return (
    <Card>
      <div className="account-card">
        <div className="grow">
          <div className="account-name">Remove empty chats</div>
          <div className="muted account-what">
            {!empty.data
              ? "Looking for chats with no messages…"
              : count === 0
                ? "There are no empty chats."
                : `${count} chat${count === 1 ? "" : "s"} with no messages${projects.length ? ` in ${projects.join(", ")}` : ""}. Chats with any message are never touched.`}
          </div>
        </div>
        <Button size="sm" icon={Trash2} disabled={count === 0} onClick={() => setOpen(true)}>
          Remove…
        </Button>
      </div>
      <ConfirmDialog
        open={open}
        onClose={() => setOpen(false)}
        title={`Remove ${count} empty chat${count === 1 ? "" : "s"}?`}
        confirmLabel="Remove"
        danger
        onConfirm={async () => {
          try {
            const r = await api.removeEmptyChats();
            invalidate("chats:empty");
            invalidate("p:");
            toast.success(`${r.removed} empty chat${r.removed === 1 ? "" : "s"} removed`);
            setOpen(false);
          } catch (e) {
            toast.error("Couldn't remove empty chats", e);
          }
        }}
      >
        These chats have no messages, so nothing is lost. This can't be undone.
      </ConfirmDialog>
    </Card>
  );
}
