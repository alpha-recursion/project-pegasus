"""The chat parity pass (docs/PLAN-CHAT-PARITY.md): the pieces with backend rules."""

from __future__ import annotations

import pytest

from pegasus import userfacing
from pegasus.api import create_app
from pegasus.enums import MessageRole

fastapi = pytest.importorskip("fastapi", reason="the dashboard backend is an optional extra")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def client(store, project, pegasus_home):
    return TestClient(create_app(store.path))


def _age(store, thread_id: int, seconds: int = 3600) -> None:
    store.conn.execute(
        "UPDATE thread SET created_at = datetime('now', ?) || '+00:00' WHERE id = ?",
        (f"-{seconds} seconds", thread_id),
    )
    store.conn.execute(
        "UPDATE thread SET created_at = replace(created_at, ' ', 'T') WHERE id = ?", (thread_id,)
    )
    store.conn.commit()


# ---------------------------------------------------------------------------
# Removing empty chats
# ---------------------------------------------------------------------------


def test_only_old_chats_with_no_messages_are_listed(store, project):
    used = store.create_thread(project.id)
    store.append_message(used.id, MessageRole.USER)
    old_empty = store.create_thread(project.id)
    fresh_empty = store.create_thread(project.id)
    _age(store, used.id)
    _age(store, old_empty.id)

    listed = [r["id"] for r in store.empty_threads()]
    # A chat just created may be about to receive its first message (Home creates, then sends).
    assert listed == [old_empty.id]
    assert fresh_empty.id not in listed


def test_a_chat_that_got_a_message_is_never_deleted(store, project):
    t = store.create_thread(project.id)
    _age(store, t.id)
    [row] = store.empty_threads()
    store.append_message(t.id, MessageRole.USER)  # used between listing and deleting
    assert store.delete_empty_threads([row["id"]]) == 0
    assert store.thread(t.id)


def test_the_endpoints_show_the_count_then_remove(client, store, project):
    for _ in range(3):
        _age(store, store.create_thread(project.id).id)
    kept = store.create_thread(project.id)
    store.append_message(kept.id, MessageRole.USER)
    _age(store, kept.id)

    listed = client.get("/api/chats/empty").json()
    assert listed["count"] == 3
    assert {c["project"] for c in listed["chats"]} == {project.name}

    assert client.post("/api/chats/empty/remove").json() == {"removed": 3}
    assert client.get("/api/chats/empty").json()["count"] == 0
    assert store.thread(kept.id)


# ---------------------------------------------------------------------------
# "That chat no longer exists", without internal ids
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["no thread C-006 in project 6", "no thread with id 41"])
def test_a_missing_chat_is_explained_without_ids(raw):
    info = userfacing.explain(raw)
    assert info["title"] == "That chat no longer exists"
    assert "6" not in info["message"] and "41" not in info["message"]
    assert info["technical"] == raw  # still there behind "Show details"


def test_the_socket_explains_a_deleted_chat(client, project):
    with client.websocket_connect(f"/api/ws/threads/{project.name}/C-999") as ws:
        first = ws.receive_json()
    assert first["gone"] is True
    assert first["info"]["title"] == "That chat no longer exists"


# ---------------------------------------------------------------------------
# Edit-and-resend: a fork
# ---------------------------------------------------------------------------


def _turns(store, thread_id: int, n: int) -> list:
    from pegasus.models import ContentBlock
    from pegasus.enums import BlockKind

    out = []
    for i in range(n):
        out.append(store.append_message(thread_id, MessageRole.USER, [ContentBlock(kind=BlockKind.TEXT, text=f"q{i}")]))
        a = store.append_message(
            thread_id, MessageRole.ASSISTANT, [ContentBlock(kind=BlockKind.TEXT, text=f"a{i}")],
            model_key="claude-code/haiku", provider="claude_code",
        )
        store.conn.execute("UPDATE message SET input_tokens = 100, cost = 0.5 WHERE id = ?", (a.id,))
        store.conn.commit()
        out.append(a)
    return out


def test_a_fork_holds_the_messages_before_the_edited_one_and_leaves_the_original(client, store, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    src = store.thread_by_ref(project.id, ref)
    msgs = _turns(store, src.id, 3)
    edited = msgs[4]  # the third question

    fork = client.post(f"/api/projects/{project.name}/threads/{ref}/fork", json={"before_seq": edited.seq}).json()

    copied = store.list_messages(fork["id"])
    assert [m.text for m in copied] == ["q0", "a0", "q1", "a1"]
    assert [m.seq for m in copied] == [1, 2, 3, 4]
    assert len(store.list_messages(src.id)) == 6  # the original is untouched
    assert fork["title"].endswith("(edited)") and fork["title_source"] == "fork"


def test_a_fork_does_not_bill_the_same_turn_twice(client, store, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    src = store.thread_by_ref(project.id, ref)
    msgs = _turns(store, src.id, 2)
    fork = client.post(f"/api/projects/{project.name}/threads/{ref}/fork", json={"before_seq": msgs[2].seq}).json()
    assert all(m.cost == 0 and m.input_tokens == 0 for m in store.list_messages(fork["id"]))


def test_a_fork_keeps_attachments_but_not_write_grants(client, store, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    src = store.thread_by_ref(project.id, ref)
    msgs = _turns(store, src.id, 1)
    client.post(f"/api/projects/{project.name}/threads/{ref}/context", json={"path": "README.md"})
    store.conn.execute(
        "INSERT INTO thread_file (thread_id, path_glob, mode, granted_by, created_at) VALUES (?, 'src/**', 'WRITE', 'me', 'now')",
        (src.id,),
    )
    store.conn.commit()
    fork = client.post(f"/api/projects/{project.name}/threads/{ref}/fork", json={"before_seq": msgs[0].seq}).json()
    assert [c.path for c in store.list_thread_context(fork["id"])] == [c.path for c in store.list_thread_context(src.id)]
    assert store.conn.execute("SELECT COUNT(*) FROM thread_file WHERE thread_id = ?", (fork["id"],)).fetchone()[0] == 0


def test_a_chat_can_only_be_edited_from_a_message_the_person_wrote(client, store, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    msgs = _turns(store, store.thread_by_ref(project.id, ref).id, 1)
    response = client.post(f"/api/projects/{project.name}/threads/{ref}/fork", json={"before_seq": msgs[1].seq})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# A project's own slash commands
# ---------------------------------------------------------------------------


def test_project_commands_are_read_from_the_claude_commands_folder(client, project):
    from pathlib import Path

    folder = Path(project.repo_path) / ".claude" / "commands"
    (folder / "git").mkdir(parents=True)
    (folder / "review.md").write_text(
        "---\ndescription: Review the diff\nargument-hint: <area>\n---\nReview $ARGUMENTS carefully.\n", encoding="utf-8"
    )
    (folder / "git" / "summary.md").write_text("# Summarise recent commits\nList them.\n", encoding="utf-8")
    (folder / "notes.txt").write_text("not a command", encoding="utf-8")
    (folder / "huge.md").write_text("x" * 30_000, encoding="utf-8")

    rows = {r["name"]: r for r in client.get(f"/api/projects/{project.name}/commands").json()}
    assert set(rows) == {"review", "git:summary"}
    assert rows["review"]["description"] == "Review the diff"
    assert rows["review"]["argument_hint"] == "<area>"
    assert rows["review"]["body"].strip() == "Review $ARGUMENTS carefully."
    assert rows["git:summary"]["description"] == "Summarise recent commits"


def test_a_project_with_no_commands_lists_none(client, project):
    assert client.get(f"/api/projects/{project.name}/commands").json() == []


# ---------------------------------------------------------------------------
# Voice input (no model is downloaded by any test)
# ---------------------------------------------------------------------------


def test_voice_status_never_downloads(client, monkeypatch):
    from pegasus import voice

    called = []
    monkeypatch.setattr(voice, "start_download", lambda: called.append(1))
    body = client.get("/api/voice").json()
    assert called == []
    assert {"installed", "downloaded", "state", "size_mb"} <= set(body)


def test_without_the_add_on_the_mic_says_what_to_install(client, monkeypatch):
    from pegasus import voice

    monkeypatch.setattr(voice, "installed", lambda: False)
    body = client.get("/api/voice").json()
    assert body["installed"] is False and "uv sync --extra voice" in body["reason"]
    assert client.post("/api/transcribe", content=b"abc").status_code == 422
    assert client.post("/api/voice/download").status_code == 409


def test_transcription_refuses_empty_and_oversized_audio(client, monkeypatch):
    from pegasus import voice

    monkeypatch.setattr(voice, "installed", lambda: True)
    assert client.post("/api/transcribe", content=b"").status_code == 422
    big = b"x" * (voice.MAX_BYTES + 1)
    response = client.post("/api/transcribe", content=big)
    assert response.status_code == 422 and "too long" in response.json()["detail"]


def test_transcribed_text_is_returned_and_audio_is_not_logged(client, monkeypatch, store):
    from pegasus import voice

    class FakeModel:
        def transcribe(self, audio, **kw):
            class Info:
                language, duration = "en", 2.5
            Seg = type("Seg", (), {"text": " hello world "})
            return iter([Seg()]), Info()

    monkeypatch.setattr(voice, "installed", lambda: True)
    monkeypatch.setattr(voice, "decode", lambda audio: [0.0] * 16_000)
    monkeypatch.setattr(voice, "_loaded", lambda: FakeModel())
    body = client.post("/api/transcribe", content=b"secret-audio-bytes").json()
    assert body == {"text": "hello world", "language": "en", "duration": 2.5}
    logs = " ".join(str(tuple(r)) for r in store.conn.execute("SELECT * FROM log").fetchall())
    assert "secret-audio-bytes" not in logs and "hello world" not in logs


def test_audio_is_decoded_from_memory_to_16k_mono():
    """Pegasus decodes the audio itself: faster-whisper 1.2's own decoder passes an
    argument PyAV 17+ removed, which failed every real recording with a TypeError."""
    av = pytest.importorskip("av")
    import io
    import math
    import struct
    import wave

    from pegasus import voice

    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:  # one second of a 440 Hz tone, stereo, 44.1 kHz
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44_100)
        w.writeframes(b"".join(
            struct.pack("<hh", v, v)
            for v in (int(8000 * math.sin(2 * math.pi * 440 * i / 44_100)) for i in range(44_100))
        ))
    samples = voice.decode(buf.getvalue())
    assert abs(len(samples) - 16_000) < 400
    assert str(samples.dtype) == "float32" and float(abs(samples).max()) <= 1.0
