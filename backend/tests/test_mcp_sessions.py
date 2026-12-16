"""The IND Money MCP call path, against a real (local) MCP server.

Every other test stubs the transport above `tools.ind_money._call_mcp_tool`, so
nothing else can see how many HTTP round trips a tool call costs. That number is
the whole latency story for a source that sits ~200 ms away from the backend
(IND Money's origin is in India; the Space is in AWS us-east-1):

- the one-shot path paid **6** HTTP requests per call (initialize, initialized,
  GET stream, tools/call, tools/list, DELETE), 5 of them sequential;
- a reused session pays **1** (`tools.mcp_sessions`).

These tests pin that count, and the isolation rules that make reuse safe: a
session is only ever used for the user *and* the token it was opened with.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections import Counter

import httpx
import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP

from tools import ind_money, mcp_sessions


class _Recorder:
    """ASGI wrapper: records (HTTP method, JSON-RPC method, bearer) per request."""

    def __init__(self, app) -> None:
        self.app = app
        self.requests: list[tuple[str, str, str]] = []
        self.seen_sessions: set[str] = set()
        self.rejected: set[str] = set()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        body, messages, more = b"", [], scope["method"] == "POST"
        while more:
            message = await receive()
            messages.append(message)
            body += message.get("body", b"")
            more = message.get("more_body", False)
        rpc = json.loads(body).get("method", "") if body else ""
        self.requests.append((scope["method"], rpc, headers.get("authorization", "")))
        session_id = headers.get("mcp-session-id")
        if session_id:
            self.seen_sessions.add(session_id)
        if session_id in self.rejected:
            # What a server does with a session it no longer knows (restart,
            # expiry): 404, which the SDK reports as "session terminated".
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        replay = iter(messages)

        async def receive_again():
            return next(replay, None) or await receive()

        return await self.app(scope, receive_again if messages else receive, send)

    def forget_sessions(self) -> None:
        """Forget every session issued so far, as a restarted server would."""
        self.rejected |= self.seen_sessions

    def tool_calls(self) -> list[str]:
        return [bearer for method, rpc, bearer in self.requests if rpc == "tools/call"]


@pytest.fixture(scope="module")
def server():
    mcp = FastMCP("test-ind-money", stateless_http=False)

    @mcp.tool()
    def networth_snapshot() -> dict:
        return {"result": json.dumps({"total_networth": 1})}

    @mcp.tool()
    async def slow_snapshot() -> dict:
        await asyncio.sleep(0.3)
        return {"result": json.dumps({"total_networth": 2})}

    recorder = _Recorder(mcp.streamable_http_app())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(recorder, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not srv.started and time.time() < deadline:
        time.sleep(0.02)
    yield recorder, f"http://127.0.0.1:{port}/mcp"
    srv.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def mcp_url(server, monkeypatch):
    recorder, url = server
    recorder.requests.clear()
    monkeypatch.setenv("IND_MONEY_MCP_URL", url)
    monkeypatch.delenv(mcp_sessions.REUSE_ENV, raising=False)
    return recorder


@pytest.fixture(autouse=True)
async def _close_pool():
    yield
    await mcp_sessions.aclose_all()


async def _call(user: str, token: str):
    return await ind_money._call_mcp_tool("networth_snapshot", token=token, owner=user)


async def test_a_reused_session_costs_one_http_request_per_call(mcp_url):
    assert await _call("user-a", "token-a") == {"total_networth": 1}
    opened = len(mcp_url.requests)
    # Session setup: initialize, initialized, the call and one tools/list —
    # against the one-shot path's 6. The optional standalone GET stream is
    # never opened (it is answered locally), so it cannot turn into a
    # reconnect loop against the vendor on a long-lived session.
    assert opened <= 4
    assert not [r for r in mcp_url.requests if r[0] == "GET"]
    await _call("user-a", "token-a")
    await _call("user-a", "token-a")
    later = mcp_url.requests[opened:]
    assert [(m, rpc) for m, rpc, _ in later] == [("POST", "tools/call")] * 2


async def test_concurrent_first_calls_open_one_session(mcp_url):
    await asyncio.gather(*(_call("user-a", "token-a") for _ in range(4)))
    counts = Counter(rpc for _, rpc, _ in mcp_url.requests)
    assert counts["initialize"] == 1
    assert counts["tools/call"] == 4


async def test_a_session_is_never_shared_between_users(mcp_url):
    await _call("user-a", "token-a")
    await _call("user-b", "token-b")
    await _call("user-a", "token-a")
    # Every call went out under its own caller's bearer — never the other's.
    assert mcp_url.tool_calls() == ["Bearer token-a", "Bearer token-b", "Bearer token-a"]
    assert Counter(rpc for _, rpc, _ in mcp_url.requests)["initialize"] == 2
    assert mcp_sessions.pool_size("user-a") == 1 and mcp_sessions.pool_size("user-b") == 1


async def test_a_new_token_retires_the_users_old_session(mcp_url):
    await _call("user-a", "token-old")
    await _call("user-a", "token-new")
    assert mcp_url.tool_calls() == ["Bearer token-old", "Bearer token-new"]
    assert mcp_sessions.pool_size("user-a") == 1


async def test_evicting_a_user_closes_their_sessions(mcp_url):
    from api.routes.portfolio import evict_connector

    await _call("user-a", "token-a")
    await _call("user-b", "token-b")
    evict_connector("user-a")  # unlink, relink and DELETE /account all call this
    assert mcp_sessions.pool_size("user-a") == 0
    assert mcp_sessions.pool_size("user-b") == 1


async def test_a_dead_reused_session_is_retried_once_on_a_fresh_one(mcp_url):
    """A server restart or session expiry must cost one reconnect, not an error."""
    await _call("user-a", "token-a")
    mcp_url.forget_sessions()
    assert await _call("user-a", "token-a") == {"total_networth": 1}
    counts = Counter(rpc for _, rpc, _ in mcp_url.requests)
    assert counts["initialize"] == 2
    # The rejected call plus the retried one: nothing was called twice silently.
    assert counts["tools/call"] == 3


async def test_a_session_dropped_server_side_is_replaced_transparently(mcp_url):
    await _call("user-a", "token-a")
    [stale] = mcp_sessions._POOL.values()
    stale.client.call_tool = _fail_once(stale.client.call_tool)
    assert await _call("user-a", "token-a") == {"total_networth": 1}
    assert Counter(rpc for _, rpc, _ in mcp_url.requests)["initialize"] == 2


def _fail_once(real):
    from mcp.shared.exceptions import McpError
    from mcp.types import CONNECTION_CLOSED, ErrorData

    state = {"failed": False}

    async def call_tool(*args, **kwargs):
        if not state["failed"]:
            state["failed"] = True
            raise McpError(ErrorData(code=CONNECTION_CLOSED, message="Connection closed"))
        return await real(*args, **kwargs)

    return call_tool


async def test_an_idle_session_closes_itself_and_is_reopened(mcp_url, monkeypatch):
    monkeypatch.setattr(mcp_sessions, "IDLE_SECONDS", 0.1)
    await _call("user-a", "token-a")
    await asyncio.sleep(0.5)
    assert mcp_sessions.pool_size() == 0
    assert await _call("user-a", "token-a") == {"total_networth": 1}
    assert Counter(rpc for _, rpc, _ in mcp_url.requests)["initialize"] == 2


async def test_calls_racing_an_idle_close_never_fail(mcp_url, monkeypatch):
    """A session closing on idle is unusable before it starts closing."""
    monkeypatch.setattr(mcp_sessions, "IDLE_SECONDS", 0.05)
    for i in range(25):
        assert await _call("user-a", "token-a") == {"total_networth": 1}
        await asyncio.sleep(0.01 * (i % 8))


async def _slow(user: str, token: str):
    return await ind_money._call_mcp_tool("slow_snapshot", token=token, owner=user)


async def test_a_new_token_lets_the_old_sessions_calls_finish(mcp_url):
    await _call("user-a", "token-old")
    in_flight = asyncio.ensure_future(_slow("user-a", "token-old"))
    await asyncio.sleep(0.1)
    assert await _call("user-a", "token-new") == {"total_networth": 1}
    assert await in_flight == {"total_networth": 2}
    await asyncio.sleep(0.3)
    assert mcp_sessions.pool_size("user-a") == 1


async def test_an_evicted_users_call_is_not_retried_into_a_new_session(mcp_url):
    from api.routes.portfolio import evict_connector

    await _call("user-a", "token-a")
    in_flight = asyncio.ensure_future(_slow("user-a", "token-a"))
    await asyncio.sleep(0.1)
    evict_connector("user-a")
    with pytest.raises(Exception):
        await in_flight
    assert mcp_sessions.pool_size("user-a") == 0
    assert Counter(rpc for _, rpc, _ in mcp_url.requests)["initialize"] == 1


async def test_the_kill_switch_restores_the_one_shot_path(mcp_url, monkeypatch):
    monkeypatch.setenv(mcp_sessions.REUSE_ENV, "0")
    await _call("user-a", "token-a")
    await _call("user-a", "token-a")
    counts = Counter(rpc for _, rpc, _ in mcp_url.requests)
    assert counts["initialize"] == 2 and counts["tools/call"] == 2
    assert mcp_sessions.pool_size() == 0


def test_app_shutdown_closes_pooled_sessions(monkeypatch) -> None:
    """The app lifespan hands every pooled MCP session to `aclose_all` on shutdown."""
    from fastapi.testclient import TestClient

    import api.main as main
    from tools import mcp_sessions

    calls: list[bool] = []

    async def fake_aclose_all(timeout: float = 5.0) -> None:
        calls.append(True)

    monkeypatch.setattr(mcp_sessions, "aclose_all", fake_aclose_all)
    with TestClient(main.app):
        assert calls == []
    assert calls == [True]


async def test_closing_a_session_leaves_no_pending_tools_listing(mcp_url, monkeypatch):
    """The tools/list prefetch task ends with its session, even if it is still waiting."""
    started: list[asyncio.Task] = []

    async def stuck_prefetch(client) -> None:
        started.append(asyncio.current_task())
        await asyncio.Event().wait()

    monkeypatch.setattr(mcp_sessions._Session, "_prefetch_tools", staticmethod(stuck_prefetch))
    await _call("user-a", "token-a")
    [session] = mcp_sessions._POOL.values()
    [listing] = started
    assert not listing.done()
    mcp_sessions.close_sessions("user-a")
    await asyncio.wait_for(session.task, timeout=5)
    assert listing.cancelled()
    assert session._listing is None


async def test_shutdown_leaves_no_pending_tools_listing(mcp_url, monkeypatch):
    started: list[asyncio.Task] = []

    async def stuck_prefetch(client) -> None:
        started.append(asyncio.current_task())
        await asyncio.Event().wait()

    monkeypatch.setattr(mcp_sessions._Session, "_prefetch_tools", staticmethod(stuck_prefetch))
    await _call("user-a", "token-a")
    await _call("user-b", "token-b")
    await mcp_sessions.aclose_all()
    assert len(started) == 2 and all(t.cancelled() for t in started)


def test_the_session_client_honours_proxy_env(monkeypatch) -> None:
    """HTTP(S)_PROXY and NO_PROXY apply to pooled sessions, as to the SDK's default client."""
    for name in ("ALL_PROXY", "all_proxy", "http_proxy", "https_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("NO_PROXY", "bypass.example")

    async def check() -> None:
        client = mcp_sessions._client_factory()
        try:
            proxied = client._transport_for_url(httpx.URL("https://mcp.indmoney.com/mcp"))
            direct = client._transport_for_url(httpx.URL("https://bypass.example/mcp"))
            assert proxied is not client._transport
            assert proxied._pool._proxy_url.host == b"proxy.internal"
            assert direct is client._transport
            # The standalone GET stream is still answered locally.
            assert (await client.get("https://mcp.indmoney.com/mcp")).status_code == 405
        finally:
            await client.aclose()

    asyncio.run(check())
