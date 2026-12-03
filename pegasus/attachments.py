"""Images a person puts into a conversation.

The message is the authority: an image is an `IMAGE` block carrying its bytes
(base64 in `data`), exactly as the API providers already expect, so a thread can
change model and keep what was shown. This module owns the two things around
that which are not a provider's business:

* **What may come in.** The browser's claim about a file is not evidence. The
  type must be one of a few raster formats *and* the bytes must open with that
  format's signature, and the sizes are capped, because an image rides the chat
  socket as one frame and lands in the database as one row.
* **A path for a CLI.** `agy` refuses inline image content ("only text") but
  reads a file by path with its own viewer, and a CLI provider is handed one
  string. So a CLI turn gets the image as a file under PEGASUS's own home - never
  inside the repository - and a line naming it. The file is a cache of the block
  and is rewritten from it if it goes missing.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
from pathlib import Path
from typing import Any

from . import config
from .enums import BlockKind
from .models import ContentBlock, Message

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024
#: Below the chat socket's 16 MiB frame once base64 (x4/3) and the JSON are added.
MAX_TOTAL_BYTES = 10 * 1024 * 1024

#: media type -> the extension its file gets.
IMAGE_TYPES: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
}


class AttachmentError(ValueError):
    """A refused upload. The message names what was wrong, for the person."""


def _matches(media_type: str, raw: bytes) -> bool:
    if media_type == "image/png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if media_type == "image/jpeg":
        return raw.startswith(b"\xff\xd8\xff")
    if media_type == "image/gif":
        return raw.startswith((b"GIF87a", b"GIF89a"))
    if media_type == "image/webp":
        return raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    return False


def validate_images(uploads: Any) -> list[ContentBlock]:
    """Turn what the socket carried into `IMAGE` blocks, or refuse the lot.

    All or nothing: a message that arrives minus one of its pictures would be
    answered as if the person had never attached it.
    """
    if not uploads:
        return []
    if not isinstance(uploads, list):
        raise AttachmentError("images must be a list")
    if len(uploads) > MAX_IMAGES:
        raise AttachmentError(f"at most {MAX_IMAGES} images per message")

    blocks: list[ContentBlock] = []
    total = 0
    for index, upload in enumerate(uploads, start=1):
        if not isinstance(upload, dict):
            raise AttachmentError(f"image {index} is malformed")
        media_type = str(upload.get("media_type") or "").lower()
        if media_type not in IMAGE_TYPES:
            raise AttachmentError(
                f"image {index}: {media_type or 'unknown type'} is not supported "
                f"(PNG, JPEG, GIF or WebP)"
            )
        try:
            raw = base64.b64decode(str(upload.get("data") or ""), validate=True)
        except (binascii.Error, ValueError):
            raise AttachmentError(f"image {index} is not valid base64") from None
        if not raw:
            raise AttachmentError(f"image {index} is empty")
        if len(raw) > MAX_IMAGE_BYTES:
            raise AttachmentError(
                f"image {index} is {len(raw) / 1048576:.1f} MB; the limit is "
                f"{MAX_IMAGE_BYTES // 1048576} MB each"
            )
        if not _matches(media_type, raw):
            raise AttachmentError(f"image {index} is not really a {media_type} file")
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            raise AttachmentError(
                f"these images add up to more than {MAX_TOTAL_BYTES // 1048576} MB"
            )
        blocks.append(
            ContentBlock(
                kind=BlockKind.IMAGE,
                media_type=media_type,
                data=base64.b64encode(raw).decode("ascii"),
            )
        )
    return blocks


def thread_dir(thread_id: int, tier: str = "personal") -> Path:
    """Where a thread's image files live. Under the tier's home, never the repo.

    Per tier because thread ids are per database: Personal thread 5 and Work
    thread 5 are different conversations, and one folder for both would hand a
    Work picture to a Personal turn (docs/PLAN-ACCOUNTS-AND-TIERS.md §5)."""
    return config.tier_home(tier) / "attachments" / str(thread_id)


def has_images(history: list[Message]) -> bool:
    return any(b.kind is BlockKind.IMAGE and b.data for m in history for b in m.content)


def materialize(thread_id: int, history: list[Message], tier: str = "personal") -> list[Message]:
    """The history with each stored image given a file path.

    Names come from the bytes, so the same picture is one file however often it
    is replayed, and a file somebody deleted is simply written again. Returns
    copies; the stored rows are never mutated.
    """
    if not has_images(history):
        return history
    root = thread_dir(thread_id, tier)
    root.mkdir(parents=True, exist_ok=True)
    out: list[Message] = []
    for message in history:
        if not any(b.kind is BlockKind.IMAGE and b.data for b in message.content):
            out.append(message)
            continue
        blocks: list[ContentBlock] = []
        for block in message.content:
            if block.kind is BlockKind.IMAGE and block.data:
                blocks.append(block.model_copy(update={"path": str(_write(root, block))}))
            else:
                blocks.append(block)
        out.append(message.model_copy(update={"content": blocks}))
    return out


def _write(root: Path, block: ContentBlock) -> Path:
    raw = base64.b64decode(block.data or "")
    ext = IMAGE_TYPES.get((block.media_type or "").lower(), "png")
    target = root / f"{hashlib.sha256(raw).hexdigest()[:16]}.{ext}"
    if not target.exists() or target.stat().st_size != len(raw):
        partial = target.with_suffix(target.suffix + ".part")
        partial.write_bytes(raw)
        os.replace(partial, target)
    return target
