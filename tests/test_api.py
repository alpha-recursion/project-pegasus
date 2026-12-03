"""The dashboard's backend (README §15, §20).

Two things are worth testing here and one thing is not. Worth testing: that each
endpoint answers the §20 question it exists for, and that the one mutation goes
through the pipeline rather than around it. Not worth testing: that FastAPI can
serialize a dict.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pegasus import config
from pegasus.adapters import Capabilities, ClaudeCodeAdapter
from pegasus.api import create_app
from pegasus.db.store import NotFound
from pegasus.enums import EdgeKind, ExitClass, MessageRole, RiskTier, ScopeMode, TaskState
from pegasus.events import RunRecorder
from pegasus.pipeline import TaskPipeline
from pegasus.verify import VerificationRunner

fastapi = pytest.importorskip("fastapi", reason="the dashboard backend is an optional extra")
from fastapi.testclient import TestClient  # noqa: E402

FAKE = str(Path(__file__).with_name("fake_agent.py"))


class FakeAgent(ClaudeCodeAdapter):
    key = "fake_agent"
    display_name = "Fake Agent"

    def __init__(self, script: str = "real_edit") -> None:
        super().__init__(
            Capabilities(
                executable=sys.executable,
                non_interactive=True,
                stream_json=True,
                permission_hook=True,
                reports_usage=True,
            )
        )
        self.script = script

    def build_command(self, ctx):
        return [sys.executable, FAKE, "--script", self.script, ctx.prompt]


@pytest.fixture
def client(store, project, pegasus_home):
    """The API pointed at this test's own database.

    A store per request, as in production: the app opens its own connections, and
    the fixture's `store` is only how the test arranges state.
    """
    return TestClient(create_app(store.path))


def make_task(store, project, title="reports", scope="src/reports/**", risk=RiskTier.LOW):
    return store.create_task(project.id, title, risk_tier=risk, scope=[(scope, ScopeMode.WRITE)])


# ---------------------------------------------------------------------------
# The five questions
# ---------------------------------------------------------------------------


def test_health_reports_the_database_it_is_reading(client, store):
    body = client.get("/api/health").json()
    assert body["ok"] is True
    assert body["db"] == str(store.path)


def test_projects_lists_registered_repositories(client, project):
    rows = client.get("/api/projects").json()
    assert [p["name"] for p in rows] == [project.name]


def test_insights_aggregates_chat_usage_without_returning_prompt_text(client, store, project):
    thread = store.create_thread(project.id, title="Insights test chat")
    prompt = store.append_message(thread.id, MessageRole.USER)
    first = store.append_message(thread.id, MessageRole.ASSISTANT, model_key="claude-code/sonnet", provider="claude_code")
    store.finish_message(first.id, [], input_tokens=12, output_tokens=8, cost=0.004)
    second = store.append_message(thread.id, MessageRole.ASSISTANT, model_key="gemini-cli/flash", provider="gemini_cli")
    store.finish_message(second.id, [], input_tokens=20, output_tokens=10, cost=0.002)
    store.append_message(thread.id, MessageRole.SYSTEM, stop_reason="quota_fallback")
    review = store.create_prompt_review(
        thread.id,
        tier=project.tier,
        trigger="manual",
        original="private prompt phrase",
        account_key="gemini-personal",
        coach_model="gemini-cli/flash",
    )
    store.update_prompt_review(
        review["id"],
        verdict="needs_context",
        score=60,
        issues=["missing acceptance criteria"],
        outcome="sent_improved",
        message_id=prompt.id,
        input_tokens=3,
        output_tokens=4,
    )

    response = client.get(f"/api/projects/{project.name}/insights?days=30")
    assert response.status_code == 200
    data = response.json()
    assert data["scope"] == "project"
    assert data["tier"] == project.tier
    assert data["project_count"] == 1
    assert data["summary"] == {
        "prompts": 1,
        "reviewed_prompts": 1,
        "flagged_prompts": 1,
        "flagged_share": 100.0,
        "average_score": 60.0,
        "input_tokens": 32,
        "output_tokens": 18,
        "cost": 0.006,
        "model_switches": 1,
        "fallbacks": 1,
    }
    assert data["outcomes"]["sent_improved"] == 1
    assert data["issues"] == [{"issue": "missing acceptance criteria", "count": 1}]
    assert {row["provider"] for row in data["models"]} == {"claude_code", "gemini_cli"}
    coach_usage = next(row for row in data["models"] if row["source"] == "coach")
    assert (coach_usage["input_tokens"], coach_usage["output_tokens"], coach_usage["cost"]) == (3, 4, None)
    assert coach_usage["cost_unknown_turns"] == 1
    assert data["threads"] == [{
        "project": project.name,
        "ref": thread.ref,
        "title": "Insights test chat",
        "model_switches": 1,
        "fallbacks": 1,
    }]
    assert "private prompt phrase" not in response.text

    tier_response = client.get(f"/api/projects/{project.name}/insights?all_projects=true&days=30")
    assert tier_response.status_code == 200
    assert tier_response.json()["scope"] == "tier"
    assert tier_response.json()["project_count"] == 1


def test_insights_rejects_unsupported_period(client, project):
    response = client.get(f"/api/projects/{project.name}/insights?days=13")
    assert response.status_code == 422


def test_create_project_success(client, tmp_path, _plain_repo_template):
    import shutil
    new_repo = tmp_path / "brand_new_repo"
    shutil.copytree(_plain_repo_template, new_repo)

    res = client.post("/api/projects", json={"repo_path": str(new_repo), "name": "custom_name"})
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["project"]["name"] == "custom_name"

    projects = client.get("/api/projects").json()
    assert "custom_name" in [p["name"] for p in projects]


def test_create_project_validation_and_duplicates(client, tmp_path, project):
    not_repo = tmp_path / "not_git"
    not_repo.mkdir()
    # When init_if_missing is False, returns 400
    res = client.post("/api/projects", json={"repo_path": str(not_repo), "init_if_missing": False})
    assert res.status_code == 400
    assert "not a Git repository" in res.json()["detail"]

    # When init_if_missing is True (default), initializes Git repository and succeeds
    res = client.post("/api/projects", json={"repo_path": str(not_repo)})
    assert res.status_code == 200
    assert res.json()["ok"] is True

    res = client.post("/api/projects", json={"repo_path": ""})
    assert res.status_code == 422

    res = client.post("/api/projects", json={"repo_path": project.repo_path})
    assert res.status_code == 409


def test_browse_directory_endpoint(client, monkeypatch):
    import asyncio

    async def fake_to_thread(fn, *args, **kwargs):
        return "/mocked/repo/path"

    monkeypatch.setattr(asyncio, "to_thread", fake_to_thread)
    res = client.post("/api/browse-directory")
    assert res.status_code == 200
    data = res.json()
    assert data["path"] == "/mocked/repo/path"
    assert data["cancelled"] is False


def test_overview_answers_what_is_the_project_status(client, store, project):
    make_task(store, project, "one")
    second = make_task(store, project, "two", scope="src/ui/**")
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING):
        store.set_task_state(second.id, state)

    body = client.get(f"/api/projects/{project.name}/overview").json()
    assert body["tasks"]["total"] == 2
    assert body["tasks"]["active"] == 1
    assert body["tasks"]["by_state"]["RUNNING"] == 1
    assert body["budget"]["scheduling_halted"] is False
    # The integration branch is named even before it exists, so the screen can say
    # "not created yet" rather than showing nothing.
    assert body["integration"]["branch"]


def test_status_lists_running_work_and_what_needs_a_person_across_projects(client, store, project):
    """The desktop tray's one question. Composed of `attention`, so a notification
    can never name a task the Review queue does not show."""
    assert client.get("/api/status").json() == {"active": [], "attention": [], "unreadable": []}

    running = make_task(store, project, "running one")
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING):
        store.set_task_state(running.id, state)
    stuck = make_task(store, project, "needs a human", scope="src/ui/**")
    store.set_task_state(stuck.id, TaskState.NEEDS_HUMAN, force=True)
    make_task(store, project, "just planned", scope="docs/**")

    body = client.get("/api/status").json()
    assert [(r["project"], r["ref"], r["state"]) for r in body["active"]] == [
        (project.name, running.ref, "RUNNING")
    ]
    assert [(r["ref"], r["state"]) for r in body["attention"]] == [(stuck.ref, "NEEDS_HUMAN")]
    assert body["attention"][0]["reason"]
    attention_page = client.get(f"/api/projects/{project.name}/attention").json()
    assert {r["task"]["ref"] for r in attention_page} == {r["ref"] for r in body["attention"]}


def test_agents_answers_what_the_agents_are_doing(client, store, project, agent):
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id)
    store.mark_run_running(run.id, pid=4242)

    rows = client.get(f"/api/projects/{project.name}/agents").json()
    assert len(rows) == 1
    assert rows[0]["busy"] is True
    assert rows[0]["task"]["ref"] == task.ref


def test_an_idle_agent_is_reported_rather_than_omitted(client, store, project, agent):
    """"Nothing is running" is an answer to the question, not an empty result."""
    rows = client.get(f"/api/projects/{project.name}/agents").json()
    assert len(rows) == 1
    assert rows[0]["busy"] is False and rows[0]["run"] is None


def test_blocked_answers_dependencies_and_conflicts_in_one_place(client, store, project):
    dep = make_task(store, project, "dep", scope="src/dep.py")
    task = make_task(store, project, "dependent", scope="src/api/**")
    other = make_task(store, project, "overlapping", scope="src/api/handlers.py")
    store.add_edge(task.id, dep.id, EdgeKind.DEPENDS_ON)

    from pegasus.graph import TaskGraph

    TaskGraph(store, project).refresh_conflicts()

    body = client.get(f"/api/projects/{project.name}/blocked").json()
    rows = {row["task"]["ref"]: row for row in body["tasks"]}
    assert rows[task.ref]["waiting_for"][0]["ref"] == dep.ref
    assert rows[task.ref]["conflicts_with"][0]["ref"] == other.ref


def test_blocked_reports_a_halted_breaker(client, store, project):
    store.set_setting("max_consecutive_failures", 0)
    body = client.get(f"/api/projects/{project.name}/blocked").json()
    assert body["scheduling_halted"] is True
    assert body["halt_reason"]


def test_activity_answers_what_changed_recently(client, store, project, agent):
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id)
    from pegasus.events import RunRecorder

    RunRecorder(store, run.id).file_edited("src/reports/api.py")

    body = client.get(f"/api/projects/{project.name}/activity").json()
    kinds = [row["event"]["kind"] for row in body["events"]]
    assert "FILE_EDITED" in kinds
    # Git and the log side by side: neither alone answers the question.
    assert body["commits"]
    # And which branch those commits are from. The screen used to print a
    # constant ("main branch - clean commit history") instead of asking.
    assert body["branch"] == "main"


def test_attention_lists_only_reviews_actually_waiting(
    store, checked_project, agent, pegasus_home
):
    """An auto-approved task passed through REVIEWING too; listing it would train
    people to ignore the list."""
    VerificationRunner(store, checked_project).capture_baseline()
    client = TestClient(create_app(store.path))
    pipeline = TaskPipeline(store, checked_project)

    auto = store.create_task(
        checked_project.id, "small", scope=[("src/reports/**", ScopeMode.WRITE)]
    )
    assert pipeline.advance(auto, FakeAgent("real_edit"), agent, install=False).completed

    risky = store.create_task(
        checked_project.id, "risky", risk_tier=RiskTier.HIGH,
        scope=[("src/**", ScopeMode.WRITE)],
    )
    pipeline.advance(risky, FakeAgent("half_a"), agent, install=False)

    rows = client.get(f"/api/projects/{checked_project.name}/attention").json()
    refs = [row["task"]["ref"] for row in rows]
    assert store.get_task_by_id(risky.id).ref in refs
    assert store.get_task_by_id(auto.id).ref not in refs
    assert rows[0]["can_approve"] is True


def test_attention_puts_an_auth_error_before_a_review_queue(client, store, project):
    """Ordered by what stops the most work: nothing runs on a provider whose
    credentials are wrong."""
    blocked_task = make_task(store, project, "blocked", scope="src/a.py")
    broken = make_task(store, project, "auth", scope="src/b.py")
    store.set_task_state(blocked_task.id, TaskState.PLANNED)
    store.set_task_state(blocked_task.id, TaskState.BLOCKED)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.AUTH_ERROR):
        store.set_task_state(broken.id, state)

    rows = client.get(f"/api/projects/{project.name}/attention").json()
    assert rows[0]["task"]["ref"] == broken.ref
    assert "authenticate" in rows[0]["reason"]


# ---------------------------------------------------------------------------
# Task detail and the graph
# ---------------------------------------------------------------------------


def test_task_detail_carries_scope_edges_and_history(client, store, project):
    dep = make_task(store, project, "dep", scope="src/dep.py")
    task = make_task(store, project, "reports")
    store.add_edge(task.id, dep.id, EdgeKind.DEPENDS_ON)

    body = client.get(f"/api/projects/{project.name}/tasks/{task.ref}").json()
    assert body["task"]["ref"] == task.ref
    assert body["scope"][0]["path_glob"] == "src/reports/**"
    assert body["depends_on"][0]["ref"] == dep.ref
    assert body["runs"] == []


def test_task_detail_denials_are_scoped_to_the_latest_run(client, store, project, agent):
    """A denial from an earlier attempt must not haunt every attempt after it.

    `store.scope_denials` keeps the whole task history for `pegasus scope
    denials`; the event log is immutable, so an unscoped read would keep
    reporting run 1's denial as the reason run 3 stopped, even after run 3
    stopped for something else entirely (or passed clean).
    """
    from pegasus.scope import Intent, ScopeEnforcer

    task = make_task(store, project, "reports")

    old_run = store.start_run(task.id, agent.id)
    ScopeEnforcer.for_task(store, task, run_id=old_run.id).enforce(
        "../outside.txt", Intent.WRITE
    )

    body = client.get(f"/api/projects/{project.name}/tasks/{task.ref}").json()
    assert len(body["denials"]) == 1

    new_run = store.start_run(task.id, agent.id)
    body = client.get(f"/api/projects/{project.name}/tasks/{task.ref}").json()
    # The latest run has recorded no denials of its own, so none should show -
    # even though the task's all-time history (still queryable) has one.
    assert body["denials"] == []
    assert len(store.scope_denials(project.id, task_id=task.id)) == 1

    ScopeEnforcer.for_task(store, task, run_id=new_run.id).enforce(
        "../also-outside.txt", Intent.WRITE
    )
    body = client.get(f"/api/projects/{project.name}/tasks/{task.ref}").json()
    assert len(body["denials"]) == 1
    assert body["denials"][0]["path"] == "../also-outside.txt"


def test_task_feed_is_the_tasks_own_events_in_order(client, store, project, agent):
    """The feed is a second *reading* of records that already exist.

    It must carry every attempt in sequence, drop the kinds that are volume
    rather than story, and never become a second copy of the execution prompt -
    the prompt has one canonical home, and two texts claiming to be what the
    agent was told is exactly the confusion this endpoint must not create.
    """
    from pegasus.enums import EventKind, ExitClass
    from pegasus.events import RunRecorder

    task = make_task(store, project, "reports")

    first = store.start_run(task.id, agent.id)
    rec = RunRecorder(store, first)
    rec.prompt_sent("You are working on T-001. " + "x" * 100)
    rec.command_run("pytest -q", exit_code=1)
    rec.usage(input_tokens=10, output_tokens=20)  # volume, not story
    rec.file_read("src/reports/api.py")  # volume, not story
    rec.file_edited("src/reports/api.py", insertions=3, deletions=1)
    rec.decision("Used the existing serializer", rationale="A new one would fork the schema")
    store.finish_run(first.id, ExitClass.CRASH)

    second = store.start_run(task.id, agent.id)
    RunRecorder(store, second).blocker("needs a migration")

    body = client.get(f"/api/projects/{project.name}/tasks/{task.ref}/feed").json()

    assert body["objective"] == (task.objective or task.title)
    kinds = [item["kind"] for item in body["items"]]
    assert EventKind.TOKEN_USAGE.value not in kinds, "usage is volume, not narrative"
    assert EventKind.FILE_READ.value not in kinds, "reads are volume, not narrative"
    assert EventKind.DECISION.value in kinds, "the reasoning is the whole point"

    # Both attempts, in the order they happened, each line naming its attempt.
    assert [i["attempt"] for i in body["items"]] == sorted(i["attempt"] for i in body["items"])
    assert {i["attempt"] for i in body["items"]} == {1, 2}
    assert body["items"][-1]["kind"] == EventKind.BLOCKER.value

    # The prompt keeps its place in the sequence but not its text.
    prompt_item = next(i for i in body["items"] if i["kind"] == EventKind.PROMPT_SENT.value)
    assert "summary" not in prompt_item["payload"]
    assert prompt_item["payload"]["chars"] > 0

    # Everything else goes out exactly as recorded - the browser writes the
    # sentences, the backend does not narrate.
    edit = next(i for i in body["items"] if i["kind"] == EventKind.FILE_EDITED.value)
    assert edit["payload"]["path"] == "src/reports/api.py"
    assert edit["payload"]["insertions"] == 3


def test_task_feed_for_a_task_that_never_ran_is_empty_not_an_error(client, store, project):
    task = make_task(store, project, "untouched")
    body = client.get(f"/api/projects/{project.name}/tasks/{task.ref}/feed").json()
    assert body["items"] == []


def test_an_unknown_task_is_a_404_not_a_500(client, project):
    assert client.get(f"/api/projects/{project.name}/tasks/T-999").status_code == 404


def test_graph_returns_dependencies_and_conflicts_as_one_structure(client, store, project):
    a = make_task(store, project, "a", scope="src/a.py")
    b = make_task(store, project, "b", scope="src/b.py")
    store.add_edge(b.id, a.id, EdgeKind.DEPENDS_ON)

    body = client.get(f"/api/projects/{project.name}/graph").json()
    assert {n["ref"] for n in body["nodes"]} == {a.ref, b.ref}
    assert body["edges"][0]["kind"] == "DEPENDS_ON"
    assert body["cycle"] is None


def test_graph_reports_a_cycle_rather_than_hiding_it(client, store, project):
    a = make_task(store, project, "a", scope="src/a.py")
    b = make_task(store, project, "b", scope="src/b.py")
    store.add_edge(a.id, b.id, EdgeKind.DEPENDS_ON)
    store.add_edge(b.id, a.id, EdgeKind.DEPENDS_ON)

    body = client.get(f"/api/projects/{project.name}/graph").json()
    assert body["cycle"] is not None


# ---------------------------------------------------------------------------
# The one mutation
# ---------------------------------------------------------------------------


def test_approving_from_the_dashboard_goes_through_the_pipeline(
    store, checked_project, agent, pegasus_home
):
    """The rule that keeps this a view: approval opens the same integration gate
    the CLI opens, so the checks still decide completion."""
    VerificationRunner(store, checked_project).capture_baseline()
    client = TestClient(create_app(store.path))
    task = store.create_task(
        checked_project.id, "risky", risk_tier=RiskTier.HIGH,
        scope=[("src/reports/**", ScopeMode.WRITE)],
    )
    TaskPipeline(store, checked_project).advance(
        task, FakeAgent("real_edit"), agent, install=False
    )
    assert store.get_task_by_id(task.id).state is TaskState.REVIEWING

    response = client.post(
        f"/api/projects/{checked_project.name}/tasks/{task.ref}/approve", json={"by": "sam"}
    )
    assert response.status_code == 200, response.text
    assert store.get_task_by_id(task.id).state is TaskState.COMPLETED
    # It went through the gate, not around it.
    from pegasus.enums import VerificationKind

    assert store.latest_verification(task.id, VerificationKind.INTEGRATION) is not None


def test_approving_a_task_that_is_not_reviewing_is_refused(client, store, project):
    task = make_task(store, project)
    response = client.post(
        f"/api/projects/{project.name}/tasks/{task.ref}/approve", json={"by": "sam"}
    )
    assert response.status_code == 409
    assert "review" in response.json()["detail"]


def test_requeuing_a_reopened_task_puts_it_back_in_ready(client, store, project):
    """`reopen` alone left a task with no way back into the queue - through the
    API or the CLI - so requeue is the second half of that door."""
    task = make_task(store, project)
    store.set_task_state(task.id, TaskState.CANCELLED, force=True)
    store.set_task_state(task.id, TaskState.REOPENED, force=True)

    response = client.post(f"/api/projects/{project.name}/tasks/{task.ref}/requeue")

    assert response.status_code == 200, response.text
    assert response.json()["state"] == "READY"
    assert store.get_task_by_id(task.id).state is TaskState.READY


def test_task_detail_exposes_the_latest_final_answer(client, store, project, agent):
    task = make_task(store, project)
    run = store.start_run(task.id, agent.id)
    RunRecorder(store, run.id).result("## Report\n\n- one bug")

    body = client.get(f"/api/projects/{project.name}/tasks/{task.ref}").json()

    assert body["output"]["markdown"] == "## Report\n\n- one bug"
    assert body["output"]["attempt"] == run.attempt
    assert body["output"]["agent"] == agent.name
    # The runs list stays a summary; the text is served once, under `output`.
    assert "output" not in body["runs"][0]


def test_task_detail_output_is_null_when_nothing_was_answered(client, store, project):
    task = make_task(store, project)
    body = client.get(f"/api/projects/{project.name}/tasks/{task.ref}").json()
    assert body["output"] is None


def test_the_feed_marks_the_answer_without_carrying_it(client, store, project, agent):
    """Output is kept apart from the execution trace."""
    task = make_task(store, project)
    run = store.start_run(task.id, agent.id)
    RunRecorder(store, run.id).result("## Report")

    items = client.get(f"/api/projects/{project.name}/tasks/{task.ref}/feed").json()["items"]

    marker = next(i for i in items if i["kind"] == "RESULT")
    assert marker["payload"] == {"chars": len("## Report"), "truncated": False}


def test_requeuing_a_task_that_is_not_reopened_is_refused(client, store, project):
    task = make_task(store, project)
    response = client.post(f"/api/projects/{project.name}/tasks/{task.ref}/requeue")
    assert response.status_code == 409


# ---------------------------------------------------------------------------
# Live updates
# ---------------------------------------------------------------------------


def test_the_socket_opens_with_a_snapshot_and_then_tails_the_log(
    client, store, project, agent
):
    """Polling the durable log rather than an in-process bus is what lets the
    dashboard see runs started from somebody else's terminal."""
    task = make_task(store, project)
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED):
        store.set_task_state(task.id, state)
    run = store.start_run(task.id, agent.id)

    with client.websocket_connect(f"/api/ws/{project.name}") as socket:
        snapshot = socket.receive_json()
        assert snapshot["type"] == "snapshot"
        assert snapshot["overview"]["tasks"]["total"] == 1
        assert any(e["event"]["kind"] == "RUN_STARTED" for e in snapshot["events"])

        # Written by "another process" as far as the socket is concerned.
        from pegasus.events import RunRecorder

        RunRecorder(store, run.id).blocker("cannot reach the staging database")

        seen: list[str] = []
        for _ in range(6):
            message = socket.receive_json()
            if message["type"] == "events":
                seen += [e["event"]["kind"] for e in message["events"]]
                if "BLOCKER" in seen:
                    break
        assert "BLOCKER" in seen


def test_the_socket_refuses_an_unknown_project_politely(client):
    with client.websocket_connect("/api/ws/nope") as socket:
        message = socket.receive_json()
        assert message["type"] == "error"


def test_create_task_via_api(client, store, project):
    response = client.post(
        f"/api/projects/{project.name}/tasks",
        json={
            "title": "Cache query",
            "objective": "Must return in under 400ms",
            "scope": ["src/cache/**"],
            "read_scope": ["src/db/**"],
            "risk": "HIGH",
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["task"]["title"] == "Cache query"
    assert data["task"]["objective"] == "Must return in under 400ms"
    assert data["task"]["risk_tier"] == "HIGH"
    assert any(s["path_glob"] == "src/cache/**" and s["mode"] == "WRITE" for s in data["scope"])
    assert any(s["path_glob"] == "src/db/**" and s["mode"] == "READ" for s in data["scope"])


def test_create_task_requires_title(client, project):
    response = client.post(
        f"/api/projects/{project.name}/tasks",
        json={"title": "", "objective": "test"},
    )
    assert response.status_code == 422


def test_create_task_unknown_project(client):
    response = client.post(
        "/api/projects/does_not_exist/tasks",
        json={"title": "Some task"},
    )
    assert response.status_code == 404


def test_list_adapters(client):
    response = client.get("/api/adapters")
    assert response.status_code == 200
    adapters = response.json()
    assert any(a["key"] == "claude_code" for a in adapters)


def test_register_and_discover_agent(client, store, project):
    response = client.post(
        "/api/agents/register",
        json={
            "name": "claude_test",
            "adapter": "claude_code",
            "provider": "anthropic",
            "account": "default",
            "max_concurrent": 2,
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] is True
    assert data["agent"]["name"] == "claude_test"

    disc_res = client.post("/api/agents/claude_test/discover")
    assert disc_res.status_code == 200
    assert disc_res.json()["ok"] is True


def test_schedule_plan_view(client, store, project, agent):
    task = make_task(store, project, "frontier_task", scope="src/**")
    store.set_task_state(task.id, TaskState.PLANNED)
    store.set_task_state(task.id, TaskState.READY)

    response = client.get(f"/api/projects/{project.name}/schedule")
    assert response.status_code == 200
    plan = response.json()
    assert plan["halted"] is False
    assert any(s["task"] == task.ref for s in plan["slots"])


def test_checkpoint_and_handoff_api(client, store, project, agent):
    task = make_task(store, project, "handoff_task", scope="src/**")
    for state in (TaskState.PLANNED, TaskState.READY, TaskState.ASSIGNED, TaskState.RUNNING):
        store.set_task_state(task.id, state)
    store.start_run(task.id, agent.id)

    cp_res = client.post(f"/api/projects/{project.name}/tasks/{task.ref}/checkpoint")
    assert cp_res.status_code == 200
    assert cp_res.json()["ok"] is True

    ho_res = client.get(f"/api/projects/{project.name}/tasks/{task.ref}/handoff")
    assert ho_res.status_code == 200
    assert "Handoff:" in ho_res.json()["markdown"]




# ---------------------------------------------------------------------------
# Logs: the diagnostics read surface
#
# A read surface and only that. The tests below check the two things that make
# it usable - server-side filtering and bounded, deterministic paging - and one
# thing that makes it safe, which is that it cannot act on a task.
# ---------------------------------------------------------------------------


def _log_some(store, project, count=5, **overrides):
    for i in range(count):
        store.append_log(
            level=overrides.get("level", "INFO"),
            event=overrides.get("event", "RUN_STARTED"),
            component=overrides.get("component", "runner"),
            message=overrides.get("message", f"record {i}"),
            project_id=project.id,
            task_ref=overrides.get("task_ref"),
            run_id=overrides.get("run_id"),
            fields=overrides.get("fields"),
        )


def test_logs_answers_why_the_system_behaved_that_way(client, store, project):
    _log_some(store, project, 3)
    body = client.get(f"/api/logs?project={project.name}").json()
    assert body["count"] == 3
    assert body["logs"][0]["component"] == "runner"
    # Newest first, so the thing that just happened is the thing at the top.
    assert body["logs"][0]["message"] == "record 2"


def test_logs_filter_on_the_server_not_in_the_browser(client, store, project):
    """Filtering a page in the UI would filter a *page* - a confident subset of
    the wrong thing, for a log that is cursor-paged."""
    _log_some(store, project, 2, component="runner", event="RUN_STARTED")
    _log_some(store, project, 3, component="scope", event="SCOPE_DENIED", level="WARNING")

    assert client.get(f"/api/logs?project={project.name}&component=scope").json()["count"] == 3
    assert client.get(f"/api/logs?project={project.name}&event=RUN_STARTED").json()["count"] == 2
    # A level filter means "this and worse".
    assert client.get(f"/api/logs?project={project.name}&level=WARNING").json()["count"] == 3


def test_logs_can_be_narrowed_to_one_run(client, store, project):
    """The correlation the Logs view exists to walk: one run, end to end."""
    _log_some(store, project, 2, run_id=7)
    _log_some(store, project, 4, run_id=9)
    assert client.get(f"/api/logs?project={project.name}&run=7").json()["count"] == 2


def test_logs_can_be_narrowed_to_one_task_by_ref(client, store, project):
    """A ref, not an id: that is what a person reading a task page has."""
    task = make_task(store, project, "one")
    _log_some(store, project, 3, task_ref=task.ref)
    _log_some(store, project, 2, task_ref="T-999")
    body = client.get(f"/api/logs?project={project.name}&task={task.ref}").json()
    assert body["count"] == 3


def test_logs_search_reaches_the_structured_fields(client, store, project):
    _log_some(store, project, 1, message="all fine", fields={"denied_path": "docs/secret.md"})
    body = client.get(f"/api/logs?project={project.name}&search=docs/secret.md").json()
    assert body["count"] == 1


def test_logs_page_by_cursor_and_never_repeat_a_record(client, store, project):
    _log_some(store, project, 25)
    first = client.get(f"/api/logs?project={project.name}&limit=10").json()
    assert first["count"] == 10 and first["next_cursor"] is not None

    second = client.get(
        f"/api/logs?project={project.name}&limit=10&cursor={first['next_cursor']}"
    ).json()
    ids = {r["id"] for r in first["logs"]}
    assert ids.isdisjoint({r["id"] for r in second["logs"]})


def test_a_short_page_offers_no_cursor(client, store, project):
    """A cursor on the last page invites a request that returns nothing."""
    _log_some(store, project, 3)
    assert client.get(f"/api/logs?project={project.name}&limit=10").json()["next_cursor"] is None


def test_a_log_response_is_bounded_however_large_a_limit_is_asked_for(client, store, project):
    _log_some(store, project, 5)
    body = client.get(f"/api/logs?project={project.name}&limit=100000").json()
    assert body["count"] <= 500


def test_log_facets_come_from_the_data_not_a_hardcoded_list(client, store, project):
    """A component that stopped logging should stop being offered as a filter."""
    _log_some(store, project, 1, component="runner")
    _log_some(store, project, 1, component="verify")
    facets = client.get(f"/api/logs/facets?project={project.name}").json()
    assert set(facets["components"]) == {"runner", "verify"}
    assert "WARNING" in facets["levels"]


def test_the_logs_surface_cannot_act_on_a_task(client):
    """Observability, not a second control plane.

    Every lifecycle control lives on the task endpoints, where the task's state
    is the thing being acted on. A mutating route under /api/logs would be a
    second place lifecycle decisions get made.
    """
    app = client.app
    log_routes = [r for r in app.routes if getattr(r, "path", "").startswith("/api/logs")]
    assert log_routes
    for route in log_routes:
        assert set(route.methods) <= {"GET", "HEAD"}


# --- agent management ------------------------------------------------------
#
# The Agents screen has to be able to change what an agent *is*. These pin the
# boundary between what the backend genuinely supports and what it must refuse,
# so the UI never renders a control that cannot work.


def _account_dir(tmp_path, name, email):
    d = tmp_path / name
    d.mkdir()
    (d / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"emailAddress": email, "organizationName": "Acme"}}),
        encoding="utf-8",
    )
    return d


def test_editing_an_agent_moves_it_to_another_account(client, store, agent, tmp_path):
    """The whole point of the edit screen: repoint an agent at another account."""
    target = _account_dir(tmp_path, "second", "second@example.com")

    res = client.post(f"/api/agents/{agent.name}", json={"config_dir": str(target)})

    assert res.status_code == 200, res.text
    caps = res.json()["capabilities"]
    assert caps["config_dir"] == str(target)
    assert caps["account_email"] == "second@example.com"
    # And it is durable, not just echoed back.
    assert store.get_agent(agent.name).capabilities["config_dir"] == str(target)


def test_an_agents_name_cannot_be_changed_and_says_why(client, agent):
    """Run history is recorded against the name, so a rename would orphan it.

    Refused loudly rather than ignored: a form that silently drops a field is
    worse than one that refuses it.
    """
    res = client.post(f"/api/agents/{agent.name}", json={"name": "renamed"})

    assert res.status_code == 400
    assert "cannot be changed" in res.json()["detail"]


def test_clearing_the_config_dir_returns_an_agent_to_the_ambient_account(
    client, store, agent, tmp_path
):
    """An explicit empty string means "unset", which is not the same as absent."""
    target = _account_dir(tmp_path, "acct", "someone@example.com")
    client.post(f"/api/agents/{agent.name}", json={"config_dir": str(target)})

    res = client.post(f"/api/agents/{agent.name}", json={"config_dir": ""})

    assert res.status_code == 200, res.text
    assert res.json()["capabilities"]["config_dir"] is None


def test_an_edit_that_omits_config_dir_keeps_it(client, store, agent, tmp_path):
    """Editing concurrency must not silently move the agent to another account."""
    target = _account_dir(tmp_path, "kept", "kept@example.com")
    client.post(f"/api/agents/{agent.name}", json={"config_dir": str(target)})

    res = client.post(f"/api/agents/{agent.name}", json={"max_concurrent": 3})

    assert res.status_code == 200, res.text
    assert res.json()["capabilities"]["config_dir"] == str(target)
    assert res.json()["provider"]["max_concurrent"] == 3


def test_editing_an_unknown_agent_is_a_404(client):
    assert client.post("/api/agents/nope", json={"max_concurrent": 2}).status_code == 404


def test_an_unknown_adapter_is_refused_with_what_is_known(client, agent):
    res = client.post(f"/api/agents/{agent.name}", json={"adapter": "not_an_adapter"})
    assert res.status_code == 400


def test_disabling_an_agent_takes_it_out_of_rotation(client, store, agent):
    """Disable is the supported way to retire an agent with run history - delete
    refuses those (see test_deleting_an_agent_with_run_history_is_a_409) and
    points here instead."""
    res = client.post(f"/api/agents/{agent.name}/enabled", json={"enabled": False})

    assert res.status_code == 200
    assert store.get_agent(agent.name).enabled is False
    assert client.post(f"/api/agents/{agent.name}/enabled", json={"enabled": True}).status_code == 200
    assert store.get_agent(agent.name).enabled is True


def test_an_idle_agent_still_reports_the_runs_it_has_finished(client, store, project, agent):
    """The fact that decides deletability, and the one `run` cannot carry.

    A finished run leaves the agent idle and holding nothing, so without a
    lifetime count the screen cannot tell a veteran agent from a never-used
    one - and would offer to delete both.
    """
    task = make_task(store, project)
    run = store.start_run(task.id, agent.id)
    store.finish_run(run.id, ExitClass.SUCCESS)

    row = next(
        r
        for r in client.get(f"/api/projects/{project.name}/agents").json()
        if r["agent"]["name"] == agent.name
    )

    assert row["run"] is None and row["busy"] is False
    assert row["run_count"] == 1


def test_a_never_used_agent_reports_no_runs(client, project, agent):
    row = next(
        r
        for r in client.get(f"/api/projects/{project.name}/agents").json()
        if r["agent"]["name"] == agent.name
    )
    assert row["run_count"] == 0


def test_deleting_an_agent_with_no_run_history_removes_it(client, store, agent):
    res = client.delete(f"/api/agents/{agent.name}")

    assert res.status_code == 200, res.text
    assert res.json() == {"ok": True, "deleted": True, "name": agent.name}
    with pytest.raises(NotFound):
        store.get_agent(agent.name)


def test_deleting_an_agent_with_run_history_is_a_409(client, store, project, agent):
    task = make_task(store, project)
    store.start_run(task.id, agent.id)

    res = client.delete(f"/api/agents/{agent.name}")

    assert res.status_code == 409
    assert "disable" in res.json()["detail"].lower()
    assert store.get_agent(agent.name) is not None


def test_deleting_an_unknown_agent_is_a_404(client):
    assert client.delete("/api/agents/nope").status_code == 404


def test_a_disabled_agent_with_no_run_history_can_still_be_deleted(client, store, agent):
    client.post(f"/api/agents/{agent.name}/enabled", json={"enabled": False})

    res = client.delete(f"/api/agents/{agent.name}")

    assert res.status_code == 200, res.text
    with pytest.raises(NotFound):
        store.get_agent(agent.name)


def test_working_tree_counts_uncommitted_files_for_home(client, project, git_repo):
    # Home shows the branch and how many files are uncommitted; read live.
    body = client.get(f"/api/projects/{project.name}/working-tree").json()
    assert body["error"] is None
    assert body["changed"] == 0
    assert body["branch"]

    tracked = next(p for p in git_repo.iterdir() if p.is_file())
    tracked.write_text(tracked.read_text() + "\nchanged\n")
    (git_repo / "brand-new.txt").write_text("new\n")

    body = client.get(f"/api/projects/{project.name}/working-tree").json()
    assert body["changed"] == 2


def test_working_tree_answers_rather_than_failing_when_the_folder_is_gone(client, store, tmp_path):
    gone = store.create_project(name="gone", repo_path=tmp_path / "nowhere", default_branch="main")
    res = client.get(f"/api/projects/{gone.name}/working-tree")
    assert res.status_code == 200
    assert res.json()["changed"] is None
    assert res.json()["error"]


def test_files_pane_lists_and_reads_but_refuses_ignored_and_escaping_paths(client, project, git_repo):
    (git_repo / ".gitignore").write_text(".env\n")
    (git_repo / ".env").write_text("SECRET=1\n")
    (git_repo / "fresh.txt").write_bytes(b"hello\n")
    body = client.get(f"/api/projects/{project.name}/files").json()
    assert body["error"] is None
    assert "fresh.txt" in body["paths"] and ".env" not in body["paths"]

    ok = client.get(f"/api/projects/{project.name}/file", params={"path": "fresh.txt"})
    assert ok.status_code == 200 and ok.json()["text"] == "hello\n"
    for bad in (".env", "../x", ".git/config"):
        assert client.get(f"/api/projects/{project.name}/file", params={"path": bad}).status_code == 400


def test_files_pane_answers_rather_than_failing_when_the_folder_is_gone(client, store, tmp_path):
    gone = store.create_project(name="gone", repo_path=tmp_path / "nowhere", default_branch="main")
    body = client.get(f"/api/projects/{gone.name}/files").json()
    assert body["paths"] == [] and body["error"]
