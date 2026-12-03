"""The dashboard's door: a token, a local Host, a local Origin.

Each test states one rule from pegasus/apiguard.py. The guard is exercised
twice over - against a bare app, so a failure names the guard and not some
route, and against the real `create_app`, so the wiring is proven too.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from pegasus import apiguard
from pegasus.api import create_app
from pegasus.apiguard import LocalGuard, cookie_name

TOKEN = "s3cret-token-for-tests"
BASE = "http://127.0.0.1:8787"
COOKIE = cookie_name(8787)


def _bare_app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/ping")
    def ping() -> dict:
        return {"pong": True}

    @app.get("/page")
    def page() -> dict:
        return {"page": True}

    @app.websocket("/api/ws/echo")
    async def echo(ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_text("hello")
        await ws.close()

    app.add_middleware(LocalGuard, token=TOKEN)
    return app


@pytest.fixture
def guarded() -> TestClient:
    return TestClient(_bare_app(), base_url=BASE, follow_redirects=False)


# -- the token ---------------------------------------------------------------

def test_no_token_is_refused(guarded):
    response = guarded.get("/api/ping")
    assert response.status_code == 401
    assert "detail" in response.json()


def test_a_wrong_token_is_refused_in_every_form(guarded):
    assert guarded.get("/api/ping", headers={"authorization": "Bearer nope"}).status_code == 401
    assert guarded.get("/api/ping", headers={"cookie": f"{COOKIE}=nope"}).status_code == 401
    assert guarded.get("/page?token=nope").status_code == 401


def test_a_bearer_header_is_accepted(guarded):
    response = guarded.get("/api/ping", headers={"authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.json() == {"pong": True}


def test_the_login_link_sets_a_strict_cookie_and_drops_the_token_from_the_url(guarded):
    """Left in the address bar the token reaches history, screenshots and pasted links."""
    response = guarded.get(f"/page?token={TOKEN}&tab=chat")
    assert response.status_code == 303
    assert response.headers["location"] == "/page?tab=chat"
    assert TOKEN not in response.headers["location"]
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}={TOKEN}")
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie


def test_the_cookie_is_accepted(guarded):
    response = guarded.get("/api/ping", headers={"cookie": f"{COOKIE}={TOKEN}"})
    assert response.status_code == 200


def test_the_cookie_is_per_port(guarded):
    """Cookies ignore ports, so two dashboards on one machine must not share a name,
    or the second login silently logs the first one out."""
    assert cookie_name(8787) != cookie_name(51234)
    other_port = f"{cookie_name(51234)}={TOKEN}"
    assert guarded.get("/api/ping", headers={"cookie": other_port}).status_code == 401


def test_a_refused_page_is_html_and_a_refused_api_call_is_json(guarded):
    assert guarded.get("/page").headers["content-type"].startswith("text/html")
    assert guarded.get("/api/ping").headers["content-type"].startswith("application/json")


def test_a_guard_with_no_token_cannot_be_built():
    """An empty token would compare equal to an empty cookie."""
    with pytest.raises(ValueError):
        LocalGuard(lambda *a: None, token="")


# -- the Host check (DNS rebinding) --------------------------------------------

def test_a_foreign_host_is_refused_even_with_the_token(guarded):
    """A hostile domain resolving to 127.0.0.1 is same-origin with us; only its
    Host header gives it away."""
    response = guarded.get(
        "/api/ping",
        headers={"host": "evil.example:8787", "authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code == 403


@pytest.mark.parametrize("host", ["127.0.0.1:8787", "localhost:8787", "[::1]:8787", "LOCALHOST"])
def test_loopback_hosts_are_served(guarded, host):
    response = guarded.get("/api/ping", headers={"host": host, "authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200


def test_binding_every_interface_leaves_only_the_token():
    app = FastAPI()

    @app.get("/api/ping")
    def ping() -> dict:
        return {"pong": True}

    app.add_middleware(LocalGuard, token=TOKEN, bound_host="0.0.0.0")
    client = TestClient(app, base_url="http://192.168.1.20:8787")
    assert client.get("/api/ping", headers={"authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert client.get("/api/ping").status_code == 401


# -- the Origin check (sockets ignore CORS) -------------------------------------

def _ws(client: TestClient, **headers):
    # Absolute: Starlette's test client ignores base_url for sockets and would
    # otherwise connect as host "testserver" on port 80.
    return client.websocket_connect("ws://127.0.0.1:8787/api/ws/echo", headers=headers)


def test_a_socket_from_another_site_is_refused_even_with_the_token(guarded):
    with pytest.raises(WebSocketDisconnect) as refused:
        with _ws(guarded, origin="https://evil.example", cookie=f"{COOKIE}={TOKEN}"):
            pass
    assert refused.value.code == 4403


def test_an_opaque_origin_is_refused(guarded):
    with pytest.raises(WebSocketDisconnect):
        with _ws(guarded, origin="null", cookie=f"{COOKIE}={TOKEN}"):
            pass


def test_a_socket_without_the_token_is_refused(guarded):
    with pytest.raises(WebSocketDisconnect) as refused:
        with _ws(guarded, origin=BASE):
            pass
    assert refused.value.code == 4401


@pytest.mark.parametrize("origin", [BASE, "http://localhost:5173"])
def test_a_local_socket_with_the_token_connects(guarded, origin):
    """The Vite dev server proxies sockets from localhost:5173; that is local too."""
    with _ws(guarded, origin=origin, cookie=f"{COOKIE}={TOKEN}") as ws:
        assert ws.receive_text() == "hello"


# -- the real app ---------------------------------------------------------------

def test_the_dashboard_is_guarded_when_given_a_token(pegasus_home):
    client = TestClient(create_app(pegasus_home / "p.db", token=TOKEN), base_url=BASE)
    assert client.get("/api/health").status_code == 401
    ok = client.get("/api/health", headers={"authorization": f"Bearer {TOKEN}"})
    assert ok.status_code == 200 and ok.json()["ok"] is True


def test_the_token_can_come_from_the_environment(pegasus_home, monkeypatch):
    """The desktop shell passes it this way, never on a command line every process can read."""
    monkeypatch.setenv(apiguard.TOKEN_ENV, TOKEN)
    client = TestClient(create_app(pegasus_home / "p.db"), base_url=BASE)
    assert client.get("/api/health").status_code == 401


def test_no_response_carries_a_wildcard_cors_header(pegasus_home):
    """The wildcard let any page in the browser read every response."""
    client = TestClient(create_app(pegasus_home / "p.db"), base_url=BASE)
    response = client.get("/api/health", headers={"origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


def test_health_reports_the_serving_pid(pegasus_home):
    """On Windows a supervisor spawns a venv launcher whose child serves; killing
    the spawned pid as a last resort would leave the engine running."""
    import os

    client = TestClient(create_app(pegasus_home / "p.db"), base_url=BASE)
    assert client.get("/api/health").json()["pid"] == os.getpid()


def test_the_engine_notices_its_supervisor_exiting():
    """The desktop shell's engine must not outlive the shell (plan, finding 5)."""
    import subprocess
    import sys
    import threading

    from pegasus.proc import wait_for_process_exit

    supervisor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"])
    done = threading.Event()
    watcher = threading.Thread(target=lambda: (wait_for_process_exit(supervisor.pid, poll=0.1), done.set()))
    watcher.start()
    assert not done.wait(0.5), "returned while the supervisor was still alive"
    supervisor.wait(timeout=10)
    assert done.wait(10), "did not notice the supervisor exit"
    watcher.join(timeout=1)


def test_shutdown_is_refused_on_an_unguarded_app(pegasus_home):
    client = TestClient(create_app(pegasus_home / "p.db"), base_url=BASE)
    assert client.post("/api/shutdown").status_code == 403


def test_shutdown_needs_the_token_and_a_server_to_stop(pegasus_home):
    app = create_app(pegasus_home / "p.db", token=TOKEN)
    client = TestClient(app, base_url=BASE)
    auth = {"authorization": f"Bearer {TOKEN}"}
    assert client.post("/api/shutdown").status_code == 401
    assert client.post("/api/shutdown", headers=auth).status_code == 409

    stopped = []
    app.state.request_shutdown = lambda: stopped.append(True)
    response = client.post("/api/shutdown", headers=auth)
    assert response.status_code == 202
    assert stopped == [True]
