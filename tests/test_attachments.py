"""Images in a conversation.

The rules worth stating: what a browser *claims* about a file is not evidence, a
CLI is handed a path rather than bytes (agy refuses inline images), that path
sits under PEGASUS's home and never in the repository, and the folder is opened
to the CLI even when `strict_reads` narrows the rest.
"""

from __future__ import annotations

import base64
import struct
import zlib

import pytest

from pegasus import attachments
from pegasus.enums import BlockKind, MessageRole
from pegasus.models import ContentBlock, Message
from pegasus.providers.base import CliModelClient, prompt_text


def _png(colour: tuple[int, int, int] = (255, 0, 255), size: int = 8) -> bytes:
    rows = b"".join(b"\x00" + bytes(colour) * size for _ in range(size))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def _upload(raw: bytes | None = None, media_type: str = "image/png") -> dict:
    return {"media_type": media_type, "data": base64.b64encode(raw or _png()).decode()}


def _message(seq: int, role: MessageRole, blocks: list[ContentBlock]) -> Message:
    return Message(
        id=seq, thread_id=1, seq=seq, role=role, content=blocks, created_at="2026-01-01T00:00:00+00:00"
    )


# ---------------------------------------------------------------------------
# What may come in
# ---------------------------------------------------------------------------


def test_a_real_image_becomes_an_image_block():
    (block,) = attachments.validate_images([_upload()])
    assert block.kind is BlockKind.IMAGE
    assert block.media_type == "image/png"
    assert base64.b64decode(block.data).startswith(b"\x89PNG")


def test_nothing_to_validate_is_not_an_error():
    assert attachments.validate_images(None) == []
    assert attachments.validate_images([]) == []


def test_a_claimed_type_the_bytes_do_not_match_is_refused():
    """A script renamed to .png is still a script; the signature decides."""
    with pytest.raises(attachments.AttachmentError, match="not really"):
        attachments.validate_images([_upload(b"<script>alert(1)</script>")])
    with pytest.raises(attachments.AttachmentError, match="not really"):
        attachments.validate_images([_upload(_png(), media_type="image/jpeg")])


@pytest.mark.parametrize("media_type", ["image/svg+xml", "application/pdf", "text/html", ""])
def test_only_raster_formats_are_accepted(media_type):
    """SVG is a document that can carry script; it is not accepted as a picture."""
    with pytest.raises(attachments.AttachmentError, match="not supported"):
        attachments.validate_images([_upload(media_type=media_type)])


def test_invalid_base64_and_empty_images_are_refused():
    with pytest.raises(attachments.AttachmentError, match="base64"):
        attachments.validate_images([{"media_type": "image/png", "data": "not base64 !!"}])
    with pytest.raises(attachments.AttachmentError, match="empty"):
        attachments.validate_images([{"media_type": "image/png", "data": ""}])


def test_the_size_and_count_limits_hold(monkeypatch):
    monkeypatch.setattr(attachments, "MAX_IMAGE_BYTES", len(_png()) - 1)
    with pytest.raises(attachments.AttachmentError, match="limit"):
        attachments.validate_images([_upload()])

    monkeypatch.setattr(attachments, "MAX_IMAGE_BYTES", 10_000_000)
    monkeypatch.setattr(attachments, "MAX_TOTAL_BYTES", len(_png()) * 2 - 1)
    with pytest.raises(attachments.AttachmentError, match="add up"):
        attachments.validate_images([_upload(), _upload()])

    with pytest.raises(attachments.AttachmentError, match="at most"):
        attachments.validate_images([_upload()] * (attachments.MAX_IMAGES + 1))


def test_one_bad_image_refuses_the_whole_message():
    """All or nothing: answering a message minus one of its pictures is wrong."""
    with pytest.raises(attachments.AttachmentError):
        attachments.validate_images([_upload(), _upload(b"nope")])


# ---------------------------------------------------------------------------
# A path for a CLI
# ---------------------------------------------------------------------------


def test_an_image_becomes_a_file_under_pegasus_home(pegasus_home):
    (block,) = attachments.validate_images([_upload()])
    original = _message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="what is this?"), block])

    (out,) = attachments.materialize(7, [original])
    image = next(b for b in out.content if b.kind is BlockKind.IMAGE)

    from pathlib import Path

    written = Path(image.path)
    assert written.read_bytes() == _png()
    assert written.is_relative_to(pegasus_home / "attachments" / "7")
    # The stored row is untouched: the path is a cache of the block, not state.
    assert next(b for b in original.content if b.kind is BlockKind.IMAGE).path is None


def test_a_deleted_file_is_written_again_and_the_same_image_is_one_file(pegasus_home):
    (block,) = attachments.validate_images([_upload()])
    history = [_message(1, MessageRole.USER, [block]), _message(2, MessageRole.USER, [block])]

    first = attachments.materialize(3, history)
    paths = {b.path for m in first for b in m.content}
    assert len(paths) == 1

    from pathlib import Path

    Path(paths.pop()).unlink()
    again = attachments.materialize(3, history)
    assert Path(again[0].content[0].path).exists()


def test_a_history_without_images_touches_nothing(pegasus_home):
    history = [_message(1, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text="hi")])]
    assert attachments.materialize(3, history) is history
    assert not (pegasus_home / "attachments").exists()


def test_a_cli_is_told_the_path_and_an_image_only_message_is_not_skipped(pegasus_home):
    (block,) = attachments.validate_images([_upload()])
    history = attachments.materialize(4, [_message(1, MessageRole.USER, [block])])

    text = prompt_text(history[0])
    assert "[attached image:" in text
    assert str(pegasus_home / "attachments" / "4").replace("\\", "/") in text

    # The old rule skipped any message with no text - a lone picture vanished.
    assert CliModelClient.newest_user_text(history) == text
    assert text in CliModelClient.render_prompt(history, resume=False, system=None)
    assert text in CliModelClient.render_prompt(history, resume=True, system=None)


def test_an_image_with_no_file_is_said_to_be_unavailable_not_silently_dropped():
    (block,) = attachments.validate_images([_upload()])
    text = prompt_text(_message(1, MessageRole.USER, [block]))
    assert "not available to you" in text
    assert "[attached image:" not in text


def test_the_gemini_cli_argv_carries_the_path_and_never_inline_bytes(pegasus_home, monkeypatch):
    """agy rejects inline image content, so the bytes must not reach its argv."""
    from pegasus.providers.base import TurnRequest
    from pegasus.providers.gemini_cli import GeminiCliProvider
    from test_provider_gemini_cli import FAMILIES, model

    # The model list comes from the test table, never from an installed agy.
    monkeypatch.setattr("pegasus.providers.gemini_cli._families", lambda: list(FAMILIES))

    (block,) = attachments.validate_images([_upload()])
    history = attachments.materialize(5, [_message(1, MessageRole.USER, [block])])
    wire = GeminiCliProvider().to_wire(TurnRequest(model=model(), history=history))

    assert "[attached image:" in wire["prompt"]
    assert block.data not in wire["prompt"]
