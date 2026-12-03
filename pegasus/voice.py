"""Speech to text for the composer's mic, on this machine (docs/PLAN-CHAT-PARITY.md §4).

Rules this module keeps:

- **Local only.** Audio is transcribed here by `faster-whisper`; nothing is
  sent to a speech service, in either tier. The browser's own speech API was
  rejected because it is a cloud service that also does not work in Electron.
- **Nothing is downloaded without consent.** The speech model (about
  `MODEL_SIZE_MB`) comes from Hugging Face only when `start_download` is called,
  which the app does after the person approves a dialog that states the size.
  `status` never downloads.
- **Audio never touches the disk and is never logged.** It arrives as bytes,
  is decoded from memory, and only its size and duration are logged. The text
  is returned to the page and not stored here; it becomes a message only if
  the person sends it.
- **Optional.** Without the `voice` extra the mic says what to install rather
  than disappearing.
"""

from __future__ import annotations

import io
import threading
import time
import warnings
from pathlib import Path
from typing import Any

from . import config

#: `base` is the plan's choice: good enough for dictation, fast on a CPU.
MODEL = "base"
MODEL_SIZE_MB = 145
#: Bounds on one recording. The page stops at MAX_SECONDS too.
MAX_BYTES = 10 * 1024 * 1024
MAX_SECONDS = 120.0

_lock = threading.Lock()
_model: Any = None
_download: dict[str, Any] = {"state": "idle", "error": None, "started": None}


class VoiceError(Exception):
    """Transcription is not possible right now; the message says why."""


def models_dir() -> Path:
    # Under the base home, not a tier's: model weights are not Personal or Work data.
    return config.home() / "voice" / "models"


def installed() -> bool:
    try:
        import faster_whisper  # noqa: F401
    except Exception:
        return False
    return True


def _local_model_path() -> str | None:
    """The model's folder if it is already on disk; never downloads."""
    try:
        from faster_whisper.utils import download_model

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # huggingface_hub's own deprecation notices
            return download_model(MODEL, output_dir=str(models_dir() / MODEL), local_files_only=True)
    except Exception:
        return None


def status() -> dict[str, Any]:
    if not installed():
        return {
            "installed": False,
            "downloaded": False,
            "state": "missing",
            "model": MODEL,
            "size_mb": MODEL_SIZE_MB,
            "reason": "Voice input needs the voice add-on. Install it with: uv sync --extra voice",
        }
    downloaded = _local_model_path() is not None
    state = "ready" if downloaded else _download["state"]
    return {
        "installed": True,
        "downloaded": downloaded,
        "state": state,  # ready | idle | downloading | failed
        "model": MODEL,
        "size_mb": MODEL_SIZE_MB,
        "error": _download["error"] if state == "failed" else None,
        "reason": "",
    }


def start_download() -> dict[str, Any]:
    """Fetch the model in the background, once. Called only after the person agreed."""
    if not installed():
        raise VoiceError("Voice input needs the voice add-on. Install it with: uv sync --extra voice")
    with _lock:
        if _local_model_path() is not None or _download["state"] == "downloading":
            return status()
        _download.update(state="downloading", error=None, started=time.time())

    def work() -> None:
        try:
            from faster_whisper.utils import download_model

            target = models_dir() / MODEL
            target.mkdir(parents=True, exist_ok=True)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                download_model(MODEL, output_dir=str(target))
            _download.update(state="idle", error=None)
        except Exception as exc:  # network, disk, a moved repository
            _download.update(state="failed", error=str(exc)[:300])

    threading.Thread(target=work, name="voice-model-download", daemon=True).start()
    return status()


def _loaded() -> Any:
    global _model
    with _lock:
        if _model is None:
            path = _local_model_path()
            if path is None:
                raise VoiceError("The speech model is not downloaded yet.")
            from faster_whisper import WhisperModel

            _model = WhisperModel(path, device="cpu", compute_type="int8")
        return _model


#: What Whisper listens at.
SAMPLE_RATE = 16_000


def decode(audio: bytes) -> Any:
    """Audio bytes (webm/opus from the page, or wav, mp3...) -> mono 16 kHz float32.

    Done here rather than by `faster-whisper`, whose own decoder passes an
    argument PyAV 17+ removed (`metadata_errors`) and fails with a TypeError on
    every recording - found by a real transcription, not by the tests. Decoded
    from memory; nothing is written to disk.
    """
    import av
    import numpy as np

    chunks: list[Any] = []
    with av.open(io.BytesIO(audio), mode="r") as container:
        resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):  # flush
            chunks.append(out.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def transcribe(audio: bytes, language: str | None = None) -> dict[str, Any]:
    """Blocking: call from a worker thread. `{text, language, duration}`."""
    if not installed():
        raise VoiceError("Voice input needs the voice add-on. Install it with: uv sync --extra voice")
    if not audio:
        raise VoiceError("No audio was recorded.")
    if len(audio) > MAX_BYTES:
        raise VoiceError("That recording is too long. Keep it under two minutes.")
    try:
        samples = decode(audio)
    except Exception as exc:
        raise VoiceError(f"The recording could not be read ({type(exc).__name__}).") from exc
    if len(samples) > MAX_SECONDS * SAMPLE_RATE:
        raise VoiceError("That recording is too long. Keep it under two minutes.")
    model = _loaded()
    try:
        segments, info = model.transcribe(samples, language=language or None, vad_filter=True, beam_size=5)
        text = " ".join(s.text.strip() for s in segments).strip()
    except VoiceError:
        raise
    except Exception as exc:
        raise VoiceError(f"The recording could not be read ({type(exc).__name__}).") from exc
    return {"text": text, "language": info.language, "duration": round(float(info.duration or 0), 2)}
