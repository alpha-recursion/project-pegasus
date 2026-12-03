"""The Gemini prompt coach (plan phase 4).

The rules stated here: the coach never blocks a message, it only coaches
prompts for Claude, the tier seal decides which Gemini reads a draft (none in
Work), it gets no repository access, the refined prompt is the original plus
the person's answers and nothing else, and every review that reaches a send is
linked to the message that was sent.
"""

from __future__ import annotations

import json

import pytest

from pegasus import coach
from pegasus.api import create_app

fastapi = pytest.importorskip("fastapi", reason="the dashboard backend is an optional extra")
from fastapi.testclient import TestClient  # noqa: E402

GEMINI_FAMILIES = [("gemini-3.8-flash", "Gemini 3.8 Flash", ("low", "medium", "high"))]


@pytest.fixture(autouse=True)
def _agy(monkeypatch):
    """agy is "installed" and its catalogue known; no test calls the real CLI."""
    monkeypatch.setattr(coach.shutil, "which", lambda name: f"C:/fake/{name}.exe")
    monkeypatch.setattr("pegasus.providers.gemini_cli._families", lambda: list(GEMINI_FAMILIES))


@pytest.fixture
def client(store, project, pegasus_home):
    return TestClient(create_app(store.path))


def _thread(client, project) -> str:
    return client.post(f"/api/projects/{project.name}/threads", json={}).json()["ref"]


QUESTIONS = [
    {"id": "q1", "text": "Which page?", "options": ["Reports", "Settings"], "multi": False},
    {"id": "q2", "text": "What should change?", "options": ["Layout", "Data", "Speed"], "multi": True},
]


# ---------------------------------------------------------------------------
# Pure parts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "draft",
    ["fix it", "make it work", "improve the page", "the app is broken", "add tests"],
)
def test_vague_short_prompts_are_weak(draft):
    assert coach.prefilter(draft, ongoing=False).weak


@pytest.mark.parametrize(
    "draft",
    [
        "fix the null check in pegasus/coach.py",
        "rename `build_prompt` to build_packet",
        "why does useTurn reconnect after a 4404?",
        "fix README.md",
        " ".join(["word"] * 30),
    ],
)
def test_prompts_that_name_something_are_not_reviewed_automatically(draft):
    assert not coach.prefilter(draft, ongoing=False, files=["README.md"]).weak


@pytest.mark.parametrize("draft", ["yes", "do it", "the second one", "go ahead and fix it"])
def test_replies_in_an_ongoing_chat_are_never_reviewed_automatically(draft):
    assert not coach.prefilter(draft, ongoing=True).weak


def test_a_file_named_in_the_repository_counts_as_a_reference():
    assert coach.prefilter("look at Makefile please", ongoing=False).weak
    assert not coach.prefilter("look at Makefile please", ongoing=False, files=["build/Makefile"]).weak


def test_an_answer_wrapped_in_prose_and_fences_is_read():
    raw = 'Sure:\n```json\n{"verdict":"needs_context","score":30,"issues":["no page"],"questions":[{"id":"x","text":"Which page?","options":["A","B"]}]}\n```'
    v = coach.parse_answer(raw)
    assert v.verdict == "needs_context"
    assert v.score == 30
    assert v.questions == [{"id": "q1", "text": "Which page?", "options": ["A", "B"], "multi": False}]


def test_needs_context_with_no_usable_question_is_clear():
    """A question with one option cannot be answered by picking; with none left
    there is nothing to ask, so the message goes as written."""
    v = coach.parse_answer('{"verdict":"needs_context","questions":[{"text":"Which?","options":["only"]}]}')
    assert v.verdict == "clear"
    assert v.questions == []


def test_questions_and_options_are_capped():
    many = [{"text": f"Q{i}", "options": ["a", "b", "c", "d", "e", "f"]} for i in range(9)]
    v = coach.parse_answer(json.dumps({"verdict": "needs_context", "questions": many}))
    assert len(v.questions) == coach.MAX_QUESTIONS
    assert all(len(q["options"]) == coach.MAX_OPTIONS for q in v.questions)


@pytest.mark.parametrize("raw", ["", "no json here", '{"verdict": "maybe"}', "[1,2]"])
def test_an_unreadable_answer_is_an_error_not_a_block(raw):
    assert coach.parse_answer(raw).verdict == "error"


def test_the_stream_result_line_is_what_is_read():
    stdout = "\n".join(
        [
            json.dumps({"event": "init", "init": {}}),
            json.dumps({"event": "step_update", "step_update": {"state": "ACTIVE", "text_delta": "{"}}),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": '{"verdict":"clear","score":90,"issues":[],"questions":[]}\n',
                        "usage": {"input_tokens": 9809, "output_tokens": 5},
                    },
                }
            ),
        ]
    )
    v = coach.parse_stream(stdout)
    assert (v.verdict, v.score, v.input_tokens, v.output_tokens) == ("clear", 90, 9809, 5)


def test_finalize_adds_only_what_the_person_answered():
    answers = coach.clean_answers(
        QUESTIONS,
        {
            "q1": {"choices": ["Reports", "Settings"]},  # single-select keeps one
            "q2": {"choices": ["Data", "Invented"], "other": "and the totals row"},
            "q9": {"choices": ["x"]},  # never asked
        },
    )
    assert answers == {
        "q1": {"choices": ["Reports"], "other": ""},
        "q2": {"choices": ["Data"], "other": "and the totals row"},
    }
    final = coach.finalize("fix the page", QUESTIONS, answers)
    assert final == (
        "fix the page\n\nClarifications:\n"
        "- Which page? Reports\n"
        "- What should change? Data; and the totals row"
    )
    assert coach.finalize("fix the page", QUESTIONS, {}) == "fix the page"


def test_the_coach_is_started_with_no_repository_access(store, project, pegasus_home):
    """No --add-dir and no permission bypass: it can read nothing in the repo
    and its advisory write boundary has nothing to reach."""
    thread = store.create_thread(project.id)
    job = coach.plan(store, project, thread, "fix it", account_key="gemini-default", timeout=15)
    assert "--add-dir" not in job.argv
    assert "--dangerously-skip-permissions" not in job.argv
    assert job.argv[job.argv.index("--model") + 1] == "gemini-3.8-flash-low"
    # The draft travels on stdin, not on the command line.
    assert "fix it" not in " ".join(job.argv)
    assert "fix it" in json.loads(job.stdin)["message"]["content"]


def test_the_packet_carries_file_names_and_recent_turns(store, project, pegasus_home):
    thread = store.create_thread(project.id)
    text = coach.build_prompt(store, thread, "fix it", ["src/app.py", "README.md"])
    assert "src/app.py" in text and "README.md" in text
    assert "first message of the chat" in text
    assert text.rstrip().endswith("<<<\nfix it\n>>>")


# ---------------------------------------------------------------------------
# Where the coach may run
# ---------------------------------------------------------------------------


def test_the_coach_is_available_for_a_claude_chat(client, project):
    ref = _thread(client, project)
    status = client.get(f"/api/projects/{project.name}/threads/{ref}/coach").json()
    assert status["available"] is True
    assert status["auto"] is True


def test_the_coach_does_not_review_prompts_for_gemini(client, store, project):
    ref = _thread(client, project)
    thread = store.thread_by_ref(project.id, ref)
    store.update_thread(thread.id, model_key="gemini-cli/gemini-3.8-flash")
    status = client.get(f"/api/projects/{project.name}/threads/{ref}/coach").json()
    assert status["available"] is False
    assert "Claude" in status["reason"]


def test_the_coach_is_off_in_work_projects(store, project, monkeypatch):
    """No Work Gemini: the seal refuses, and the coach is off - never a Personal login."""
    monkeypatch.setattr(coach, "provider_of", lambda s, key: "claude_code")
    thread = store.create_thread(project.id)
    work = project.model_copy(update={"tier": "work"})
    avail = coach.availability(store, work, store.thread(thread.id))
    assert avail.available is False
    assert "Work" in avail.reason


def test_the_setting_and_the_chat_switch(client, store, project):
    ref = _thread(client, project)
    base = f"/api/projects/{project.name}/threads/{ref}"

    client.post(base, json={"coach": "off"})
    status = client.get(f"{base}/coach").json()
    assert (status["available"], status["auto"], status["chat"]) == (True, False, "off")

    store.set_setting("prompt_coach", "off")
    assert client.get(f"{base}/coach").json()["available"] is False


def test_flipping_the_switch_does_not_reorder_the_chat_list(store, project):
    thread = store.create_thread(project.id)
    before = store.thread(thread.id).updated_at
    after = store.set_thread_coach(thread.id, "off")
    assert after.coach == "off" and after.updated_at == before


# ---------------------------------------------------------------------------
# Reviewing over the API
# ---------------------------------------------------------------------------


def _fake_run(verdict: coach.Verdict, calls: list | None = None):
    def run(job):
        if calls is not None:
            calls.append(job)
        return verdict

    return run


def test_a_clear_automatic_prompt_never_calls_gemini(client, project, monkeypatch):
    calls: list = []
    monkeypatch.setattr(coach, "run", _fake_run(coach.Verdict("clear"), calls))
    ref = _thread(client, project)
    body = client.post(
        f"/api/projects/{project.name}/threads/{ref}/coach",
        json={"draft": "rename `build_prompt` in pegasus/coach.py", "trigger": "auto"},
    ).json()
    assert body["status"] == "not_needed"
    assert calls == []


def test_a_weak_prompt_is_reviewed_and_recorded(client, store, project, monkeypatch):
    verdict = coach.Verdict("needs_context", score=25, issues=["which page"], questions=QUESTIONS, latency_ms=3400)
    monkeypatch.setattr(coach, "run", _fake_run(verdict))
    ref = _thread(client, project)
    body = client.post(
        f"/api/projects/{project.name}/threads/{ref}/coach", json={"draft": "fix it", "trigger": "auto"}
    ).json()

    assert body["status"] == "reviewed"
    review = body["review"]
    assert review["verdict"] == "needs_context"
    assert review["questions"] == QUESTIONS
    assert review["outcome"] is None  # undecided until the person sends

    row = store.prompt_review(review["id"])
    assert (row["tier"], row["trigger"], row["account_key"], row["original"]) == (
        "personal", "auto", "gemini-default", "fix it",
    )


def test_the_button_reviews_any_prompt(client, project, monkeypatch):
    calls: list = []
    monkeypatch.setattr(coach, "run", _fake_run(coach.Verdict("clear", score=95), calls))
    ref = _thread(client, project)
    body = client.post(
        f"/api/projects/{project.name}/threads/{ref}/coach",
        json={"draft": "rename `build_prompt` in pegasus/coach.py", "trigger": "manual"},
    ).json()
    assert body["review"]["verdict"] == "clear"
    assert calls and calls[0].timeout == coach.MANUAL_TIMEOUT


def test_a_timeout_is_recorded_as_one(client, store, project, monkeypatch):
    monkeypatch.setattr(coach, "run", _fake_run(coach.Verdict("timed_out", error="no answer within 15s")))
    ref = _thread(client, project)
    review = client.post(
        f"/api/projects/{project.name}/threads/{ref}/coach", json={"draft": "fix it", "trigger": "auto"}
    ).json()["review"]
    assert (review["verdict"], review["outcome"]) == ("timed_out", "timed_out")


def test_unavailable_is_an_answer_not_an_error(client, store, project):
    store.set_setting("prompt_coach", "off")
    ref = _thread(client, project)
    response = client.post(
        f"/api/projects/{project.name}/threads/{ref}/coach", json={"draft": "fix it", "trigger": "manual"}
    )
    assert response.status_code == 200
    assert response.json()["status"] == "unavailable"


def test_a_new_review_abandons_the_undecided_one(client, store, project, monkeypatch):
    monkeypatch.setattr(coach, "run", _fake_run(coach.Verdict("needs_context", questions=QUESTIONS)))
    ref = _thread(client, project)
    url = f"/api/projects/{project.name}/threads/{ref}/coach"
    first = client.post(url, json={"draft": "fix it", "trigger": "auto"}).json()["review"]
    client.post(url, json={"draft": "fix it now", "trigger": "auto"})
    assert store.prompt_review(first["id"])["outcome"] == "abandoned"


def test_finalize_is_deterministic_and_stores_the_answers(client, store, project, monkeypatch):
    monkeypatch.setattr(coach, "run", _fake_run(coach.Verdict("needs_context", questions=QUESTIONS)))
    ref = _thread(client, project)
    url = f"/api/projects/{project.name}/threads/{ref}/coach"
    review = client.post(url, json={"draft": "fix it", "trigger": "auto"}).json()["review"]
    body = client.post(f"{url}/{review['id']}/finalize", json={"answers": {"q1": {"choices": ["Reports"]}}}).json()
    assert body["final"] == "fix it\n\nClarifications:\n- Which page? Reports"
    assert store.prompt_review(review["id"])["answers"] == {"q1": {"choices": ["Reports"], "other": ""}}


def test_a_review_from_another_chat_cannot_be_finalized(client, project, monkeypatch):
    monkeypatch.setattr(coach, "run", _fake_run(coach.Verdict("needs_context", questions=QUESTIONS)))
    a, b = _thread(client, project), _thread(client, project)
    review = client.post(
        f"/api/projects/{project.name}/threads/{a}/coach", json={"draft": "fix it", "trigger": "auto"}
    ).json()["review"]
    response = client.post(f"/api/projects/{project.name}/threads/{b}/coach/{review['id']}/finalize", json={"answers": {}})
    assert response.status_code == 404


def test_the_sent_message_is_linked_to_its_review(client, store, project, monkeypatch):
    """Claude receives the refined prompt only; the review row says which
    message it became, and the thread detail returns it for the marker."""
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    monkeypatch.setattr(coach, "run", _fake_run(coach.Verdict("needs_context", questions=QUESTIONS)))
    scripted = ScriptedClient(script=["on it"])
    monkeypatch.setattr(conversation, "resolve", lambda s, key: (s.model_by_key(key), scripted))
    ref = _thread(client, project)
    url = f"/api/projects/{project.name}/threads/{ref}/coach"
    review = client.post(url, json={"draft": "fix it", "trigger": "auto"}).json()["review"]
    final = client.post(f"{url}/{review['id']}/finalize", json={"answers": {"q1": {"choices": ["Reports"]}}}).json()["final"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": final, "coach": {"review_id": review["id"], "outcome": "sent_improved"}})
        while ws.receive_json()["type"] != "turn_end":
            pass

    detail = client.get(f"/api/projects/{project.name}/threads/{ref}").json()
    user = next(m for m in detail["messages"] if m["role"] == "USER")
    assert store.list_messages(store.thread_by_ref(project.id, ref).id)[0].text == final
    [marker] = detail["coach_reviews"]
    assert (marker["message_id"], marker["outcome"], marker["original"]) == (user["id"], "sent_improved", "fix it")
    # Nothing of the coach's exchange entered the transcript.
    assert len(detail["messages"]) == 2


def test_a_migrated_database_has_the_coach_table(tmp_path):
    from pegasus.db.store import SCHEMA_VERSION, Store

    s = Store.open(tmp_path / "x.db")
    try:
        assert s.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        s.conn.execute("SELECT * FROM prompt_review").fetchall()
    finally:
        s.close()


def test_new_uncommitted_files_are_in_the_coach_file_list(store, project):
    """Measured against the real CLI: with tracked files only, a prompt naming a
    file just created was questioned with "that file does not exist"."""
    from pathlib import Path

    root = Path(project.repo_path)
    (root / "fresh_module.py").write_text("x = 1\n", encoding="utf-8")
    (root / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    (root / "ignored.log").write_text("noise\n", encoding="utf-8")
    files = coach.file_list(project)
    assert "fresh_module.py" in files
    assert "ignored.log" not in files


def test_a_message_sent_during_the_wait_marks_its_review_skipped(client, store, project, monkeypatch):
    """"Send as written" while Gemini is still reading: the page never learned the
    review's id, so the undecided review of that exact text is the skipped one."""
    import pegasus.conversation as conversation
    from fake_provider import ScriptedClient

    monkeypatch.setattr(coach, "run", _fake_run(coach.Verdict("needs_context", questions=QUESTIONS)))
    monkeypatch.setattr(conversation, "resolve", lambda s, key: (s.model_by_key(key), ScriptedClient(script=["ok"])))
    ref = _thread(client, project)
    review = client.post(
        f"/api/projects/{project.name}/threads/{ref}/coach", json={"draft": "fix it", "trigger": "auto"}
    ).json()["review"]

    with client.websocket_connect(f"/api/ws/threads/{project.name}/{ref}") as ws:
        ws.send_json({"type": "say", "text": "fix it"})
        while ws.receive_json()["type"] != "turn_end":
            pass

    row = store.prompt_review(review["id"])
    assert row["outcome"] == "skipped"
    assert row["message_id"] is not None
