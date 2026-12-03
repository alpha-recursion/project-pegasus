import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { Trash2 } from "lucide-react";
import { Card } from "../../components/ui/Layout";
import { Button } from "../../components/ui/Button";
import { Dialog } from "../../components/ui/Dialog";
import { Field, Input } from "../../components/ui/Form";
import { Banner, errorText } from "../../components/ui/Feedback";
import { useToast } from "../../components/ui/Toast";
import { api } from "../../api/client";
import { forgetAll } from "../../api/resource";
import { setActiveTier } from "../../lib/tier";

const PHRASE = "wipe work data";

/**
 * Settings → Advanced: delete everything Pegasus keeps for Work (pegasus/wipe.py),
 * e.g. when leaving an employer. The reason Work is a separate folder at all.
 * Typed confirmation, because it cannot be undone.
 */
export function WipeWorkData() {
  const [open, setOpen] = useState(false);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();
  const navigate = useNavigate();
  const ready = typed.trim().toLowerCase() === PHRASE;

  const close = () => {
    if (busy) return;
    setOpen(false);
    setTyped("");
    setError(null);
  };

  const wipe = async () => {
    setBusy(true);
    setError(null);
    try {
      const r = await api.wipeWorkData(typed.trim());
      if (!r.complete) {
        setError(
          `Some Work files were still in use and could not be deleted. Quit Pegasus, then delete this folder: ${r.folders[0] ?? "the Work folder"}`,
        );
        return;
      }
      toast.success("Work data deleted", r.signed_out.length ? `Signed out of ${r.signed_out.join(", ")}.` : undefined);
      setOpen(false);
      setTyped("");
      setActiveTier("personal");
      forgetAll();
      navigate("/");
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card>
      <div className="account-card">
        <div className="grow">
          <div className="account-name">Wipe Work data</div>
          <div className="muted account-what">
            Deletes Pegasus's Work projects, chats, memory, settings and Work account sign-ins, for example when you
            leave a job. Your repositories and everything Personal are not touched.
          </div>
        </div>
        <Button variant="danger" size="sm" icon={Trash2} onClick={() => setOpen(true)}>
          Wipe…
        </Button>
      </div>
      <Dialog
        open={open}
        onClose={close}
        title="Wipe all Work data?"
        description="This can't be undone."
        footer={
          <>
            <Button variant="ghost" onClick={close} disabled={busy}>
              Cancel
            </Button>
            <Button variant="danger" icon={Trash2} loading={busy} disabled={!ready} onClick={() => void wipe()}>
              Wipe Work data
            </Button>
          </>
        }
      >
        <div className="stack">
          <p>
            Pegasus signs out every Work account and deletes its Work folder: Work projects, chats, memory, attachments,
            settings and usage. The code in your Work repositories stays exactly where it is.
          </p>
          <Field label={`Type "${PHRASE}" to confirm`} htmlFor="wipe-confirm">
            <Input
              id="wipe-confirm"
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              autoComplete="off"
              spellCheck={false}
              autoFocus
            />
          </Field>
          {error && <Banner tone="danger">{error}</Banner>}
        </div>
      </Dialog>
    </Card>
  );
}
