"""Pinning, who named a chat, and the model-written title (docs/PLAN-CHAT-PARITY.md).

The rules worth guarding: a name a person typed is never replaced by an
automatic one, a pin is a plain toggle, and a title is only ever requested
through the account the chat answers as.
"""

from __future__ import annotations

import pytest

from pegasus import titles
from pegasus.api import create_app
from pegasus.enums import MessageRole

fastapi = pytest.importorskip("fastapi", reason="the dashboard backend is an optional extra")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def client(store, project, pegasus_home):
    return TestClient(create_app(store.path))


def test_a_chat_can_be_pinned_and_unpinned(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]

    pinned = client.post(f"/api/projects/{project.name}/threads/{ref}", json={"pinned": True}).json()
    assert pinned["pinned_at"]

    unpinned = client.post(f"/api/projects/{project.name}/threads/{ref}", json={"pinned": False}).json()
    assert unpinned["pinned_at"] is None


def test_pinning_does_not_touch_the_title(client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={"title": "Mine"}).json()["ref"]

    after = client.post(f"/api/projects/{project.name}/threads/{ref}", json={"pinned": True}).json()

    assert after["title"] == "Mine"


def test_a_typed_title_outranks_a_model_written_one(store, client, project):
    ref = client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]
    renamed = client.post(f"/api/projects/{project.name}/threads/{ref}", json={"title": "My name"}).json()
    assert renamed["title_source"] == "user"

    assert titles.apply(store, renamed["id"], "Something automatic") is False
    assert store.thread(renamed["id"]).title == "My name"


def test_an_excerpt_title_may_be_replaced_by_a_model_one(store, project):
    thread = store.create_thread(project.id, title="how do i", model_key=None)
    store.update_thread(thread.id, title_source="first")

    assert titles.apply(store, thread.id, "Fixing the login flow") is True

    again = store.thread(thread.id)
    assert (again.title, again.title_source) == ("Fixing the login flow", "model")


def test_a_title_is_cleaned_to_a_short_label():
    assert titles.clean('  "Fixing the login flow."\nextra line') == "Fixing the login flow"
    assert titles.clean("\n\n") is None
    assert len(titles.clean("word " * 40)) <= titles.MAX_TITLE_CHARS


def test_no_title_call_for_a_chat_that_has_not_been_answered(store, project):
    thread = store.create_thread(project.id, title="first words", model_key="claude-code/haiku")
    store.update_thread(thread.id, title_source="first")
    store.append_message(thread.id, MessageRole.USER, [])

    assert titles.plan(store, project, store.thread(thread.id)) is None


def test_no_title_call_for_a_chat_a_person_named(store, project):
    thread = store.create_thread(project.id, title="Named", model_key="claude-code/haiku")
    store.update_thread(thread.id, title_source="user")

    assert titles.plan(store, project, store.thread(thread.id)) is None
