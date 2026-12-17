"""Reusable IND Money MCP sessions, one per (user, access token).

Why this exists (latency; the count is pinned by `tests/test_mcp_sessions.py`): the MCP
streamable-HTTP client opens a *session* before it can call a tool, and the
old call path opened and tore down a fresh one for every single call:

    POST initialize -> POST notifications/initialized -> POST tools/call
    -> POST tools/list (output-schema cache, refilled per session) -> DELETE

That is five sequential HTTP round trips (plus a concurrent GET stream) for one
tool call, and every one of them crosses from the Space (AWS us-east-1) to IND
Money's origin in India, ~200 ms each. Keeping the session open makes the
second and later calls one round trip each.

The rules that keep this from becoming a shared credential:

- **Keyed by the owner's user id and their access token.** A session is opened
  with exactly one bearer and is only ever handed back to a caller presenting
  that same user id *and* that same token. There is no lookup by anything less.
- **A new token retires the old sessions** for that owner (hourly refresh,
  relink), and `close_sessions(user_id)` drops every session for a user — wired
  into `evict_connector`, which unlink, the OAuth callback and `DELETE
  /account` already call.
- **Bounded.** A session closes itself after `IDLE_SECONDS` without a call, and
  the pool never holds more than `POOL_MAX` sessions (oldest-idle closed first).
- **Same answers, same errors.** Only the transport is reused; every call still
  goes to the server and the SDK still validates the result against the tool's
  output schema. A *reused* session that turns out to be dead (server restarted,
  session expired, connection dropped) is discarded and the call is retried
  once on a fresh session — exactly what the old path did for every call. A
  failure on a fresh session is raised as before.
- **Kill switch.** `IND_MONEY_MCP_SESSION_REUSE=0` restores the one-shot path.

Each session lives inside one dedicated asyncio task, because the SDK's
transport is a set of anyio context managers that must be entered and exited
in the same task; request tasks only send requests through it.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from typing import Any, Optional

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED

log = logging.getLogger(__name__)

#: Seconds a session may sit unused before it closes itself. One dashboard open
#: (summary, holdings walk, overview, opportunistic capture) finishes well inside
#: this; a reader who comes back later pays one fresh handshake, as before.
IDLE_SECONDS = 120.0

#: Upper bound on open sessions in the process (each holds a TCP connection or
#: two to the MCP server). Over it, the least recently used idle one is closed.
POOL_MAX = 256

REUSE_ENV = "IND_MONEY_MCP_SESSION_REUSE"


def reuse_enabled() -> bool:
    return (os.environ.get(REUSE_ENV) or "1").strip().lower() not in ("0", "false", "no", "off")


def _token_digest(token: Optional[str]) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


class _NoStandaloneStreamClient(httpx.AsyncClient):
    """Answers the client's optional standalone GET stream locally with a 405.

    The streamable-HTTP spec lets a client open a GET SSE stream for
    server-initiated messages; it is optional ("MAY"), and nothing here uses
    server-initiated messages. On a long-lived session it is a liability: if the
    server ends that stream normally the SDK reconnects about once a second for
    the session's whole life. A 405 is what a server without the stream answers,
    and the SDK stops after two tries — without any request leaving the process.

    Done in ``send`` rather than with a custom transport: passing ``transport=``
    makes httpx ignore HTTP(S)_PROXY / ALL_PROXY / NO_PROXY, and this client
    must route exactly as the SDK's default one does.
    """

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(405, request=request)
        return await super().send(request, **kwargs)


def _client_factory(
    headers: Optional[dict] = None,
    timeout: Optional[httpx.Timeout] = None,
    auth: Optional[httpx.Auth] = None,
) -> httpx.AsyncClient:
    """`mcp`'s default client (same redirects, timeouts and env proxies), minus the GET stream."""
    kwargs: dict[str, Any] = {
        "follow_redirects": True,
        "timeout": timeout if timeout is not None else httpx.Timeout(30, read=300),
    }
    if headers is not None:
        kwargs["headers"] = headers
    if auth is not None:  # pragma: no cover - never passed here
        kwargs["auth"] = auth
    return _NoStandaloneStreamClient(**kwargs)


class _Session:
    """One open MCP session, owned by its own task.

    Two ways to end it. **Retire** (a newer token, the pool cap, a dead-looking
    session): no new calls are handed to it, and it closes once its in-flight
    calls finish. **Close** (the user was evicted — unlink, relink, account
    deletion): it ends now, and a call it was running is not retried.
    """

    def __init__(self, url: str, token: Optional[str], owner: Optional[str]) -> None:
        self.url = url
        self.owner = owner
        self.digest = _token_digest(token)
        self.loop = asyncio.get_running_loop()
        self.client: Optional[ClientSession] = None
        self.error: Optional[BaseException] = None
        self.ready = asyncio.Event()
        self.closed = False
        self.evicted = False
        self.retiring = False
        self.inflight = 0
        self.last_used = time.monotonic()
        self._wake = asyncio.Event()
        self._listing: Optional[asyncio.Task] = None
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.task = asyncio.create_task(self._run(), name="ind-money-mcp-session")

    async def _run(self) -> None:
        try:
            async with streamablehttp_client(
                self.url, headers=self._headers, httpx_client_factory=_client_factory
            ) as (read, write, _):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    # The SDK lists the server's tools after a session's first
                    # call (to validate results against their output schemas)
                    # and waits for it. Asking now, alongside that first call
                    # instead of after it, takes one round trip off a cold call;
                    # the request count is unchanged.
                    self._listing = asyncio.create_task(self._prefetch_tools(client))
                    self.client = client
                    self.ready.set()
                    try:
                        while not self.evicted:
                            idle = time.monotonic() - self.last_used
                            if self.inflight == 0 and (self.retiring or idle >= IDLE_SECONDS):
                                # Unusable *before* the exit below awaits the DELETE,
                                # so no call is handed a session that is closing.
                                self.retiring = True
                                break
                            self._wake.clear()
                            try:
                                await asyncio.wait_for(
                                    self._wake.wait(), timeout=max(0.05, IDLE_SECONDS - idle)
                                )
                            except asyncio.TimeoutError:
                                pass
                    finally:
                        await self._stop_listing()
        except asyncio.CancelledError:
            self.error = self.error or ConnectionError("MCP session cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced to the waiting callers
            self.error = exc
        finally:
            self.closed = True
            self.client = None
            self.ready.set()
            _forget(self)

    async def _stop_listing(self) -> None:
        """Cancel the tools/list prefetch if it is still running, and wait for it.

        It must end inside the `ClientSession` it was sent on; left running it
        would outlive the session (and, on shutdown, the event loop).
        """
        listing, self._listing = self._listing, None
        if listing is not None and not listing.done():
            listing.cancel()
            # `wait` (not `await listing`) so the listing's own cancellation is
            # not mistaken for this task being cancelled, and vice versa.
            await asyncio.wait({listing})

    @staticmethod
    async def _prefetch_tools(client: ClientSession) -> None:
        try:
            await client.list_tools()
        except Exception:  # noqa: BLE001 - the SDK lists again on demand
            log.debug("MCP tools/list prefetch failed", exc_info=True)

    def retire(self) -> None:
        self.retiring = True
        self._wake.set()

    def close(self) -> None:
        self.evicted = True
        self.retiring = True
        self._wake.set()

    def release(self) -> None:
        self.inflight -= 1
        self.last_used = time.monotonic()
        if self.inflight == 0:
            self._wake.set()


_POOL: dict[tuple[str, Optional[str], str], _Session] = {}


def _key(s: _Session) -> tuple[str, Optional[str], str]:
    return (s.url, s.owner, s.digest)


def _forget(s: _Session) -> None:
    if _POOL.get(_key(s)) is s:
        _POOL.pop(_key(s), None)


def _usable(s: _Session) -> bool:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover - always called from a coroutine
        return False
    return not s.closed and not s.retiring and s.loop is loop


def _make_room() -> None:
    if len(_POOL) < POOL_MAX:
        return
    idle = sorted((s for s in _POOL.values() if s.inflight == 0), key=lambda s: s.last_used)
    for s in idle[: max(1, len(_POOL) - POOL_MAX + 1)]:
        _POOL.pop(_key(s), None)
        s.retire()


def _checkout(url: str, token: Optional[str], owner: Optional[str]) -> tuple[_Session, bool]:
    """The open session for exactly this (url, owner, token), or a new one."""
    key = (url, owner, _token_digest(token))
    s = _POOL.get(key)
    if s is not None and not _usable(s):
        _POOL.pop(key, None)
        if s.loop is asyncio.get_running_loop():
            s.retire()
        s = None
    reused = s is not None
    if s is None:
        # A different token for the same owner means the old one was refreshed
        # or replaced: its sessions must not outlive it.
        for other_key, other in list(_POOL.items()):
            if other.url == url and other.owner == owner and other_key != key:
                _POOL.pop(other_key, None)
                if other.loop is asyncio.get_running_loop():
                    other.retire()
        _make_room()
        s = _Session(url, token, owner)
        _POOL[key] = s
    s.inflight += 1
    s.last_used = time.monotonic()
    return s, reused


def _session_gone(exc: BaseException) -> bool:
    """Whether a failure says the *session* is dead (vs. the call failing)."""
    if isinstance(exc, McpError):
        code = getattr(exc.error, "code", None)
        message = (getattr(exc.error, "message", "") or "").lower()
        return code == CONNECTION_CLOSED or "session terminated" in message
    return isinstance(
        exc,
        (
            ConnectionError,
            OSError,
            anyio.ClosedResourceError,
            anyio.BrokenResourceError,
            anyio.EndOfStream,
        ),
    )


async def call_tool(
    url: str, token: Optional[str], owner: Optional[str], tool_name: str, args: dict
) -> Any:
    """`ClientSession.call_tool` over a pooled session for (owner, token)."""
    for attempt in (0, 1):
        s, reused = _checkout(url, token, owner)
        try:
            await s.ready.wait()
            client = s.client
            if client is None:
                raise s.error or ConnectionError("IND Money MCP session could not be opened")
            # Raced against the session itself: when a session is torn down
            # under a call (eviction, a dead transport), the SDK cancels its
            # reader and the pending request would otherwise wait forever.
            call = asyncio.ensure_future(client.call_tool(tool_name, args))
            try:
                await asyncio.wait({call, s.task}, return_when=asyncio.FIRST_COMPLETED)
            except BaseException:
                call.cancel()
                raise
            if not call.done():
                call.cancel()
                raise s.error or ConnectionError("IND Money MCP session closed during the call")
            return call.result()
        except Exception as exc:
            gone = s.closed or _session_gone(exc)
            if gone:
                _forget(s)
                s.retire()
            # An evicted user's call is not retried: that would reopen a
            # session for the user who was just unlinked or deleted.
            if gone and reused and attempt == 0 and not s.evicted:
                log.info("pooled MCP session was dead (%s); retrying on a fresh one", type(exc).__name__)
                continue
            if isinstance(exc, McpError) and s.error is not None and s.error is not exc:
                # The transport died underneath the call; raise what killed it,
                # which is what the one-shot path would have raised.
                raise s.error from exc
            raise
        finally:
            s.release()
    raise AssertionError("unreachable")  # pragma: no cover


def close_sessions(owner: Optional[str] = None) -> int:
    """Close every pooled session for ``owner`` (or all of them). Never raises."""
    closed = 0
    for key, s in list(_POOL.items()):
        if owner is None or s.owner == owner:
            _POOL.pop(key, None)
            try:
                s.close()
            except Exception:  # noqa: BLE001
                pass
            closed += 1
    return closed


async def aclose_all(timeout: float = 5.0) -> None:
    """Close every session and wait for their tasks (app shutdown)."""
    sessions = list(_POOL.values())
    close_sessions()
    tasks = [s.task for s in sessions if not s.task.done()]
    if tasks:
        await asyncio.wait(tasks, timeout=timeout)


def pool_size(owner: Optional[str] = None) -> int:
    return sum(1 for s in _POOL.values() if owner is None or s.owner == owner)


__all__ = ["IDLE_SECONDS", "POOL_MAX", "REUSE_ENV", "aclose_all", "call_tool", "close_sessions", "pool_size", "reuse_enabled"]
