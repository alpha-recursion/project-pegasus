"""The conversation surface of the dashboard backend.

Same standard as `test_api.py`: each route is tested for the question it exists
to answer and for delegating rather than reimplementing. What is *not* tested
here is that FastAPI can serialize a dict.

The rule most worth guarding is that the chat surface has no private route into
the conversation - it goes through `ConversationEngine`, so a thread created
from the dashboard is indistinguishable from one created anywhere else.
"""

from __future__ import annotations

import pytest

from pegasus.api import create_app
from pegasus.enums import MessageRole, ScopeMode

fastapi = pytest.importorskip("fastapi", reason="the dashboard backend is an optional extra")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def client(store, project, pegasus_home):
    return TestClient(create_app(store.path))


# ---------------------------------------------------------------------------
# The model registry
# ---------------------------------------------------------------------------


def test_the_models_endpoint_serves_the_registry(client):
    """§8: the frontend asks the backend what models exist. A hardcoded list in
    React drifts on every provider release."""
    rows = client.get("/api/models").json()

    assert rows, "the registry should be seeded from provider catalogues"
    keys = {r["key"] for r in rows}
    assert "claude-opus-5" in keys


def test_every_model_carries_what_the_picker_needs(client):
    row = next(r for r in client.get("/api/models").json() if r["key"] == "claude-opus-5")

    assert row["provider"] == "anthropic"
    assert row["display_name"]
    assert row["context_window"] == 1_000_000
    assert row["input_price"] == 5.0
    assert "available" in row
    assert isinstance(row["capabilities"], dict)


GEMINI_FAMILIES = [("gemini-3.8-flash", "Gemini 3.8 Flash", ("low", "medium", "high"))]


def test_the_models_endpoint_says_what_holds_each_models_writes(client, monkeypatch):
    """Resolved from the provider's code, so the UI never has to guess whether a
    boundary it draws is real."""
    monkeypatch.setattr("pegasus.providers.gemini_cli._families", lambda: list(GEMINI_FAMILIES))
    rows = {r["key"]: r for r in client.get("/api/models").json()}

    assert rows["claude-opus-5"]["write_boundary"] == "gateway"
    assert rows["claude-code/opus"]["write_boundary"] == "hook"
    assert rows["gemini-cli/gemini-3.8-flash"]["write_boundary"] == "advisory"


def test_a_gemini_thread_is_told_the_truth_about_its_boundary(client, store, project, monkeypatch):
    """Through the real socket: the packet a Gemini CLI turn is built with never
    claims PEGASUS refuses a write, and the grants travel with the turn. The
    Claude Code thread beside it keeps the enforced wording and no extra policy."""
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient
    from pegasus.enums import ScopeMode
    from pegasus.prompt import ADVISORY_BOUNDARY
    from pegasus.providers import WriteBoundary

    monkeypatch.setattr("pegasus.providers.gemini_cli._families", lambda: list(GEMINI_FAMILIES))
    scripted = ScriptedClient(script=["answered", "answered"])
    monkeypatch.setattr(conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted))

    def turn(model_key: str, boundary: WriteBoundary):
        scripted.write_boundary = boundary
        ref = client.post(f"/api/projects/{project.name}/threads", json={"model_key": model_key}).json()["ref"]
        store.grant_thread_scope(store.thread_by_ref(project.id, ref).id, "notes/**", ScopeMode.WRITE)
        with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
            ws.send_json({"type": "say", "text": "edit the notes"})
            while ws.receive_json()["type"] != "turn_end":
                pass
        return scripted.requests[-1]

    gemini = turn("gemini-cli/gemini-3.8-flash", WriteBoundary.ADVISORY)
    assert "refused by PEGASUS" not in gemini.system
    assert ADVISORY_BOUNDARY in gemini.system
    assert "notes/**" in gemini.options["write_policy"]

    claude = turn("claude-code/opus", WriteBoundary.HOOK)
    assert "refused by PEGASUS" in claude.system
    assert ADVISORY_BOUNDARY not in claude.system
    assert "write_policy" not in claude.options


def test_an_unavailable_model_is_listed_with_a_reason(client, monkeypatch):
    """Hiding it would leave somebody wondering where their provider went. The
    reason is what they act on."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)

    row = next(r for r in client.get("/api/models").json() if r["key"] == "claude-opus-5")

    assert row["available"] is False
    assert "ANTHROPIC_API_KEY" in row["reason"]


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


def test_a_new_thread_starts_with_a_model_selected(client, project):
    """A picker reading "none" on a fresh conversation is a question the product
    should have answered itself."""
    body = client.post(f"/api/projects/{project.name}/threads", json={}).json()

    assert body["ref"] == "C-001"
    assert body["model_key"]


def test_threads_list_newest_first(client, project):
    for i in range(3):
        client.post(f"/api/projects/{project.name}/threads", json={"title": f"t{i}"})

    rows = client.get(f"/api/projects/{project.name}/threads").json()

    assert [r["title"] for r in rows] == ["t2", "t1", "t0"]


def test_a_thread_detail_carries_its_messages_and_context(client, store, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    thread = store.thread_by_ref(project.id, ref)
    store.append_message(thread.id, MessageRole.USER)

    body = client.get(f"/api/projects/{project.name}/threads/{ref}").json()

    assert body["thread"]["ref"] == ref
    assert len(body["messages"]) == 1
    assert body["context"] == []
    assert body["thread"]["usage"]["turns"] == 1


def test_archiving_hides_a_thread_from_the_default_list(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    client.post(f"/api/projects/{project.name}/threads/{ref}", json={"archived": True})

    assert client.get(f"/api/projects/{project.name}/threads").json() == []
    archived = client.get(f"/api/projects/{project.name}/threads?archived=true").json()
    assert [r["ref"] for r in archived] == [ref]


def test_renaming_does_not_disturb_the_model(client, project):
    created = client.post(f"/api/projects/{project.name}/threads", json={}).json()
    ref, model_key = created["ref"], created["model_key"]

    body = client.post(
        f"/api/projects/{project.name}/threads/{ref}", json={"title": "Renamed"}
    ).json()

    assert body["title"] == "Renamed"
    assert body["model_key"] == model_key


def test_an_unknown_thread_is_a_404(client, project):
    assert client.get(f"/api/projects/{project.name}/threads/C-999").status_code == 404


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------


def test_selecting_a_model_changes_only_the_model(client, store, project):
    """The endpoint that makes this a multi-model product. Posting it must not
    create a new conversation - §11 is explicit that switching models keeps the
    thread."""
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    thread = store.thread_by_ref(project.id, ref)
    store.append_message(thread.id, MessageRole.USER)

    body = client.post(
        f"/api/projects/{project.name}/threads/{ref}/model",
        json={"model_key": "claude-sonnet-5"},
    ).json()

    assert body["ref"] == ref
    assert body["model_key"] == "claude-sonnet-5"
    # The conversation is untouched.
    assert len(client.get(f"/api/projects/{project.name}/threads/{ref}").json()["messages"]) == 1
    assert len(store.list_threads(project.id)) == 1


def test_a_switch_reports_the_cold_cache(client, project):
    """The prompt cache is per-model, so a switch re-reads history at full
    price. The UI needs to be able to say so."""
    ref = client.post(
        f"/api/projects/{project.name}/threads", json={"model_key": "claude-opus-5"}
    ).json()["ref"]

    switched = client.post(
        f"/api/projects/{project.name}/threads/{ref}/model",
        json={"model_key": "claude-sonnet-5"},
    ).json()
    same = client.post(
        f"/api/projects/{project.name}/threads/{ref}/model",
        json={"model_key": "claude-sonnet-5"},
    ).json()

    assert switched["cold_cache"] is True
    assert same["cold_cache"] is False


def test_selecting_an_unknown_model_is_refused(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    response = client.post(
        f"/api/projects/{project.name}/threads/{ref}/model", json={"model_key": "nope"}
    )

    assert response.status_code == 422


def test_selecting_requires_a_model_key(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    assert (
        client.post(f"/api/projects/{project.name}/threads/{ref}/model", json={}).status_code
        == 422
    )


# ---------------------------------------------------------------------------
# Attached context
# ---------------------------------------------------------------------------


def test_attaching_a_file_uses_the_shared_resolver(client, project):
    """`context.resolve` decides what a file or a directory is, for both the
    task composer and the chat. Two resolvers would disagree eventually.

    The assertion is DOCUMENT rather than FILE because that is the shared
    resolver's own judgement about Markdown - reference material rather than
    source. A chat-specific implementation would have guessed FILE, so this is
    also the evidence that the shared one is what ran.
    """
    response = client.post(
        f"/api/projects/{project.name}/threads/C-001/context", json={"path": "README.md"}
    )
    # No thread yet - proves the 404 comes before any filesystem work.
    assert response.status_code == 404

    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    attached = client.post(
        f"/api/projects/{project.name}/threads/{ref}/context", json={"path": "README.md"}
    )

    assert attached.status_code == 200
    assert attached.json()["kind"] == "DOCUMENT"


def test_attaching_something_that_is_not_there_is_refused(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    response = client.post(
        f"/api/projects/{project.name}/threads/{ref}/context",
        json={"path": "does/not/exist.py"},
    )

    assert response.status_code == 422


def test_context_detaches(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    client.post(f"/api/projects/{project.name}/threads/{ref}/context", json={"path": "README.md"})

    response = client.delete(
        f"/api/projects/{project.name}/threads/{ref}/context", params={"path": "README.md"}
    )

    assert response.json() == {"detached": True}
    assert client.get(f"/api/projects/{project.name}/threads/{ref}").json()["context"] == []


# ---------------------------------------------------------------------------
# The conversation socket
# ---------------------------------------------------------------------------


def test_the_socket_streams_a_turn_and_persists_it(client, store, project, monkeypatch):
    """The whole loop over the wire, against a scripted provider.

    Asserts both halves of the contract: deltas arrive for painting, and the
    durable message is what the client keeps.
    """
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    scripted = ScriptedClient(script=["the streamed answer"])
    monkeypatch.setattr(
        conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted)
    )
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "a question"})
        deltas: list[str] = []
        while True:
            message = ws.receive_json()
            if message["type"] == "text":
                deltas.append(message["text"])
            elif message["type"] == "turn_end":
                final = message
                break

    assert "".join(deltas) == "the streamed answer"
    # turn_end carries every row the turn produced, in order - a turn that used
    # tools produces several, and the client needs all of them.
    assert [m["state"] for m in final["messages"]] == ["COMPLETED"]
    assert final["usage"]["turns"] == 2

    # ...and the same thing is readable over REST afterwards, which is what a
    # reconnecting client relies on.
    body = client.get(f"/api/projects/{project.name}/threads/{ref}").json()
    assert [m["role"] for m in body["messages"]] == ["USER", "ASSISTANT"]


def test_the_socket_reports_a_failed_turn_without_closing(client, project, monkeypatch):
    """A failed turn is a turn. The socket says so and stays open, because the
    next thing a person does is retry."""
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    scripted = ScriptedClient(fail_with="provider returned 503")
    monkeypatch.setattr(
        conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted)
    )
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "a question"})
        saw_error = False
        while True:
            message = ws.receive_json()
            if message["type"] == "error":
                saw_error = True
            elif message["type"] == "turn_end":
                final = message
                break

    assert saw_error
    assert final["messages"][-1]["state"] == "FAILED"


def test_an_unknown_thread_closes_the_socket_with_a_reason(client, project):
    with client.websocket_connect(f"/api/ws/threads/{project.name}/C-999") as ws:
        message = ws.receive_json()

    assert message["type"] == "error"
    assert "C-999" in message["detail"]
    # The page stops reconnecting on this; retrying a deleted chat forever is the bug.
    assert message["gone"] is True


def test_a_tool_turn_sends_every_row_it_produced(client, project, monkeypatch):
    """A turn that used tools wrote three rows - the request, the results, and
    the answer. Sending only the last would leave the transcript missing the
    work, which is the part a person most wants to see.
    """
    import pegasus.conversation as conversation
    from pathlib import Path

    from fake_provider import ScriptedClient

    Path(project.repo_path, "README.md").write_text("the answer is 42", encoding="utf-8")
    scripted = ScriptedClient(
        tool_rounds=[[("read_file", {"path": "README.md"})]],
        script=["It says 42."],
    )
    monkeypatch.setattr(
        conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted)
    )
    # Pinned to an API-path model. The default is now a Claude Code runtime
    # model, which executes its own tools and is deliberately never looped on -
    # so it would exercise the opposite rule from the one under test here.
    ref = client.post(
        f"/api/projects/{project.name}/threads", json={"model_key": "claude-opus-5"}
    ).json()["ref"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "what does the readme say?"})
        tools: list[dict] = []
        while True:
            message = ws.receive_json()
            if message["type"] in ("tool_start", "tool_result"):
                tools.append(message)
            elif message["type"] == "turn_end":
                final = message
                break

    # Activity is reported as it happens, named, so the UI can say "Reading
    # README.md" rather than showing a spinner.
    assert [t["type"] for t in tools] == ["tool_start", "tool_result"]
    assert tools[0]["tool"] == "read_file"
    assert tools[0]["subject"] == "README.md"
    assert tools[1]["failed"] is False
    roles = [m["role"] for m in final["messages"]]
    assert roles == ["ASSISTANT", "USER", "ASSISTANT"]
    assert final["messages"][-1]["content"][0]["text"] == "It says 42."


def test_usage_reaches_the_client_before_the_turn_ends(client, project, monkeypatch):
    """A running turn reports what it has spent, more than once.

    The panel that watches a turn had no live figure at all, so it was reading
    the *thread's* stored totals - which only move at `turn_end` and therefore
    described the previous turn for the whole time somebody was watching this
    one. Stale but plausible is the one kind of wrong number nobody can spot.

    A tool-using turn is several provider rounds and each reports its own usage,
    so the figure climbs as the turn works. That is asserted here rather than
    just "a usage event exists", because arriving once at the very end would
    leave the panel exactly as blank as before.
    """
    import pegasus.conversation as conversation
    from pathlib import Path

    from fake_provider import ScriptedClient

    Path(project.repo_path, "README.md").write_text("the answer is 42", encoding="utf-8")
    scripted = ScriptedClient(
        tool_rounds=[[("read_file", {"path": "README.md"})]],
        script=["It says 42."],
    )
    monkeypatch.setattr(
        conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted)
    )
    ref = client.post(
        f"/api/projects/{project.name}/threads", json={"model_key": "claude-opus-5"}
    ).json()["ref"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "what does the readme say?"})
        usage: list[dict] = []
        while True:
            message = ws.receive_json()
            if message["type"] == "usage":
                usage.append(message)
            elif message["type"] == "turn_end":
                break

    # One per provider round: the tool request, then the answer.
    assert len(usage) == 2
    for report in usage:
        assert report["input_tokens"] > 0
        assert set(report) == {
            "type",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cost",
        }
    # Null unless the provider priced its own turn. Computing a price here would
    # be a second pricer disagreeing with the registry the moment a runtime
    # reports cache-creation tokens.
    assert usage[-1]["cost"] is None


# ---------------------------------------------------------------------------
# The write boundary
# ---------------------------------------------------------------------------


def test_a_denial_reaches_the_client_as_a_denial(client, project, monkeypatch):
    """A refusal is not a failure, and the wire says which it is.

    `ToolOutcome.denied` existed from the start and its own comment said it was
    there "so the UI can render it as a boundary rather than as a bug" - but it
    was dropped when the result block was built, so nothing above the gateway
    could tell a refused write apart from a broken tool. Both arrived as
    `is_error`, both drew the same red cross, and the one message that would
    have helped - that a grant was all that was missing - was the one nobody
    could show.
    """
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    # A new conversation may read and may not write, which is the floor an
    # unscoped task has. So this edit is refused by scope, not by the filesystem.
    scripted = ScriptedClient(
        tool_rounds=[[("write_file", {"path": "src/app.py", "content": "x = 1"})]],
        script=["I need write access to src/."],
    )
    monkeypatch.setattr(
        conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted)
    )
    ref = client.post(
        f"/api/projects/{project.name}/threads", json={"model_key": "claude-opus-5"}
    ).json()["ref"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "edit the app"})
        results = []
        while True:
            message = ws.receive_json()
            if message["type"] == "tool_result":
                results.append(message)
            elif message["type"] == "turn_end":
                final = message
                break

    assert len(results) == 1
    assert results[0]["failed"] is True
    assert results[0]["denied"] is True, "a refusal must be distinguishable on the wire"

    # ...and durably, so a reload still shows a boundary rather than a bug.
    blocks = [
        block
        for m in final["messages"]
        for block in m["content"]
        if block["kind"] == "TOOL_RESULT"
    ]
    assert len(blocks) == 1
    assert blocks[0]["denied"] is True
    # The message names what would unblock it - the person reading it is the
    # one who can grant it.
    assert "grant" in blocks[0]["content"].lower()


def test_an_ordinary_tool_failure_is_not_a_denial(client, project, monkeypatch):
    """The other half of the claim. Without this, `denied: True` on everything
    would pass the test above and still tell the UI nothing."""
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    scripted = ScriptedClient(
        tool_rounds=[[("read_file", {"path": "does-not-exist.txt"})]],
        script=["That file is not there."],
    )
    monkeypatch.setattr(
        conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted)
    )
    ref = client.post(
        f"/api/projects/{project.name}/threads", json={"model_key": "claude-opus-5"}
    ).json()["ref"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "read it"})
        results = []
        while True:
            message = ws.receive_json()
            if message["type"] == "tool_result":
                results.append(message)
            elif message["type"] == "turn_end":
                break

    assert len(results) == 1
    assert results[0]["failed"] is True
    assert results[0]["denied"] is False, "a missing file is a failure, not a refusal"



def test_a_new_conversation_may_write_nothing(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    body = client.get(f"/api/projects/{project.name}/threads/{ref}/scope").json()

    assert body["write"] == []
    assert body["shell_policy"] == "guarded"


def test_granting_is_a_separate_act_from_attaching(client, project):
    """The endpoints are distinct because the acts are. Attaching README.md so a
    model can read it must not make it writable."""
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    client.post(f"/api/projects/{project.name}/threads/{ref}/context", json={"path": "README.md"})

    assert client.get(f"/api/projects/{project.name}/threads/{ref}/scope").json()["write"] == []


def test_a_grant_is_recorded_with_who_made_it(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    row = client.post(
        f"/api/projects/{project.name}/threads/{ref}/scope", json={"path_glob": "src/**"}
    ).json()

    assert row["path_glob"] == "src/**"
    assert row["mode"] == "WRITE"
    assert row["granted_by"] == "dashboard"


def test_a_grant_is_revocable(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    client.post(
        f"/api/projects/{project.name}/threads/{ref}/scope", json={"path_glob": "src/**"}
    )

    response = client.delete(
        f"/api/projects/{project.name}/threads/{ref}/scope",
        params={"path_glob": "src/**"},
    )

    assert response.json() == {"revoked": True}
    assert client.get(f"/api/projects/{project.name}/threads/{ref}/scope").json()["write"] == []


def test_granting_requires_a_glob(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    assert (
        client.post(f"/api/projects/{project.name}/threads/{ref}/scope", json={}).status_code
        == 422
    )


# ---------------------------------------------------------------------------
# Memory (phase 8)
# ---------------------------------------------------------------------------


def test_memory_is_read_only(client, project):
    """Written by verified tasks through `harvest`, never by hand and never
    mid-run. A POST here would be a second writer with none of those guarantees,
    and a confident wrong entry poisons every future context packet."""
    routes = {
        (r.path, tuple(sorted(getattr(r, "methods", set()))))
        for r in client.app.routes
        if getattr(r, "path", "").endswith("/memory")
    }
    assert routes == {(f"/api/projects/{{name}}/memory", ("GET",))}


def test_memory_shows_revoked_entries_alongside_live_ones(client, store, project):
    """A belief that turned out to be wrong is itself a fact. Hiding revoked
    entries would make the provenance of every past packet unauditable."""
    from pegasus.enums import MemoryKind

    live = store.add_memory(
        project.id, MemoryKind.CONVENTION, "tests live under tests/"
    )
    stale = store.add_memory(
        project.id, MemoryKind.CONVENTION, "tests live under spec/"
    )
    store.invalidate_memory(stale.id, "moved in 2026")

    body = client.get(f"/api/projects/{project.name}/memory").json()

    assert body["live"] == 1
    assert body["revoked"] == 1
    revoked = next(e for e in body["entries"] if e["id"] == stale.id)
    assert revoked["invalidated_reason"] == "moved in 2026"
    assert live.statement in [e["statement"] for e in body["entries"]]


def test_memory_search_narrows_the_list(client, store, project):
    from pegasus.enums import MemoryKind

    store.add_memory(project.id, MemoryKind.CONVENTION, "migrations are additive")
    store.add_memory(project.id, MemoryKind.GOTCHA, "windows paths need quoting")

    body = client.get(f"/api/projects/{project.name}/memory?q=migrations").json()

    assert [e["statement"] for e in body["entries"]] == ["migrations are additive"]


def test_the_composer_controls_reach_the_provider(client, store, project, monkeypatch):
    """Thinking and effort are part of the turn, not decoration.

    Both controls sat in the composer wired to nothing: the socket accepted only
    `text` and always asked for `show_thinking=True` with no effort at all. This
    asserts the wire carries what the person chose, because the failure mode is
    silent - a turn that ran at a different level looks exactly like one that
    honoured the request.
    """
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    scripted = ScriptedClient(script=["answered"])
    monkeypatch.setattr(
        conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted)
    )
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json(
            {"type": "say", "text": "a question", "thinking": False, "effort": "high"}
        )
        while ws.receive_json()["type"] != "turn_end":
            pass

    assert scripted.requests[-1].effort == "high"
    assert scripted.requests[-1].show_thinking is False


def test_an_unknown_effort_is_refused_rather_than_defaulted(
    client, store, project, monkeypatch
):
    """A value the provider would reject is a caller bug, and quietly dropping
    it runs the turn at a level nobody asked for."""
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    scripted = ScriptedClient(script=["answered"])
    monkeypatch.setattr(
        conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted)
    )
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "a question", "effort": "maximum"})
        message = ws.receive_json()
        assert message["type"] == "error"
        assert "maximum" in message["detail"]

    # Refused means refused: no turn ran.
    assert scripted.requests == []


# ---------------------------------------------------------------------------
# Reviewing what a conversation did
# ---------------------------------------------------------------------------


def test_the_thread_diff_reports_a_new_file(client, project, git_repo):
    """A conversation's most common product is a file that did not exist.

    `git diff HEAD` cannot see one - git has never heard of it - so a diff built
    only from that reports a clean tree while three new files sit on disk. They
    are listed as additions instead, because staging them with
    `--intent-to-add` would change somebody's index as a side effect of looking.
    """
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    (git_repo / "new_module.py").write_text("print('hello')\n", encoding="utf-8")

    body = client.get(f"/api/projects/{project.name}/threads/{ref}/diff").json()

    assert body["available"] is True
    assert [f["path"] for f in body["files"]] == ["new_module.py"]
    assert body["files"][0]["change"] == "A"
    assert body["files"][0]["untracked"] is True
    # A new conversation can write nothing, so this file is outside its scope -
    # the same floor an unscoped task has.
    assert body["files"][0]["in_scope"] is False
    # Nothing here can say which edits were the model's, and the payload says so
    # rather than letting the UI caption it "what the conversation changed".
    assert body["attributable"] is False


def test_a_clean_tree_says_so_rather_than_reporting_an_empty_diff(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    body = client.get(f"/api/projects/{project.name}/threads/{ref}/diff").json()

    assert body["available"] is False
    assert "clean" in body["reason"]


def test_checks_refuse_to_pass_a_project_with_nothing_configured(client, project):
    """"Nothing to check" is not a pass - the same rule the task lifecycle
    enforces, applied on the conversation surface."""
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    body = client.post(f"/api/projects/{project.name}/threads/{ref}/checks").json()

    assert body["ran"] is False
    assert body["passed"] is False
    assert "no verification commands" in body["reason"]


def test_the_thread_diff_carries_the_risk_the_gate_would_assign(client, project, git_repo):
    """A migration is HIGH whether a task or a chat wrote it, and the tier comes
    from the backend's rule rather than from anything the browser computes."""
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    (git_repo / "db" / "migrations").mkdir(parents=True)
    (git_repo / "db" / "migrations" / "0001_init.sql").write_text("create table t (id int);\n")

    body = client.get(f"/api/projects/{project.name}/threads/{ref}/diff").json()

    assert body["risk"]["tier"] == "HIGH"
    assert any("migration" in reason for reason in body["risk"]["reasons"])


# ---------------------------------------------------------------------------
# Judging and adopting a conversation's changes
# ---------------------------------------------------------------------------


@pytest.fixture
def checked_client(store, checked_project, pegasus_home):
    return TestClient(create_app(store.path))


@pytest.fixture
def no_spawn(monkeypatch):
    """The settle process is real elsewhere; here it must not outlive the test."""
    from pegasus import execution

    launched: list[str] = []

    def fake(store, project, task, install=True):
        launched.append(task.ref)
        return execution.Spawned(True, "started", pid=4242)

    monkeypatch.setattr(execution, "spawn_settle", fake)
    return launched


def _git(repo, *args):
    import subprocess

    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def test_chat_checks_do_not_blame_the_conversation_for_what_was_already_red(
    checked_client, store, checked_project, checked_repo
):
    """Section 11.6 on the conversation surface: a check red before anybody
    chatted is still failing, not newly failing, and does not fail the run."""
    from pegasus.verify import VerificationRunner

    (checked_repo / "src" / "BROKEN.txt").write_text("red already\n")
    _git(checked_repo, "add", "src/BROKEN.txt")
    _git(checked_repo, "commit", "-q", "-m", "already red")
    VerificationRunner(store, checked_project).capture_baseline()
    ref = checked_client.post(f"/api/projects/{checked_project.name}/threads", json={}).json()["ref"]

    body = checked_client.post(f"/api/projects/{checked_project.name}/threads/{ref}/checks").json()

    assert body["ran"] is True
    assert body["compared"] is True and body["baseline_exact"] is True
    assert "tests/test_reports.py::test_totals" in body["still_failing"]
    assert body["newly_failing"] == []
    assert body["passed"] is True


def test_chat_checks_without_a_baseline_say_which_bar_they_used(
    checked_client, checked_project, checked_repo
):
    (checked_repo / "src" / "BROKEN.txt").write_text("red\n")
    ref = checked_client.post(f"/api/projects/{checked_project.name}/threads", json={}).json()["ref"]

    body = checked_client.post(f"/api/projects/{checked_project.name}/threads/{ref}/checks").json()

    assert body["compared"] is False
    assert body["passed"] is False
    assert "No baseline" in body["reason"]
    assert "tests/test_reports.py::test_totals" in body["newly_failing"]


def test_the_adopt_preview_defaults_to_the_grants_and_reprices_a_wider_selection(
    checked_client, store, checked_project, checked_repo
):
    ref = checked_client.post(f"/api/projects/{checked_project.name}/threads", json={}).json()["ref"]
    thread = store.thread_by_ref(checked_project.id, ref)
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE)
    (checked_repo / "src" / "in_grant.py").write_text("x = 1\n")
    (checked_repo / "outside.py").write_text("y = 1\n")
    base = f"/api/projects/{checked_project.name}/threads/{ref}/adopt"

    default = checked_client.get(base).json()
    assert default["available"] is True
    assert default["selected"] == ["src/in_grant.py"]
    assert default["needs_approval"] is False

    wider = checked_client.post(
        f"{base}/preview", json={"paths": ["src/in_grant.py", "outside.py"]}
    ).json()
    assert wider["widened"] == ["outside.py"]
    assert wider["needs_approval"] is True
    assert any("widened" in reason for reason in wider["approval_reasons"])


def test_adopting_creates_the_task_and_hands_its_gates_to_a_detached_process(
    checked_client, store, checked_project, checked_repo, no_spawn
):
    ref = checked_client.post(f"/api/projects/{checked_project.name}/threads", json={}).json()["ref"]
    thread = store.thread_by_ref(checked_project.id, ref)
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE)
    (checked_repo / "src" / "new.py").write_text("x = 1\n")
    base = f"/api/projects/{checked_project.name}"
    preview = checked_client.get(f"{base}/threads/{ref}/adopt").json()
    picks = [
        {"path": f["path"], "fingerprint": f["fingerprint"]}
        for f in preview["files"]
        if f["path"] in preview["selected"]
    ]

    response = checked_client.post(
        f"{base}/threads/{ref}/adopt",
        json={"title": "land new.py", "paths": picks, "head": preview["head"]},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "VERIFYING"
    assert body["files"] == ["src/new.py"]
    assert body["settle"]["started"] is True
    assert no_spawn == [body["ref"]]
    # Both ends of the link are readable without a second lookup.
    assert checked_client.get(f"{base}/tasks/{body['ref']}").json()["origin_thread"] == ref
    tasks = checked_client.get(f"{base}/threads/{ref}").json()["tasks"]
    assert [t["ref"] for t in tasks] == [body["ref"]]


def test_adopting_mid_reply_is_refused(checked_client, store, checked_project, checked_repo):
    ref = checked_client.post(f"/api/projects/{checked_project.name}/threads", json={}).json()["ref"]
    (checked_repo / "src" / "new.py").write_text("x = 1\n")
    checked_client.app.state.runtimes.thread_busy = lambda _thread_id: True

    response = checked_client.post(
        f"/api/projects/{checked_project.name}/threads/{ref}/adopt",
        json={"title": "t", "paths": ["src/new.py"]},
    )

    assert response.status_code == 409
    assert "still being written" in response.json()["detail"]
    assert store.list_tasks(checked_project.id) == []


def test_a_duplicate_adoption_names_the_task_already_holding_the_file(
    checked_client, store, checked_project, checked_repo, no_spawn
):
    ref = checked_client.post(f"/api/projects/{checked_project.name}/threads", json={}).json()["ref"]
    thread = store.thread_by_ref(checked_project.id, ref)
    store.grant_thread_scope(thread.id, "src/**", ScopeMode.WRITE)
    (checked_repo / "src" / "new.py").write_text("x = 1\n")
    url = f"/api/projects/{checked_project.name}/threads/{ref}/adopt"
    first = checked_client.post(url, json={"title": "t", "paths": ["src/new.py"]}).json()
    (checked_repo / "src" / "new.py").write_text("x = 2\n")

    again = checked_client.post(url, json={"title": "t", "paths": ["src/new.py"]})

    assert again.status_code == 409
    assert again.json()["detail"]["task_ref"] == first["ref"]


def test_settle_is_refused_for_a_task_waiting_on_a_person(
    checked_client, store, checked_project, checked_repo, no_spawn
):
    from pegasus import adopt as adopt_mod
    from pegasus.pipeline import TaskPipeline

    thread = store.create_thread(checked_project.id, "chat")
    (checked_repo / "outside.py").write_text("y = 1\n")
    adopted = adopt_mod.adopt(
        store, checked_project, thread, title="t", picks=[adopt_mod.Pick("outside.py")]
    )
    TaskPipeline(store, checked_project).settle(adopted.task, install=False)

    response = checked_client.post(
        f"/api/projects/{checked_project.name}/tasks/{adopted.task.ref}/settle"
    )

    assert response.status_code == 409
    assert "approve" in response.json()["detail"]
    assert no_spawn == []


def test_an_approval_behind_a_busy_gate_is_recorded_and_its_merge_queued(
    checked_client, store, checked_project, checked_repo, no_spawn, monkeypatch
):
    import pegasus.api as api_module
    from pegasus import adopt as adopt_mod, locks
    from pegasus.pipeline import TaskPipeline

    monkeypatch.setattr(api_module, "APPROVE_WAIT_SECONDS", 0)
    thread = store.create_thread(checked_project.id, "chat")
    (checked_repo / "outside.py").write_text("y = 1\n")
    adopted = adopt_mod.adopt(
        store, checked_project, thread, title="t", picks=[adopt_mod.Pick("outside.py")]
    )
    TaskPipeline(store, checked_project).settle(adopted.task, install=False)
    busy = locks.integration_lock(checked_project.name)
    busy.acquire(holder={"task": "T-999"})
    try:
        body = checked_client.post(
            f"/api/projects/{checked_project.name}/tasks/{adopted.task.ref}/approve",
            json={"by": "tester"},
        ).json()
    finally:
        busy.release()

    assert "T-999" in body["integration_queued"]
    assert body["review"]["approved_by"] == "tester"
    assert body["task"]["state"] == "REVIEWING"
    assert no_spawn == [adopted.task.ref]


# ---------------------------------------------------------------------------
# Images over the socket
# ---------------------------------------------------------------------------


def _png_upload() -> dict:
    import base64

    from test_attachments import _png

    return {"media_type": "image/png", "data": base64.b64encode(_png()).decode()}


def _say(ws, **message) -> list[dict]:
    ws.send_json({"type": "say", **message})
    seen = []
    while True:
        event = ws.receive_json()
        seen.append(event)
        if event["type"] in ("turn_end", "error"):
            return seen


def test_an_image_sent_over_the_socket_is_stored_with_the_message(client, store, project, monkeypatch):
    """The picture is part of what the person said, so it is a block of that
    message - and a message of only a picture is a legal message."""
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    scripted = ScriptedClient(script=["a magenta square"])
    monkeypatch.setattr(conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted))
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        events = _say(ws, text="", images=[_png_upload()])

    echoed = next(e for e in events if e["type"] == "message")["message"]
    assert [b["kind"] for b in echoed["content"]] == ["IMAGE"]
    stored = store.list_messages(store.thread_by_ref(project.id, ref).id)
    assert [m.role for m in stored] == [MessageRole.USER, MessageRole.ASSISTANT]
    assert stored[0].content[0].media_type == "image/png"
    # The history a provider receives carries a file for each image.
    sent = scripted.requests[-1].history[0].content[0]
    assert sent.path and sent.path.endswith(".png")


def test_a_refused_image_stores_nothing_and_keeps_the_socket_open(client, store, project, monkeypatch):
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    scripted = ScriptedClient(script=["ok"])
    monkeypatch.setattr(conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted))
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    thread = store.thread_by_ref(project.id, ref)

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        refused = _say(ws, text="look", images=[{"media_type": "image/png", "data": "bm9wZQ=="}])
        assert refused[-1]["type"] == "error" and "not really" in refused[-1]["detail"]
        assert store.list_messages(thread.id) == []
        # ...and the same socket still takes the next message.
        assert _say(ws, text="plain text")[-1]["type"] == "turn_end"


def test_a_gemini_turn_can_read_the_attachment_folder_even_under_strict_reads(
    client, store, project, pegasus_home, monkeypatch
):
    """`strict_reads` narrows the repository, not a picture the person just
    handed over - without this agy cannot open the file it is told about."""
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient
    from pegasus import attachments
    from pegasus.providers import WriteBoundary

    monkeypatch.setattr("pegasus.providers.gemini_cli._families", lambda: list(GEMINI_FAMILIES))
    scripted = ScriptedClient(script=["seen"])
    scripted.write_boundary = WriteBoundary.ADVISORY
    monkeypatch.setattr(conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted))
    store.set_setting("strict_reads", True)
    ref = client.post(
        f"/api/projects/{project.name}/threads", json={"model_key": "gemini-cli/gemini-3.8-flash"}
    ).json()["ref"]
    thread = store.thread_by_ref(project.id, ref)

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        _say(ws, text="plain first")
        assert "read_roots" not in scripted.requests[-1].options
        _say(ws, text="now a picture", images=[_png_upload()])

    roots = scripted.requests[-1].options["read_roots"]
    assert roots == [str(attachments.thread_dir(thread.id))]
    assert project.repo_path not in roots
