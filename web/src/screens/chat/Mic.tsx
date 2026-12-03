import { useEffect, useRef, useState } from "react";
import { Mic as MicIcon, Square } from "lucide-react";
import { api } from "../../api/client";
import { invalidate, useResource } from "../../api/resource";
import { Button } from "../../components/ui/Button";
import { Dialog } from "../../components/ui/Dialog";
import { Spinner } from "../../components/ui/Feedback";
import { useToast } from "../../components/ui/Toast";

/** The page stops a recording here; the engine refuses anything longer. */
const MAX_SECONDS = 120;

/**
 * The composer's mic (docs/PLAN-CHAT-PARITY.md §4). Click to record, click
 * again (or Enter) to stop; Esc throws the recording away. The engine turns the
 * audio into text on this machine and the text goes into the composer - never
 * sent on its own. The first use asks before downloading the speech model.
 */
export function MicButton({ disabled, onText }: { disabled: boolean; onText: (text: string) => void }) {
  const status = useResource("voice", api.voiceStatus, { staleMs: 30000 });
  const toast = useToast();
  const [phase, setPhase] = useState<"idle" | "recording" | "transcribing">("idle");
  const [seconds, setSeconds] = useState(0);
  const [consent, setConsent] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const recorder = useRef<MediaRecorder | null>(null);
  const chunks = useRef<Blob[]>([]);
  const discard = useRef(false);
  const timer = useRef<number | null>(null);
  // Read when the transcription returns, so the text joins the draft as it is then.
  const onTextRef = useRef(onText);
  onTextRef.current = onText;

  const s = status.data;

  // While the model downloads, ask the engine every two seconds how it is going.
  useEffect(() => {
    if (!downloading) return;
    const id = window.setInterval(async () => {
      const now = await api.voiceStatus().catch(() => null);
      if (!now) return;
      if (now.downloaded) {
        setDownloading(false);
        invalidate("voice");
        toast.success("Speech model ready", "Click the mic to dictate.");
      } else if (now.state === "failed") {
        setDownloading(false);
        invalidate("voice");
        toast.error("Couldn't download the speech model", now.error ?? undefined);
      }
    }, 2000);
    return () => window.clearInterval(id);
  }, [downloading]); // eslint-disable-line react-hooks/exhaustive-deps

  const stopTracks = () => {
    recorder.current?.stream.getTracks().forEach((t) => t.stop());
    if (timer.current) window.clearInterval(timer.current);
    timer.current = null;
  };

  const stop = (throwAway = false) => {
    discard.current = throwAway;
    if (recorder.current?.state === "recording") recorder.current.stop();
  };

  // Esc cancels a recording, Enter finishes it.
  useEffect(() => {
    if (phase !== "recording") return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        stop(true);
      } else if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        e.stopPropagation();
        stop(false);
      }
    };
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [phase]);

  useEffect(() => () => stopTracks(), []);

  const start = async () => {
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (e) {
      const name = (e as { name?: string }).name;
      toast.error(
        "Couldn't use the microphone",
        name === "NotAllowedError"
          ? "Microphone access was refused. On Windows, check Settings → Privacy & security → Microphone, and allow desktop apps to use it."
          : name === "NotFoundError"
            ? "No microphone was found."
            : String((e as Error).message ?? e),
      );
      return;
    }
    const rec = new MediaRecorder(stream);
    chunks.current = [];
    discard.current = false;
    rec.ondataavailable = (ev) => ev.data.size && chunks.current.push(ev.data);
    rec.onstop = async () => {
      stopTracks();
      if (discard.current) {
        setPhase("idle");
        return;
      }
      const blob = new Blob(chunks.current, { type: rec.mimeType || "audio/webm" });
      chunks.current = [];
      setPhase("transcribing");
      try {
        const r = await api.transcribe(blob);
        if (r.text) onTextRef.current(r.text);
        else toast.info("No speech was heard", "Try again a little closer to the microphone.");
      } catch (err) {
        toast.error("Couldn't turn the recording into text", err);
      } finally {
        setPhase("idle");
      }
    };
    recorder.current = rec;
    rec.start();
    setSeconds(0);
    setPhase("recording");
    const began = Date.now();
    timer.current = window.setInterval(() => {
      const elapsed = Math.floor((Date.now() - began) / 1000);
      setSeconds(elapsed);
      if (elapsed >= MAX_SECONDS) stop(false);
    }, 250);
  };

  const click = () => {
    if (phase === "recording") return stop(false);
    if (!s) return;
    if (!s.installed) return void toast.info("Voice input isn't installed", s.reason);
    if (!s.downloaded) {
      if (downloading || s.state === "downloading") return void toast.info("The speech model is still downloading");
      return setConsent(true);
    }
    void start();
  };

  const tip =
    phase === "recording"
      ? "Stop and insert text · Esc to cancel"
      : !s
        ? "Voice input"
        : !s.installed
          ? s.reason
          : !s.downloaded
            ? downloading || s.state === "downloading"
              ? "Downloading the speech model…"
              : `Dictate · downloads a ${s.size_mb} MB speech model first`
            : "Dictate · speech is turned into text on this computer";

  return (
    <>
      <button
        type="button"
        className={`composer-mic${phase === "recording" ? " is-recording" : ""}`}
        aria-label={phase === "recording" ? "Stop recording" : "Dictate"}
        aria-pressed={phase === "recording"}
        data-tip={tip}
        data-tip-side="top"
        disabled={(disabled && phase !== "recording") || phase === "transcribing"}
        onClick={click}
      >
        {phase === "transcribing" || downloading ? (
          <Spinner size={14} />
        ) : phase === "recording" ? (
          <>
            <Square size={10} fill="currentColor" aria-hidden />
            <span className="mic-time">{`${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`}</span>
          </>
        ) : (
          <MicIcon size={15} strokeWidth={1.8} aria-hidden />
        )}
      </button>
      <Dialog
        open={consent}
        onClose={() => setConsent(false)}
        title="Download the speech model?"
        description={`About ${s?.size_mb ?? 145} MB, once.`}
        footer={
          <>
            <Button variant="ghost" onClick={() => setConsent(false)}>
              Not now
            </Button>
            <Button
              variant="primary"
              onClick={async () => {
                setConsent(false);
                try {
                  await api.downloadVoiceModel();
                  setDownloading(true);
                  toast.info("Downloading the speech model", "You can keep typing; the mic is ready when it finishes.");
                } catch (e) {
                  toast.error("Couldn't start the download", e);
                }
              }}
            >
              Download
            </Button>
          </>
        }
      >
        <p>
          Pegasus turns speech into text on this computer with Whisper ({s?.model ?? "base"} model). The model is
          downloaded from Hugging Face the first time. After that, your recordings never leave this computer and are not
          saved anywhere: only the text goes into the message box, and nothing is sent until you press Enter.
        </p>
      </Dialog>
    </>
  );
}
