"""The mock controller's HTTP and WebSocket server (aiohttp).

Contract routes are under /api/v1 (contract/common-api-v1.md section 6).
Test hooks are under /_mock/; they are the mock's own and no controller
serves them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from aiohttp import WSMsgType, web

from .auth import MAX_TOKENS, TOKEN_NAME, Auth, Principal, parse_scopes
from .fixtures import JSON, load_fixture
from .state import REQUEST_ID, UNIT_KINDS, ZONE_KINDS, Controller, Subscriber, Value

PROBLEM_NS = "tag:serin-mock.invalid,2026:serin"
IANA_CAPACITY = "https://iana.org/assignments/http-problem-types#temporary-reduced-capacity"
ALL_SCOPES = frozenset({"read", "respond", "control", "admin"})
KNOWN_DEFS = ("bus_down", "unit_unreachable", "unit_fault_recorded")
SESSION_PLACES = 2
STREAM = "/api/v1/stream"
DECIMAL = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def problem(
    status: int,
    slug: str | None,
    title: str,
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> web.Response:
    body: JSON = {
        "type": f"{PROBLEM_NS}:{slug}" if slug else "about:blank",
        "title": title,
        "status": status,
    }
    body.update(extra)
    hdrs = dict(headers or {})
    if status == 401:
        hdrs["WWW-Authenticate"] = "Bearer"
    return web.Response(
        status=status,
        text=json.dumps(body),
        content_type="application/problem+json",
        headers=hdrs,
    )


def ok(body: JSON, status: int = 200) -> web.Response:
    return web.json_response(body, status=status, dumps=lambda o: json.dumps(o))


@dataclass
class Stats:
    requests: int = 0
    in_flight: int = 0
    max_parallel: int = 0
    log: list[str] = field(default_factory=list)


@dataclass
class StreamConn:
    subscriber: Subscriber
    ws: web.WebSocketResponse
    request: web.Request
    kind: str  # "token", "session" or "none"


class MockServer:
    """One mock controller and its aiohttp application."""

    def __init__(
        self,
        fixture: JSON,
        *,
        heartbeat_s: float = 30.0,
        generation_s: float = 300.0,
        command_delay_s: float = 0.2,
        token_places: int = 2,
        request_delay_s: float = 0.0,
    ) -> None:
        self.request_delay_s = request_delay_s
        self.controller = Controller(
            fixture, generation_s=generation_s, command_delay_s=command_delay_s
        )
        self.auth = Auth(fixture.get("password"))
        self.heartbeat_s = heartbeat_s
        self.token_places = token_places
        self.stats = Stats()
        self.streams: list[StreamConn] = []
        self.skip_next_n = False
        self.lock = asyncio.Lock()
        self.tasks: set[asyncio.Task[None]] = set()
        self.app = self.build_app()

    @property
    def mode(self) -> str:
        return self.controller.auth_mode

    # ----- application ----------------------------------------------------------

    def build_app(self) -> web.Application:
        app = web.Application(middlewares=[self.one_at_a_time])
        r = app.router
        r.add_get("/api/v1/common", self.get_common)
        r.add_get(STREAM, self.stream)
        r.add_post("/api/v1/zones/{zone_id}/commands", self.post_command)
        r.add_get("/api/v1/zones/{zone_id}/commands/{request_id}", self.get_command)
        r.add_post("/api/v1/units/{addr}/commands", self.post_unit_command)
        r.add_get("/api/v1/commands/{request_id}", self.get_unit_command)
        r.add_post("/api/v1/conditions/{def}/{subject}/clear", self.clear_issue)
        r.add_get("/api/v1/device", self.get_device)
        if self.mode == "token":
            r.add_post("/api/v1/auth/login", self.login)
            r.add_post("/api/v1/tokens", self.mint_token)
            r.add_post("/api/v1/auth/logout", self.logout)
            r.add_delete("/api/v1/tokens/{name}", self.delete_token)
            r.add_delete("/api/v1/token", self.revoke_own_token)
        r.add_get("/_mock/txt", self.hook_txt)
        r.add_get("/_mock/stats", self.hook_stats)
        r.add_post("/_mock/{hook:.+}", self.hook)
        r.add_route("*", "/api/v1/{tail:.*}", self.not_found)
        app.on_startup.append(self.on_startup)
        app.on_shutdown.append(self.on_shutdown)
        return app

    async def on_startup(self, app: web.Application) -> None:
        task = asyncio.create_task(self.ticker())
        self.tasks.add(task)

    async def on_shutdown(self, app: web.Application) -> None:
        for conn in list(self.streams):
            conn.subscriber.close(1001, "shutdown")
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def ticker(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            self.controller.tick()

    def spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    @web.middleware
    async def one_at_a_time(self, request: web.Request, handler: Handler) -> web.StreamResponse:
        """A controller may serve one request at a time (section 2). The mock
        queues them, and counts a client that sends in parallel."""
        if request.path == STREAM or request.path.startswith("/_mock/"):
            return await handler(request)
        self.stats.requests += 1
        self.stats.in_flight += 1
        self.stats.max_parallel = max(self.stats.max_parallel, self.stats.in_flight)
        self.stats.log.append(f"{request.method} {request.path}")
        try:
            async with self.lock:
                if self.request_delay_s:
                    await asyncio.sleep(self.request_delay_s)  # a slow, single-task device
                return await handler(request)
        finally:
            self.stats.in_flight -= 1

    # ----- authentication -------------------------------------------------------

    def principal(self, request: web.Request) -> Principal | None:
        """The request's credential, or None when it has no valid one."""
        if self.mode == "none":
            return Principal("none", ALL_SCOPES)
        header = request.headers.get("Authorization")
        if header is not None:
            scheme, _, value = header.partition(" ")
            if scheme.lower() != "bearer" or not value:
                return None
            token = self.auth.find_token(value.strip())
            return Principal("token", token.scopes, token=token) if token else None
        sid = request.cookies.get("serin_sid")
        csrf = self.auth.session(sid)
        if csrf is not None:
            return Principal("session", ALL_SCOPES, sid=sid, csrf=csrf)
        return None

    def require(self, request: web.Request, scope: str) -> Principal | web.Response:
        who = self.principal(request)
        if who is None:
            return problem(401, "authentication-required", "Authentication required")
        if scope not in who.scopes:
            return problem(403, "insufficient-scope", "Insufficient scope", required_scope=scope)
        if (
            who.kind == "session"
            and request.method != "GET"
            and request.headers.get("X-Serin-CSRF") != who.csrf
        ):
            return problem(403, "csrf-required", "A session must send X-Serin-CSRF")
        return who

    # ----- contract routes ------------------------------------------------------

    async def not_found(self, request: web.Request) -> web.Response:
        return problem(404, None, "Not found")

    async def get_common(self, request: web.Request) -> web.Response:
        who = self.require(request, "read")
        if isinstance(who, web.Response):
            return who
        return ok(self.controller.common())

    async def get_device(self, request: web.Request) -> web.Response:
        """6.1: the controller's health, an optional route. A fixture with
        no `health` member answers 404, as a controller without the route."""
        who = self.require(request, "read")
        if isinstance(who, web.Response):
            return who
        document = self.controller.health_doc()
        if document is None:
            return await self.not_found(request)
        if self.controller.health_unavailable:
            return problem(
                503,
                "device-unavailable",
                "The controller's health is not available now",
                headers={"Retry-After": "5"},
            )
        return ok(document)

    async def read_body(self, request: web.Request, members: tuple[str, ...]) -> JSON | None:
        """Exactly these members, each a string; None otherwise."""
        try:
            body = json.loads(await request.read() or b"null")
        except ValueError:
            return None
        if not isinstance(body, dict) or set(body) != set(members):
            return None
        if not all(isinstance(body[m], str) for m in members):
            return None
        return body

    async def command_body(self, request: web.Request) -> JSON | web.Response:
        """The three members of 10.1, checked; a Problem when malformed."""
        try:
            body = json.loads(await request.read() or b"null")
        except ValueError:
            body = None
        if not isinstance(body, dict) or set(body) != {"request_id", "kind", "value"}:
            return problem(400, "malformed-body", "Body must be request_id, kind and value")
        rid, kind, value = body["request_id"], body["kind"], body["value"]
        if not isinstance(rid, str) or not isinstance(kind, str) or not kind or len(kind) > 39:
            return problem(400, "malformed-body", "Malformed request id or kind")
        if kind == "setpoint_band":
            # S29, R8: exactly heat and cool, each decimal text (section 2).
            if (
                not isinstance(value, dict)
                or set(value) != {"heat", "cool"}
                or not all(isinstance(v, str) and DECIMAL.match(v) for v in value.values())
            ):
                return problem(400, "malformed-body", "setpoint_band takes {heat, cool} as text")
        elif not isinstance(value, str) or not value or len(value) > 39:
            return problem(400, "malformed-body", "Malformed value")
        if not REQUEST_ID.match(rid):
            return problem(400, None, "Malformed request id")
        return body

    def admission(
        self, rid: str, zone_id: str | None, unit: int | None, kind: str, value: Value
    ) -> web.Response | None:
        """Checks shared by both command routes (10.4); None when admissible."""
        c = self.controller
        if c.restarting:
            return problem(409, "device-restarting", "The controller is restarting",
                           request_id=rid)  # fmt: skip
        record = c.records.get(rid)
        if record is not None:
            if not record.same_request(zone_id, unit, kind, value):
                return problem(422, "request-id-reused", "Request id already used")
            if record.pending:
                return ok(record.pending_doc(), status=202)
            return ok(record.result(replayed=True))
        match = REQUEST_ID.match(rid)
        assert match is not None
        nonce, generation = match.group(1), int(match.group(2), 16)
        if nonce != c.boot_nonce or generation != c.generation:
            return problem(409, "stale-request-id", "Request id is no longer admissible")
        if c.running is not None:
            return problem(409, "command-busy", "Another command is running", request_id=rid)
        return None

    async def post_command(self, request: web.Request) -> web.Response:
        who = self.require(request, "control")
        if isinstance(who, web.Response):
            return who
        c = self.controller
        body = await self.command_body(request)
        if isinstance(body, web.Response):
            return body
        rid, kind, value = body["request_id"], body["kind"], body["value"]
        zone_id = request.match_info["zone_id"]
        if zone_id not in c.zones:
            return problem(404, "no-such-zone", "No such zone", zone=zone_id)
        answer = self.admission(rid, zone_id, None, kind, value)
        if answer is not None:
            return answer
        record = c.admit(zone_id, rid, kind, value)
        if kind not in ZONE_KINDS:
            c.refuse_at_once(record, "unsupported")
            return ok(record.result())
        self.spawn(c.run_command(record))
        return ok(record.pending_doc(), status=202)

    async def post_unit_command(self, request: web.Request) -> web.Response:
        """10.8: the filter reset, the route's only kind."""
        who = self.require(request, "control")
        if isinstance(who, web.Response):
            return who
        c = self.controller
        body = await self.command_body(request)
        if isinstance(body, web.Response):
            return body
        rid, kind, value = body["request_id"], body["kind"], body["value"]
        try:
            addr = int(request.match_info["addr"])
        except ValueError:
            addr = -1
        if not 0 <= addr <= 255:
            return problem(400, None, "Malformed unit command path")
        if not isinstance(value, str):
            return problem(400, "malformed-body", "Malformed unit command body")
        # No 404 for an unknown unit: the gate answers for it (10.8).
        answer = self.admission(rid, None, addr, kind, value)
        if answer is not None:
            return answer
        record = c.admit(None, rid, kind, value, unit=addr)
        if kind not in UNIT_KINDS:
            c.refuse_at_once(record, "unsupported")  # a stored not_sent, answered at once
            return ok(record.result())
        self.spawn(c.run_command(record))
        return ok(record.pending_doc(), status=202)

    async def get_command(self, request: web.Request) -> web.Response:
        who = self.require(request, "read")
        if isinstance(who, web.Response):
            return who
        c = self.controller
        rid = request.match_info["request_id"]
        match = REQUEST_ID.match(rid)
        if not match:
            return problem(400, None, "Malformed request id")
        record = c.records.get(rid)
        if record is None or record.zone_id != request.match_info["zone_id"]:
            if match.group(1) != c.boot_nonce or int(match.group(2), 16) != c.generation:
                return problem(409, "stale-request-id", "Request id is no longer admissible")
            return problem(404, "no-such-request", "No such request")
        if record.pending:
            return ok(record.pending_doc(), status=202)
        return ok(record.result(replayed=True))

    async def get_unit_command(self, request: web.Request) -> web.Response:
        """10.8: the unit route's read-back, keyed by the query's unit, kind, value."""
        who = self.require(request, "read")
        if isinstance(who, web.Response):
            return who
        c = self.controller
        rid = request.match_info["request_id"]
        query = request.query
        if not all(query.get(k) for k in ("unit", "kind", "value")):
            return problem(400, None, "Missing required query parameter")
        try:
            addr = int(query["unit"])
        except ValueError:
            addr = -1
        if not 0 <= addr <= 255:
            return problem(400, None, "unit out of range")
        match = REQUEST_ID.match(rid)
        if not match:
            return problem(400, None, "Malformed request id")
        record = c.records.get(rid)
        if record is None:
            if match.group(1) != c.boot_nonce or int(match.group(2), 16) != c.generation:
                return problem(409, "stale-request-id", "Request id is no longer admissible")
            return problem(404, "no-such-request", "No such request")
        if not record.same_request(None, addr, query["kind"], query["value"]):
            return problem(422, "request-id-reused", "Request id used for another command")
        if record.pending:
            return ok(record.pending_doc(), status=202)
        return ok(record.result(replayed=True))

    async def clear_issue(self, request: web.Request) -> web.Response:
        who = self.require(request, "respond")
        if isinstance(who, web.Response):
            return who
        def_ = request.match_info["def"]
        try:
            subject = int(request.match_info["subject"])
        except ValueError:
            return problem(400, None, "Malformed subject")
        if def_ not in KNOWN_DEFS and def_ not in (self.controller.controller_issue_defs or []):
            return problem(404, "no-such-condition", "No such condition")
        issue = self.controller.issues.get((def_, subject))
        if issue is None:
            return problem(404, "no-such-condition", "No such condition")
        if def_ != "unit_fault_recorded":
            return problem(409, "verb-not-legal", "This issue is not cleared by a person")
        if issue.state != "present":
            return problem(409, "wrong-state", "The issue is not present")
        self.controller.clear_issue(def_, subject)
        self.controller.seq += 1
        return ok({"cleared": True, "seq": (self.controller.epoch << 32) | self.controller.seq})

    # ----- token mode: sign in, tokens ------------------------------------------

    def host_allowed(self, request: web.Request) -> bool:
        host = (request.host or "").rsplit(":", 1)[0].strip("[]").lower().rstrip(".")
        sock = request.transport.get_extra_info("sockname") if request.transport else None
        local = sock[0] if sock else None
        name = self.controller.dhcp_hostname.lower()
        return host in {local, name, f"{name}.local"}

    async def login(self, request: web.Request) -> web.Response:
        raw = await request.read()
        if self.auth.password is None:
            if not self.host_allowed(request):
                return problem(421, "host-not-recognized", "Host not recognized")
            if raw:
                try:
                    json.loads(raw)
                except ValueError:
                    return problem(400, "malformed-body", "Body is not JSON")
            return self.session_answer()
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("password"), str):
            # An empty or unreadable attempt never feeds the limit (section 5.2).
            return problem(400, "malformed-body", "A password is required")
        wait = self.auth.limited()
        if wait is not None:
            return problem(
                429, "rate-limited", "Too many sign-in attempts",
                headers={"Retry-After": str(max(1, int(wait) + 1))},
            )  # fmt: skip
        if not self.auth.check_password(body["password"]):
            return problem(401, "bad-credentials", "Wrong password")
        return self.session_answer()

    def session_answer(self) -> web.Response:
        sid, csrf = self.auth.open_session()
        response = ok(
            {
                "csrf": csrf,
                "client": f"c{len(self.auth.sessions)}",
                "password_set": self.auth.password is not None,
                "prefs": {},
            }
        )
        response.set_cookie(
            "serin_sid", sid, httponly=True, samesite="Strict", path="/", max_age=15552000
        )
        return response

    async def mint_token(self, request: web.Request) -> web.Response:
        who = self.require(request, "admin")
        if isinstance(who, web.Response):
            return who
        body = await self.read_body(request, ("name", "scopes"))
        if body is None:
            return problem(400, "malformed-body", "Body must be name and scopes")
        if not TOKEN_NAME.match(body["name"]):
            return problem(
                400, "invalid-token-name", "Invalid token name", why="1-32 of A-Za-z0-9._-"
            )
        scopes = parse_scopes(body["scopes"])
        if scopes is None:
            return problem(
                400, "invalid-token-scopes", "Invalid scopes", why="space-separated scopes"
            )
        if body["name"] in self.auth.tokens:
            return problem(409, "token-name-in-use", "A token with that name exists")
        if len(self.auth.tokens) >= MAX_TOKENS:
            return problem(507, "token-store-full", "No room for another token")
        token = self.auth.mint(body["name"], scopes, self.controller.now_us())
        return ok(
            {
                "name": token.name,
                "scopes": " ".join(s for s in ("read", "respond", "control", "admin")
                                   if s in token.scopes),
                "created_us": token.created_us,
                "created_epoch": self.controller.epoch,
                "value": token.value,
                "shown_once": True,
            },
            status=201,
        )  # fmt: skip

    async def logout(self, request: web.Request) -> web.Response:
        who = self.principal(request)
        if who is None or who.kind != "session" or who.sid is None:
            return problem(401, "authentication-required", "No session")
        if request.headers.get("X-Serin-CSRF") != who.csrf:
            return problem(403, "csrf-required", "A session must send X-Serin-CSRF")
        self.auth.close_session(who.sid)
        self.controller.revoke_subscribers(lambda cred: cred == f"session:{who.sid}")
        return web.Response(status=204)

    async def delete_token(self, request: web.Request) -> web.Response:
        """DELETE /api/v1/tokens/{name}: the flow's own leftover token (R4)."""
        who = self.require(request, "admin")
        if isinstance(who, web.Response):
            return who
        name = request.match_info["name"]
        if name not in self.auth.tokens:
            return problem(404, "no-such-token", "Unknown token")
        self.revoke_token(name)
        return web.Response(status=204)

    async def revoke_own_token(self, request: web.Request) -> web.Response:
        # S5: only a bearer token; a session alone is 403 token-required.
        if "Authorization" not in request.headers:
            if self.auth.session(request.cookies.get("serin_sid")) is not None:
                return problem(403, "token-required", "This route revokes only a token")
            return problem(401, "authentication-required", "A bearer token is required")
        who = self.principal(request)
        if who is None or who.token is None:
            return problem(401, "authentication-required", "Unknown token")
        self.revoke_token(who.token.name)
        return web.Response(status=204)

    def revoke_token(self, name: str) -> None:
        self.auth.revoke(name)
        self.controller.revoke_subscribers(lambda cred: cred == f"token:{name}")

    # ----- the stream -----------------------------------------------------------

    async def stream(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("Upgrade", "").lower() != "websocket":
            return problem(426, None, "Upgrade Required", headers={"Upgrade": "websocket"})
        ws = web.WebSocketResponse(protocols=("serin.v1",), max_msg_size=768)
        await ws.prepare(request)
        who = self.principal(request)
        if who is None:
            await ws.close(code=4002, message=b"authentication-required")
            return ws
        if "read" not in who.scopes:
            await ws.close(code=4003, message=b"insufficient-scope")
            return ws
        if request.query_string:
            await ws.close(code=1008, message=b"protocol-misuse")  # S14
            return ws
        places = self.token_places if who.kind in ("token", "none") else SESSION_PLACES
        if sum(1 for s in self.streams if s.kind == who.kind) >= places:
            await ws.close(code=1013, message=b"temporary-reduced-capacity")
            return ws
        credential = None
        if who.token is not None:
            credential = f"token:{who.token.name}"
        elif who.sid is not None:
            credential = f"session:{who.sid}"
        subscriber = Subscriber(credential)
        conn = StreamConn(subscriber, ws, request, who.kind)
        self.streams.append(conn)
        self.controller.attach(subscriber)
        writer = asyncio.create_task(self.write_loop(conn))
        beat = asyncio.create_task(self.heartbeats(subscriber))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and self.accepted_client_message(msg.data):
                    continue  # S15: serin-multi's subscriptions are accepted and ignored
                subscriber.close(1008, "protocol-misuse")
                break
        finally:
            self.controller.detach(subscriber)
            if conn in self.streams:
                self.streams.remove(conn)
            beat.cancel()
            subscriber.queue.put_nowait(None)
            with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                await writer
        return ws

    @staticmethod
    def accepted_client_message(data: str) -> bool:
        try:
            body = json.loads(data)
        except ValueError:
            return False
        return (
            isinstance(body, dict)
            and len(body) == 1
            and next(iter(body)) in ("exchange", "bus_activity")
            and isinstance(next(iter(body.values())), bool)
        )

    async def write_loop(self, conn: StreamConn) -> None:
        n = 0
        sub, ws = conn.subscriber, conn.ws
        while True:
            message = await sub.queue.get()
            if message is None:
                if sub.abort and conn.request.transport is not None:
                    conn.request.transport.abort()
                elif sub.close_code is not None and not ws.closed:
                    await ws.close(code=sub.close_code, message=sub.close_reason.encode())
                elif not ws.closed:
                    await ws.close(code=1001, message=b"shutdown")
                return
            if ws.closed:
                return
            n += 1
            if self.skip_next_n:
                self.skip_next_n = False
                n += 1
            framed = {"t": message["t"], "n": n}
            framed.update((k, v) for k, v in message.items() if k != "t")
            await ws.send_str(json.dumps(framed, separators=(",", ":")))

    async def heartbeats(self, sub: Subscriber) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_s)
            sub.send(self.controller.msg_boundary("heartbeat"))

    # ----- test hooks -----------------------------------------------------------

    async def hook_txt(self, request: web.Request) -> web.Response:
        return ok({"txt": self.controller.txt(), "dhcp_hostname": self.controller.dhcp_hostname})

    async def hook_stats(self, request: web.Request) -> web.Response:
        return ok(
            {
                "requests": self.stats.requests,
                "max_parallel": self.stats.max_parallel,
                "streams": len(self.streams),
                "log": self.stats.log[-50:],
            }
        )

    async def hook(self, request: web.Request) -> web.Response:
        name = request.match_info["hook"]
        try:
            body: JSON = json.loads(await request.read() or b"{}")
        except ValueError:
            return problem(400, None, "Hook body is not JSON")
        action = HOOKS.get(name)
        if action is None:
            return problem(404, None, f"No hook {name}")
        try:
            result = action(self, body)
        except KeyError as err:
            return problem(400, None, f"Hook {name}: {err}")
        return ok(result or {})


def hook_reach(mock: MockServer, body: JSON) -> JSON | None:
    mock.controller.set_reach(int(body["unit"]), body.get("reach", "unreachable"))
    return None


def hook_bus(mock: MockServer, body: JSON) -> JSON | None:
    mock.controller.set_bus(body.get("bus", "down"))
    return None


def hook_drop(mock: MockServer, body: JSON) -> JSON | None:
    for conn in list(mock.streams):
        conn.subscriber.drop()
    return {"dropped": len(mock.streams)}


def hook_skip(mock: MockServer, body: JSON) -> JSON | None:
    mock.skip_next_n = True
    return None


def hook_revoke(mock: MockServer, body: JSON) -> JSON | None:
    """Revoke every token, as a password change does."""
    for name in list(mock.auth.tokens):
        mock.revoke_token(name)
    return None


def hook_password(mock: MockServer, body: JSON) -> JSON | None:
    mock.auth.set_password(body.get("password"))
    mock.controller.revoke_subscribers(lambda cred: cred is not None)
    return None


def hook_constraint(mock: MockServer, body: JSON) -> JSON | None:
    mock.controller.replace_constraint(body["target"], body["id"], body["element"])
    return {"crev": mock.controller.crev}


def hook_update(mock: MockServer, body: JSON) -> JSON | None:
    version = body.get("available_version")
    mock.controller.set_update("available" if version else "current", version)
    return {"crev": mock.controller.crev}


def hook_obs(mock: MockServer, body: JSON) -> JSON | None:
    mock.controller.set_reading(int(body["unit"]), body["key"], str(body["value"]))
    return None


def hook_reading_polled(mock: MockServer, body: JSON) -> JSON | None:
    mock.controller.set_polled(int(body["unit"]), body["key"], bool(body.get("polled", True)))
    return {"crev": mock.controller.crev}


def hook_reading_add(mock: MockServer, body: JSON) -> JSON | None:
    mock.controller.add_described(
        int(body["unit"]), body["key"], bool(body.get("polled", True)), body.get("description")
    )
    return {"crev": mock.controller.crev}


def hook_reading_remove(mock: MockServer, body: JSON) -> JSON | None:
    mock.controller.remove_described(int(body["unit"]), body["key"])
    return {"crev": mock.controller.crev}


def hook_unconfirm(mock: MockServer, body: JSON) -> JSON | None:
    mock.controller.unconfirm_next = True
    return None


def hook_drop_refused(mock: MockServer, body: JSON) -> JSON | None:
    """Skip the next `count` refused messages, as a full refusal ring does (S23)."""
    mock.controller.drop_refused = int(body.get("count", 1))
    return None


def hook_roll(mock: MockServer, body: JSON) -> JSON | None:
    mock.controller.roll_generation()
    return {"adm": mock.controller.adm()}


def hook_fault(mock: MockServer, body: JSON) -> JSON | None:
    unit = mock.controller.units[int(body["unit"])]
    code = str(body["code"])
    mock.controller.set_reading(unit.addr, "fault", code)
    mock.controller.raise_issue("unit_fault_recorded", unit.addr, fault_code=code)  # S28
    return None


def hook_health(mock: MockServer, body: JSON) -> JSON | None:
    """Another health document (6.1), as after a restart; `null` stops the
    route. `unavailable` makes it answer 503 until set false."""
    if "health" in body:
        mock.controller.set_health(body["health"])
    if "unavailable" in body:
        mock.controller.health_unavailable = bool(body["unavailable"])
    return None


HOOKS: dict[str, Callable[[MockServer, JSON], JSON | None]] = {
    "reach": hook_reach,
    "bus": hook_bus,
    "stream/drop": hook_drop,
    "stream/skip": hook_skip,
    "tokens/revoke": hook_revoke,
    "password": hook_password,
    "constraint": hook_constraint,
    "update": hook_update,
    "obs": hook_obs,
    "reading/polled": hook_reading_polled,
    "reading/add": hook_reading_add,
    "reading/remove": hook_reading_remove,
    "unconfirm-next": hook_unconfirm,
    "stream/drop-refused": hook_drop_refused,
    "generation/roll": hook_roll,
    "fault": hook_fault,
    "health": hook_health,
}


@dataclass
class RunningMock:
    """A mock listening on a TCP port."""

    server: MockServer
    runner: web.AppRunner
    host: str
    port: int

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def controller(self) -> Controller:
        return self.server.controller

    async def close(self) -> None:
        await self.runner.cleanup()


async def start_mock(
    fixture: str | JSON = "hub",
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    heartbeat_s: float = 30.0,
    generation_s: float = 300.0,
    command_delay_s: float = 0.2,
    token_places: int = 2,
    request_delay_s: float = 0.0,
    auth: str | None = None,
    password: str | bool | None = True,
) -> RunningMock:
    """Start a mock controller from a fixture name, path or expanded fixture.

    `auth` overrides the fixture's mode. `password` overrides its password:
    a string, None for a password-free controller, True to keep the
    fixture's (or none in mode `none`)."""
    data = dict(fixture) if isinstance(fixture, dict) else load_fixture(fixture)
    if auth is not None:
        data["auth"] = auth
    if data["auth"] == "none":
        data["password"] = None
    elif password is not True:
        data["password"] = password
    server = MockServer(
        data,
        heartbeat_s=heartbeat_s,
        generation_s=generation_s,
        command_delay_s=command_delay_s,
        token_places=token_places,
        request_delay_s=request_delay_s,
    )
    runner = web.AppRunner(server.app, handle_signals=False, shutdown_timeout=1.0)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    server_obj: Any = site._server  # aiohttp keeps the bound socket here
    sockets = server_obj.sockets if server_obj else ()
    bound = sockets[0].getsockname()[1] if sockets else port
    return RunningMock(server, runner, host, int(bound))
