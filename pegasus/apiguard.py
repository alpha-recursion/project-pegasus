"""Who may talk to the dashboard: a per-launch token, a Host check, an Origin check.

The dashboard binds to localhost and has no accounts, and for a long time that
was treated as enough. It is not: *every web page open in the person's browser*
is also on localhost. With wildcard CORS and no credential, any page could call
`127.0.0.1:8787` - grant a conversation write scope, start a chat turn that
edits files, register a repository - and a WebSocket is not covered by CORS at
all. A dashboard opened now and then made that a small window; a desktop app
that keeps the engine running all day makes it permanent (docs/DESKTOP-PLAN.md,
finding 1).

Three independent checks, because each closes a different door:

- **Token.** A secret generated per launch. A request proves it holds the token
  with a cookie (what a browser or the desktop window uses), an
  `Authorization: Bearer` header (what the desktop shell's own health checks
  use), or once, through a `?token=` link that sets the cookie and redirects the
  token out of the address bar. The cookie is `SameSite=Strict`, so a page on
  another site never sends it, and `HttpOnly`, so a script in the page cannot
  read it.
- **Host.** DNS rebinding: a hostile domain that resolves to 127.0.0.1 makes its
  page *same-origin* with the dashboard. The Host header still names the hostile
  domain, so only loopback names (and the interface somebody deliberately bound)
  are served.
- **Origin.** A WebSocket handshake carries the page's Origin and no CORS check
  ever looks at it. A socket from a non-loopback origin is refused before it is
  accepted.

The cookie name carries the port. Cookies ignore ports, so two dashboards on one
machine - the desktop app on a free port and a terminal's 8787 - would otherwise
overwrite each other's login and each would start answering 401.

This module has no FastAPI dependency: it is plain ASGI, so it guards every
route, the static bundle and both sockets with one rule, and so a route added
later cannot forget to opt in.
"""

from __future__ import annotations

import hmac
import json
import secrets
from collections.abc import Awaitable, Callable, Iterable
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

#: Environment variable the dashboard reads its token from when none is passed.
#: The desktop shell sets it rather than putting the secret on a command line,
#: which every process on the machine can read.
TOKEN_ENV = "PEGASUS_DASHBOARD_TOKEN"

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})

#: Interfaces that mean "every interface". Binding one of them is a deliberate
#: choice to serve the network, so the Host check cannot list what to accept and
#: steps aside; the token still applies.
WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]", ""})

ASGIApp = Callable[[dict[str, Any], Callable[[], Awaitable[dict]], Callable[[dict], Awaitable[None]]], Awaitable[None]]


def new_token() -> str:
    return secrets.token_urlsafe(32)


def cookie_name(port: int | None) -> str:
    return f"pegasus_token_{port}" if port else "pegasus_token"


def _hostname(value: str) -> str:
    """The host part of a Host header or an Origin, lower-cased, port dropped."""
    value = value.strip().lower()
    if "://" in value:
        value = urlsplit(value).netloc
    if value.startswith("["):  # [::1]:8787
        end = value.find("]")
        return value[: end + 1] if end != -1 else value
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


class LocalGuard:
    """ASGI middleware enforcing the token, Host and Origin rules above."""

    def __init__(self, app: ASGIApp, *, token: str, bound_host: str = "127.0.0.1",
                 extra_hosts: Iterable[str] = ()) -> None:
        if not token:
            raise ValueError("LocalGuard needs a token; install no guard rather than an empty one")
        self.app = app
        self.token = token
        bound = _hostname(bound_host)
        self.any_host = bound in WILDCARD_HOSTS
        self.allowed_hosts = set(LOOPBACK_HOSTS) | {bound} | {_hostname(h) for h in extra_hosts}

    # -- the checks -----------------------------------------------------------

    def _matches(self, candidate: str | None) -> bool:
        return bool(candidate) and hmac.compare_digest(candidate.encode(), self.token.encode())

    def _host_ok(self, headers: dict[str, str]) -> bool:
        if self.any_host:
            return True
        host = headers.get("host")
        # HTTP/1.1 requires Host; a request without one did not come from a browser
        # page, and has nothing to rebind - but it also has no claim to be local.
        return host is not None and _hostname(host) in self.allowed_hosts

    def _origin_ok(self, headers: dict[str, str]) -> bool:
        origin = headers.get("origin")
        if origin is None or origin == "null":
            # No Origin: not a browser page (the shell, a CLI, a test). `null` is
            # an opaque origin - a sandboxed frame or a file:// page - and is
            # refused, because it can be anybody.
            return origin is None
        host = _hostname(origin)
        return host in self.allowed_hosts or (self.any_host and host == _hostname(headers.get("host", "")))

    def _authorized(self, headers: dict[str, str], port: int | None) -> bool:
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer ") and self._matches(auth[7:].strip()):
            return True
        raw = headers.get("cookie")
        if raw:
            jar = SimpleCookie()
            try:
                jar.load(raw)
            except Exception:  # a malformed cookie header is simply not a login
                return False
            morsel = jar.get(cookie_name(port))
            if morsel is not None and self._matches(morsel.value):
                return True
        return False

    # -- ASGI -----------------------------------------------------------------

    async def __call__(self, scope: dict[str, Any], receive, send) -> None:
        kind = scope.get("type")
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        server = scope.get("server") or (None, None)
        port = server[1] if len(server) > 1 else None

        if not self._host_ok(headers):
            await self._refuse(scope, receive, send, 403, "This dashboard only answers to localhost.")
            return
        if kind == "websocket" and not self._origin_ok(headers):
            await self._refuse(scope, receive, send, 403, "Connections from other sites are refused.")
            return

        if kind == "http" and scope.get("method") == "GET":
            query = dict(parse_qsl(scope.get("query_string", b"").decode("latin-1")))
            if "token" in query:
                if self._matches(query["token"]):
                    await self._login(scope, send, query, port)
                else:
                    await self._refuse(scope, receive, send, 401, "That login link is not valid for this dashboard.")
                return

        if not self._authorized(headers, port):
            await self._refuse(
                scope, receive, send, 401,
                "Open PEGASUS from the desktop app, or from the link `pegasus dashboard` printed.",
            )
            return

        await self.app(scope, receive, send)

    async def _login(self, scope: dict[str, Any], send, query: dict[str, str], port: int | None) -> None:
        """Turn a `?token=` link into a cookie, and take the token out of the URL.

        The redirect matters as much as the cookie: left in the address bar the
        token lands in history, in a screenshot, in a pasted link.
        """
        rest = {k: v for k, v in query.items() if k != "token"}
        location = scope.get("path", "/") or "/"
        if rest:
            location += "?" + urlencode(rest)
        cookie = (
            f"{cookie_name(port)}={self.token}; Path=/; HttpOnly; SameSite=Strict"
        )
        await send({
            "type": "http.response.start",
            "status": 303,
            "headers": [
                (b"location", location.encode("latin-1")),
                (b"set-cookie", cookie.encode("latin-1")),
                (b"cache-control", b"no-store"),
                (b"content-length", b"0"),
            ],
        })
        await send({"type": "http.response.body", "body": b""})

    async def _refuse(self, scope: dict[str, Any], receive, send, status: int, message: str) -> None:
        if scope.get("type") == "websocket":
            # Refusing a handshake: read the connect event, then close before
            # accepting. The client sees a failed connection, never a socket.
            event = await receive()
            if event.get("type") == "websocket.connect":
                await send({"type": "websocket.close", "code": 4403 if status == 403 else 4401})
            return

        path = scope.get("path", "")
        if path.startswith("/api/"):
            body = json.dumps({"detail": message}).encode()
            ctype = b"application/json"
        else:
            body = _PAGE.format(status=status, message=message).encode()
            ctype = b"text/html; charset=utf-8"
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", ctype),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        })
        await send({"type": "http.response.body", "body": body})


_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>PEGASUS</title>
<style>body{{font-family:system-ui,sans-serif;max-width:32rem;margin:15vh auto;padding:0 1rem;color:#222}}
@media (prefers-color-scheme:dark){{body{{background:#111;color:#ddd}}}}
code{{font-size:.9em}}</style></head>
<body><h1>PEGASUS</h1><p>{message}</p><p><small>HTTP {status}</small></p></body></html>
"""
