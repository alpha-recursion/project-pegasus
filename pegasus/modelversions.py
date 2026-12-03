"""Which real model each Claude Code alias currently resolves to.

Claude Code is driven by alias (`opus`, `sonnet`, `haiku`), so the registry
cannot say "Sonnet 5" on its own: the alias moves when Anthropic ships a new
model, and that is the point of using it. The CLI names the model it resolved
in the `init` line of every turn, so that is recorded here and the model list
shows it.

Never probed: learning a version by starting the CLI would contact a model,
and filling a screen must never cost a turn (see "Sign-in status is free; a
turn is not"). Until an alias has answered once, it is shown without a version.
Installation-wide, like `/api/models`: a model id is not Personal or Work data.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import config

CACHE_NAME = "claude-model-versions.json"

# claude-sonnet-5, claude-opus-5-5, claude-haiku-4-5-20251001, claude-opus-4-6[1m]
_ID = re.compile(r"^claude-(opus|sonnet|haiku)-(\d{1,2})(?:-(\d{1,2}))?(?:-\d{8})?(?:\[.*\])?$")


def parse(model_id: str | None) -> tuple[str, str] | None:
    """(family, version) from a Claude model id, or None if it is not one."""
    if not model_id:
        return None
    m = _ID.match(model_id.strip().lower())
    if not m:
        return None
    family, major, minor = m.groups()
    return family, f"{major}.{minor}" if minor else major


def _path() -> Path:
    return config.home() / CACHE_NAME


def read() -> dict[str, str]:
    """family -> version, e.g. {"sonnet": "5"}. Empty when nothing is known."""
    try:
        raw = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {
        k: str(v.get("version"))
        for k, v in raw.items()
        if isinstance(v, dict) and v.get("version")
    }


def record(model_id: str | None) -> None:
    """Remember what an alias resolved to. Never raises: a version label is not
    worth failing a turn over."""
    parsed = parse(model_id)
    if parsed is None:
        return
    family, version = parsed
    try:
        path = _path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        if data.get(family, {}).get("id") == model_id:
            return
        data[family] = {
            "id": model_id,
            "version": version,
            "seen_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".models-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass
