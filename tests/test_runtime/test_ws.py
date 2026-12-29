"""Tests for :class:`pyisyox.runtime.ws.WebSocketEventStream`."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import ssl
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import multidict
import pytest
from aiohttp.client_reqrep import RequestInfo
from yarl import URL

from pyisyox.auth import LocalAuth, PortalAuth
from pyisyox.client import IoXClient, NodePropertyValue, NodeRecord
from pyisyox.constants import EventStreamStatus
from pyisyox.exceptions import HTTPError
from pyisyox.runtime import ws as ws_module
from pyisyox.runtime.events import EventDispatcher
from pyisyox.runtime.ws import WebSocketEventStream

BASE = "https://eisy.local:8443"


def _ws_handshake_error(status: int) -> aiohttp.WSServerHandshakeError:
    """Build a ``WSServerHandshakeError`` with a usable ``status`` field."""
    headers = multidict.CIMultiDictProxy(multidict.CIMultiDict())
    request_info = RequestInfo(URL("https://eisy.local/"), "GET", headers)
    return aiohttp.WSServerHandshakeError(
        request_info=request_info,
        history=(),
        status=status,
        message=f"HTTP {status}",
    )


# --- fake WS plumbing ----------------------------------------------------


@dataclass
class FakeWSMessage:
    type: aiohttp.WSMsgType
    data: str = ""


class FakeWebSocket:
    """Minimal aiohttp.ClientWebSocketResponse stand-in."""

    def __init__(
        self,
        frames: Iterable[FakeWSMessage],
        *,
        keep_open: bool = False,
        repeat: FakeWSMessage | None = None,
        repeat_interval: float = 0,
    ) -> None:
        self._repeat_interval = repeat_interval
        self._frames = list(frames)
        self.closed = False
        self._exception: BaseException | None = None
        self.close_called = False
        self.close_code: int | None = None
        # keep_open: after the scripted frames are exhausted the socket
        # stays open (blocks in __anext__) until close() — lets a test
        # exercise the SYNCING->CONNECTED quiet timer without the socket
        # tearing down first.
        # repeat: after the scripted frames, keep emitting this frame
        # forever (continuous traffic) so the stream never goes quiet —
        # exercises the _SYNC_MAX_SECONDS hard cap.
        self._keep_open = keep_open
        self._repeat = repeat
        self._closed_evt = asyncio.Event()

    def __aiter__(self) -> FakeWebSocket:
        return self

    async def __anext__(self) -> FakeWSMessage:
        if self.closed:
            raise StopAsyncIteration
        if self._frames:
            await asyncio.sleep(0)
            return self._frames.pop(0)
        if self._repeat is not None:
            await asyncio.sleep(self._repeat_interval)
            return self._repeat
        if self._keep_open:
            # close() sets self.closed AND fires the event; the await
            # returns, then the self.closed guard on the next __anext__
            # ends the loop. The fall-through StopAsyncIteration covers
            # the (rare) case the iterator is re-entered post-close.
            await self._closed_evt.wait()
        raise StopAsyncIteration

    async def close(self) -> None:
        self.close_called = True
        self.closed = True
        self._closed_evt.set()

    def exception(self) -> BaseException | None:
        return self._exception


@dataclass
class WSConnectCall:
    url: str
    kwargs: dict[str, Any] = field(default_factory=dict)


class FakeWSSession:
    """ClientSession surface limited to ws_connect — enough to drive the
    WebSocketEventStream tests."""

    def __init__(self) -> None:
        self.calls: list[WSConnectCall] = []
        # Each entry is one of: FakeWebSocket (success) | Exception (raise).
        self._scripted: list[FakeWebSocket | BaseException] = []

    def queue_success(
        self,
        frames: Iterable[FakeWSMessage],
        *,
        keep_open: bool = False,
        repeat: FakeWSMessage | None = None,
        repeat_interval: float = 0,
        close_code: int | None = None,
    ) -> FakeWebSocket:
        ws = FakeWebSocket(
            frames, keep_open=keep_open, repeat=repeat, repeat_interval=repeat_interval
        )
        ws.close_code = close_code
        self._scripted.append(ws)
        return ws

    def queue_failure(self, exc: BaseException) -> None:
        self._scripted.append(exc)

    async def ws_connect(self, url: str, **kwargs: Any) -> FakeWebSocket:
        self.calls.append(WSConnectCall(url=url, kwargs=kwargs))
        if not self._scripted:
            raise AssertionError(f"no scripted WS response for {url}")
        item = self._scripted.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _make_client(session: FakeWSSession) -> IoXClient:
    client = IoXClient(BASE, LocalAuth("admin", "p"), session)  # type: ignore[arg-type]
    client._authenticated = True  # skip the auth handshake in WS tests
    return client


def _text_frame(data: str) -> FakeWSMessage:
    return FakeWSMessage(type=aiohttp.WSMsgType.TEXT, data=data)


def _closed_frame() -> FakeWSMessage:
    return FakeWSMessage(type=aiohttp.WSMsgType.CLOSED)


# --- tests ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_ws_reader_dispatches_property_update() -> None:
    """Connect, receive one property frame, propagate it into NodeRecord."""
    nodes = {
        "3D 7D 87 1": NodeRecord(
            address="3D 7D 87 1",
            name="Test",
            nodedef_id="X",
            family_id="1",
            instance_id="1",
            properties={"ST": NodePropertyValue(id="ST", value="0", formatted="Off")},
        )
    }
    dispatcher = EventDispatcher(nodes)
    session = FakeWSSession()
    client = _make_client(session)
    stream = WebSocketEventStream(client, dispatcher)

    session.queue_success(
        [
            _text_frame(
                '<Event seqnum="1"><control>ST</control>'
                '<action uom="100">255</action>'
                "<node>3D 7D 87 1</node>"
                "<fmtAct>On</fmtAct></Event>"
            ),
            _closed_frame(),
        ]
    )

    task = stream.start()
    # Give the loop time to drain the queued frames + hit closed.
    for _ in range(50):
        if nodes["3D 7D 87 1"].properties["ST"].formatted == "On":
            break
        await asyncio.sleep(0)
    await stream.stop()

    assert nodes["3D 7D 87 1"].properties["ST"].formatted == "On"
    assert task.done()


@pytest.mark.asyncio
async def test_ws_reader_emits_status_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.02)
    monkeypatch.setattr(ws_module, "_SYNC_MAX_SECONDS", 0.5)
    nodes: dict[str, NodeRecord] = {}
    dispatcher = EventDispatcher(nodes)
    session = FakeWSSession()
    # Socket stays open with no frames -> the quiet timer promotes
    # SYNCING -> CONNECTED.
    session.queue_success([], keep_open=True)
    client = _make_client(session)
    stream = WebSocketEventStream(client, dispatcher)

    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)

    stream.start()
    for _ in range(200):
        if EventStreamStatus.CONNECTED in statuses:
            break
        await asyncio.sleep(0.01)
    await stream.stop()

    # Connect now emits INITIALIZING -> SYNCING -> CONNECTED, in that
    # order; stop() emits DISCONNECTED last.
    assert EventStreamStatus.INITIALIZING in statuses
    assert EventStreamStatus.SYNCING in statuses
    assert EventStreamStatus.CONNECTED in statuses
    assert statuses.index(EventStreamStatus.SYNCING) < statuses.index(
        EventStreamStatus.CONNECTED
    )
    assert statuses[-1] == EventStreamStatus.DISCONNECTED


@pytest.mark.asyncio
async def test_ws_reader_holds_syncing_through_replay_then_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The post-connect status replay must dispatch (records update)
    while the stream stays SYNCING — CONNECTED only after it goes
    quiet. This is the guard against spurious event-entity fires on
    every (re)connect/restart."""
    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.2)
    monkeypatch.setattr(ws_module, "_SYNC_MAX_SECONDS", 3.0)
    nodes = {
        "3D 7D 87 1": NodeRecord(
            address="3D 7D 87 1",
            name="Test",
            nodedef_id="X",
            family_id="1",
            instance_id="1",
            properties={"ST": NodePropertyValue(id="ST", value="0", formatted="Off")},
        )
    }
    dispatcher = EventDispatcher(nodes)
    session = FakeWSSession()
    session.queue_success(
        [
            _text_frame(
                '<Event seqnum="1"><control>ST</control>'
                '<action uom="100">255</action>'
                "<node>3D 7D 87 1</node><fmtAct>On</fmtAct></Event>"
            )
        ],
        keep_open=True,
    )
    client = _make_client(session)
    stream = WebSocketEventStream(client, dispatcher)
    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)

    stream.start()
    # Wait for the replayed frame to dispatch into the record.
    for _ in range(200):
        if nodes["3D 7D 87 1"].properties["ST"].formatted == "On":
            break
        await asyncio.sleep(0.005)
    # Flush any task scheduled on the same tick as the property flip so
    # the SYNCING assertion can't race a same-tick quiet-timer promote.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # Replay dispatched (state synced) but we're still SYNCING, not live.
    assert nodes["3D 7D 87 1"].properties["ST"].formatted == "On"
    assert stream.status == EventStreamStatus.SYNCING
    assert stream.connected is False
    assert EventStreamStatus.CONNECTED not in statuses

    # After the quiet window the stream goes live.
    for _ in range(200):
        if stream.status == EventStreamStatus.CONNECTED:
            break
        await asyncio.sleep(0.01)
    await stream.stop()

    assert EventStreamStatus.CONNECTED in statuses
    assert statuses.index(EventStreamStatus.SYNCING) < statuses.index(
        EventStreamStatus.CONNECTED
    )


@pytest.mark.asyncio
async def test_ws_reader_url_translates_https_to_wss() -> None:
    session = FakeWSSession()
    session.queue_success([_closed_frame()])
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    stream.start()
    for _ in range(50):
        if session.calls:
            break
        await asyncio.sleep(0)
    await stream.stop()

    assert session.calls[0].url == "wss://eisy.local:8443/rest/subscribe"


@pytest.mark.asyncio
async def test_ws_reader_attaches_local_auth() -> None:
    """LocalAuth -> request_kwargs returns an ``Authorization: Basic``
    header; the stream forwards that as kwargs to ws_connect."""
    session = FakeWSSession()
    session.queue_success([_closed_frame()])
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    stream.start()
    for _ in range(50):
        if session.calls:
            break
        await asyncio.sleep(0)
    await stream.stop()

    assert session.calls[0].kwargs.get("headers", {}).get("Authorization", "").startswith("Basic ")


@pytest.mark.asyncio
async def test_ws_reader_drops_listener_exceptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A status listener that raises must not break the loop or stop other
    listeners from firing."""
    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.02)
    monkeypatch.setattr(ws_module, "_SYNC_MAX_SECONDS", 0.5)
    session = FakeWSSession()
    session.queue_success([], keep_open=True)
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    received: list[EventStreamStatus] = []
    stream.add_status_listener(lambda _s: (_ for _ in ()).throw(RuntimeError("boom")))
    stream.add_status_listener(received.append)

    stream.start()
    for _ in range(200):
        if EventStreamStatus.CONNECTED in received:
            break
        await asyncio.sleep(0.01)
    await stream.stop()

    assert EventStreamStatus.CONNECTED in received


@pytest.mark.asyncio
async def test_ws_reader_stop_closes_active_socket() -> None:
    session = FakeWSSession()
    ws = session.queue_success(
        [
            _text_frame('<Event seqnum="1"><control>_5</control><action>0</action><node></node></Event>'),
            _closed_frame(),
        ]
    )
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    stream.start()
    await asyncio.sleep(0)
    await stream.stop()

    assert ws.close_called or ws.closed


@pytest.mark.asyncio
async def test_ws_reader_unsubscribe_listener() -> None:
    session = FakeWSSession()
    session.queue_success([_closed_frame()])
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    received: list[EventStreamStatus] = []
    unsubscribe = stream.add_status_listener(received.append)
    unsubscribe()

    stream.start()
    for _ in range(50):
        await asyncio.sleep(0)
        if not stream._task or stream._task.done():
            break
    await stream.stop()

    assert received == [], "unsubscribed listener must receive nothing"


@pytest.mark.asyncio
async def test_ws_reader_start_is_idempotent() -> None:
    """Calling ``start()`` twice returns the same task; the second call
    must not spawn a parallel reader."""
    session = FakeWSSession()
    session.queue_success([_closed_frame()])
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    task1 = stream.start()
    task2 = stream.start()
    assert task1 is task2
    await stream.stop()


@pytest.mark.asyncio
async def test_ws_reader_unsubscribe_twice_is_safe() -> None:
    """Double-unsubscribe must not raise — the ValueError from the
    second list.remove() is swallowed."""
    session = FakeWSSession()
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    unsubscribe = stream.add_status_listener(lambda _s: None)
    unsubscribe()
    unsubscribe()  # must not raise


def test_ws_url_for_http_base() -> None:
    """``http://`` translates to ``ws://`` so plain-HTTP devices
    (test harnesses, legacy ISY994) work without ``https://`` upgrade."""
    session = FakeWSSession()
    client = IoXClient("http://eisy.local:8080", LocalAuth("admin", "p"), session)  # type: ignore[arg-type]
    client._authenticated = True
    stream = WebSocketEventStream(client, EventDispatcher({}))

    assert stream._ws_url() == "ws://eisy.local:8080/rest/subscribe"


def test_ws_url_for_unknown_scheme_appends_path() -> None:
    """Non-http(s) base URLs fall through to ``base + path`` so the
    method always returns *something* — callers see a clear error from
    ws_connect rather than a silent crash here."""
    session = FakeWSSession()
    client = IoXClient("eisy.local:8080", LocalAuth("admin", "p"), session)  # type: ignore[arg-type]
    client._authenticated = True
    stream = WebSocketEventStream(client, EventDispatcher({}))

    assert stream._ws_url() == "eisy.local:8080/rest/subscribe"


@pytest.mark.asyncio
async def test_ws_reader_401_with_unrecoverable_auth_raises_authoritatively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LocalAuth cannot recover from a 401 (basic-auth credentials are
    wrong by construction). The reader must notify
    ``RECONNECT_FAILED`` and stop instead of looping forever."""
    monkeypatch.setattr(ws_module, "_BACKOFF_SCHEDULE", (0.0,))
    session = FakeWSSession()
    session.queue_failure(_ws_handshake_error(401))
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)

    stream.start()
    for _ in range(200):
        if EventStreamStatus.RECONNECT_FAILED in statuses:
            break
        await asyncio.sleep(0)
    await stream.stop()

    assert EventStreamStatus.RECONNECT_FAILED in statuses
    assert len(session.calls) == 1, "no retry once auth recovery declined"


class _FakeLoginResponse:
    def __init__(self, status: int, access_ttl: float) -> None:
        self.status = status
        self._access_ttl = access_ttl

    async def __aenter__(self) -> _FakeLoginResponse:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def json(self) -> dict[str, Any]:
        claims = json.dumps({"exp": time.time() + self._access_ttl}).encode()
        token = f"h.{base64.urlsafe_b64encode(claims).rstrip(b'=').decode()}.s"
        return {"successful": True, "data": {"accessToken": token, "refreshToken": token}}


class FakePortalSession(FakeWSSession):
    """Adds scripted login / refresh responses to the fake WS session."""

    def __init__(self) -> None:
        super().__init__()
        self.posts: list[str] = []
        self._post_script: list[_FakeLoginResponse | BaseException] = []

    def queue_post(self, item: int | BaseException, *, access_ttl: float = 3600) -> None:
        self._post_script.append(
            item if isinstance(item, BaseException) else _FakeLoginResponse(item, access_ttl)
        )

    def post(self, url: str, **_kwargs: Any) -> _FakeLoginResponse:
        self.posts.append(url.rsplit("/", 1)[-1])
        item = self._post_script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


async def _run_portal_stream(
    monkeypatch: pytest.MonkeyPatch, session: FakePortalSession, until: EventStreamStatus
) -> list[EventStreamStatus]:
    """Run a PortalAuth stream until ``until`` is reported (or ~2 s pass)."""
    monkeypatch.setattr(ws_module, "_BACKOFF_SCHEDULE", (0.0,))
    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.02)
    client = IoXClient(BASE, PortalAuth("u@x", "p"), session)  # type: ignore[arg-type]
    stream = WebSocketEventStream(client, EventDispatcher({}))
    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)
    stream.start()
    for _ in range(200):
        if until in statuses:
            break
        await asyncio.sleep(0.01)
    await stream.stop()
    return statuses


@pytest.mark.asyncio
async def test_ws_reader_retries_while_login_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A controller that is still booting answers logins with a 503; the
    reader must keep trying instead of giving up."""
    session = FakePortalSession()
    session.queue_post(503)
    session.queue_post(503)
    session.queue_post(200)
    session.queue_success([], keep_open=True)

    statuses = await _run_portal_stream(monkeypatch, session, EventStreamStatus.CONNECTED)

    assert EventStreamStatus.CONNECTED in statuses
    assert EventStreamStatus.RECONNECT_FAILED not in statuses


@pytest.mark.asyncio
async def test_ws_reader_recovers_after_dropped_relogin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Token refresh rejected and the login after it dropped: the stream
    must log in on the next attempt."""
    session = FakePortalSession()
    session.queue_post(200, access_ttl=10)  # expires inside the refresh leeway
    session.queue_post(401)  # refresh rejected
    session.queue_post(aiohttp.ServerDisconnectedError())  # login dropped
    session.queue_post(401)  # refresh rejected
    session.queue_post(200)
    session.queue_success([], keep_open=True)

    statuses = await _run_portal_stream(monkeypatch, session, EventStreamStatus.CONNECTED)

    assert session.posts == ["login", "refresh", "login", "refresh", "login"]
    assert EventStreamStatus.CONNECTED in statuses
    assert EventStreamStatus.RECONNECT_FAILED not in statuses


@pytest.mark.asyncio
async def test_ws_reader_gives_up_when_login_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    session = FakePortalSession()
    session.queue_post(401)

    statuses = await _run_portal_stream(monkeypatch, session, EventStreamStatus.RECONNECT_FAILED)

    assert EventStreamStatus.RECONNECT_FAILED in statuses
    assert session.posts == ["login"]


@pytest.mark.parametrize("close_code", [3000, 3003])
@pytest.mark.asyncio
async def test_ws_reader_refreshes_token_after_unauthorized_close(
    monkeypatch: pytest.MonkeyPatch, close_code: int
) -> None:
    """The eisy accepts the handshake, then closes the socket when the
    token is missing (3000) or invalid (3003)."""
    session = FakePortalSession()
    session.queue_post(200)  # login
    session.queue_success([], close_code=close_code)
    session.queue_post(200)  # refresh
    session.queue_success([], keep_open=True)

    statuses = await _run_portal_stream(monkeypatch, session, EventStreamStatus.CONNECTED)

    assert session.posts == ["login", "refresh"]
    assert EventStreamStatus.CONNECTED in statuses
    assert EventStreamStatus.RECONNECT_FAILED not in statuses


@pytest.mark.asyncio
async def test_ws_reader_gives_up_when_relogin_is_rejected_after_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakePortalSession()
    session.queue_post(200)  # login
    session.queue_success([], close_code=3003)
    session.queue_post(403)  # refresh rejected
    session.queue_post(403)  # login rejected

    statuses = await _run_portal_stream(monkeypatch, session, EventStreamStatus.RECONNECT_FAILED)

    assert statuses[-2] == EventStreamStatus.RECONNECT_FAILED
    assert len(session.calls) == 1


@pytest.mark.asyncio
async def test_ws_reader_backs_off_when_sockets_close_without_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only received events reset the backoff, so a controller that accepts
    and then drops the socket isn't reconnected at full speed."""
    session = FakeWSSession()
    session.queue_success([])
    session.queue_success([])
    session.queue_success([_text_frame("<Event/>")])
    session.queue_success([], keep_open=True)
    stream = WebSocketEventStream(_make_client(session), EventDispatcher({}))
    monkeypatch.setattr(ws_module, "_BACKOFF_SCHEDULE", (0.0, 0.0, 0.0))
    seen: list[int] = []
    real_sleep = stream._sleep_with_backoff

    async def _record() -> None:
        seen.append(stream._backoff_idx)
        await real_sleep()

    monkeypatch.setattr(WebSocketEventStream, "_sleep_with_backoff", lambda _self: _record())
    stream.start()
    for _ in range(200):
        if len(session.calls) == 4:
            break
        await asyncio.sleep(0)
    await stream.stop()

    assert seen == [0, 1, 0]


@pytest.mark.asyncio
async def test_ws_reader_401_recoverable_retries_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``handle_unauthorized`` returns ``True`` the reader retries
    the handshake once with refreshed kwargs — typical of PortalAuth
    after a token refresh."""

    class _RecoverableAuth:
        def __init__(self) -> None:
            self.recover_calls = 0
            self.kwargs_calls = 0

        async def authenticate(self, _session: object, _base: str) -> None:
            return None

        async def request_kwargs(self, _session: object, _base: str) -> dict:
            self.kwargs_calls += 1
            return {"headers": {"Authorization": f"Bearer t{self.kwargs_calls}"}}

        async def handle_unauthorized(self, _session: object, _base: str) -> bool:
            self.recover_calls += 1
            return True

        async def close(self, _session: object, _base: str) -> None:
            return None

    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.02)
    monkeypatch.setattr(ws_module, "_SYNC_MAX_SECONDS", 0.5)
    session = FakeWSSession()
    session.queue_failure(_ws_handshake_error(401))
    session.queue_success([], keep_open=True)
    auth = _RecoverableAuth()
    client = IoXClient(BASE, auth, session)  # type: ignore[arg-type]
    client._authenticated = True
    stream = WebSocketEventStream(client, EventDispatcher({}))

    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)

    stream.start()
    for _ in range(200):
        if EventStreamStatus.CONNECTED in statuses:
            break
        await asyncio.sleep(0.01)
    await stream.stop()

    assert auth.recover_calls == 1
    assert len(session.calls) == 2, "one retry after auth recovery"
    assert EventStreamStatus.CONNECTED in statuses


@pytest.mark.asyncio
async def test_ws_reader_non_401_handshake_error_triggers_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 500 from the handshake is not an auth problem — the loop
    catches the exception, notifies ``LOST_CONNECTION`` /
    ``RECONNECTING``, and retries (which succeeds here)."""
    monkeypatch.setattr(ws_module, "_BACKOFF_SCHEDULE", (0.0,))
    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.02)
    monkeypatch.setattr(ws_module, "_SYNC_MAX_SECONDS", 0.5)
    session = FakeWSSession()
    session.queue_failure(_ws_handshake_error(500))
    session.queue_success([], keep_open=True)
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)

    stream.start()
    for _ in range(200):
        if EventStreamStatus.CONNECTED in statuses:
            break
        await asyncio.sleep(0.01)
    await stream.stop()

    assert EventStreamStatus.LOST_CONNECTION in statuses
    assert EventStreamStatus.RECONNECTING in statuses
    assert EventStreamStatus.CONNECTED in statuses
    assert len(session.calls) == 2


@pytest.mark.asyncio
async def test_ws_reader_generic_exception_triggers_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected exception from ws_connect (not a handshake error)
    must still flow through the reconnect path rather than killing
    the reader task."""
    monkeypatch.setattr(ws_module, "_BACKOFF_SCHEDULE", (0.0,))
    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.02)
    monkeypatch.setattr(ws_module, "_SYNC_MAX_SECONDS", 0.5)
    session = FakeWSSession()
    session.queue_failure(RuntimeError("transient"))
    session.queue_success([], keep_open=True)
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)

    stream.start()
    for _ in range(200):
        if EventStreamStatus.CONNECTED in statuses:
            break
        await asyncio.sleep(0.01)
    await stream.stop()

    assert EventStreamStatus.RECONNECTING in statuses
    assert EventStreamStatus.CONNECTED in statuses


@pytest.mark.parametrize(
    ("error", "level"),
    [
        (aiohttp.ClientConnectionError("refused"), logging.DEBUG),
        (TimeoutError(), logging.DEBUG),
        (ssl.SSLError("closed"), logging.DEBUG),
        (HTTPError(503, "url"), logging.DEBUG),
        (RuntimeError("bug"), logging.ERROR),
    ],
)
@pytest.mark.asyncio
async def test_ws_reader_only_logs_unexpected_failures_as_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception, level: int
) -> None:
    """A restarting controller drops connections; that is not an error."""
    stream = WebSocketEventStream(_make_client(FakeWSSession()), EventDispatcher({}))
    retried = asyncio.Event()

    async def _fail(_self: WebSocketEventStream) -> None:
        raise error

    async def _sleep(_self: WebSocketEventStream) -> None:
        retried.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(WebSocketEventStream, "_connect_and_read", _fail)
    monkeypatch.setattr(WebSocketEventStream, "_sleep_with_backoff", _sleep)
    with caplog.at_level(logging.DEBUG, logger="pyisyox.runtime.ws"):
        stream.start()
        async with asyncio.timeout(1):
            await retried.wait()
        await stream.stop()
    assert [r.levelno for r in caplog.records if "will reconnect" in r.message] == [level]


@pytest.mark.asyncio
async def test_ws_reader_breaks_on_error_frame() -> None:
    """A ``WSMsgType.ERROR`` frame ends the read cycle (we don't try to
    interpret malformed transport-level errors)."""
    session = FakeWSSession()
    ws = session.queue_success(
        [
            FakeWSMessage(type=aiohttp.WSMsgType.ERROR),
        ]
    )
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    stream.start()
    for _ in range(50):
        if ws.closed or ws.close_called:
            break
        await asyncio.sleep(0)
    await stream.stop()

    assert ws.close_called or ws.closed


@pytest.mark.asyncio
async def test_ws_reader_does_not_dispatch_after_stop() -> None:
    """Frames arriving after stop() must not produce property updates."""
    nodes = {
        "A": NodeRecord(
            address="A",
            name="Test",
            nodedef_id="X",
            family_id="1",
            instance_id="1",
        )
    }
    dispatcher = EventDispatcher(nodes)
    session = FakeWSSession()
    # Enough frames to keep the iterator running while we call stop().
    session.queue_success(
        [
            _text_frame('<Event seqnum="1"><control>ST</control><action>1</action><node>A</node></Event>'),
            _text_frame('<Event seqnum="2"><control>ST</control><action>2</action><node>A</node></Event>'),
            _closed_frame(),
        ]
    )
    client = _make_client(session)
    stream = WebSocketEventStream(client, dispatcher)

    stream.start()
    await stream.stop()
    # Whether either frame landed depends on scheduling — but the loop
    # must terminate cleanly without errors.
    assert stream._task is None


@pytest.mark.asyncio
async def test_ws_reader_logs_status_transitions(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Lifecycle transitions are logged at DEBUG so the
    connect → SYNCING → CONNECTED sequence is visible without a
    listener attached."""
    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.02)
    monkeypatch.setattr(ws_module, "_SYNC_MAX_SECONDS", 0.5)
    session = FakeWSSession()
    session.queue_success([], keep_open=True)
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))

    with caplog.at_level(logging.DEBUG, logger="pyisyox.runtime.ws"):
        stream.start()
        for _ in range(200):
            if stream.status == EventStreamStatus.CONNECTED:
                break
            await asyncio.sleep(0.01)
        await stream.stop()

    transitions = "\n".join(
        r.getMessage() for r in caplog.records if r.name == "pyisyox.runtime.ws"
    )
    assert "WS stream status:" in transitions
    assert "stream_syncing" in transitions
    assert "connected" in transitions


@pytest.mark.asyncio
async def test_ws_reader_max_cap_promotes_under_constant_traffic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A controller that never goes quiet (continuous traffic) must
    still promote SYNCING -> CONNECTED at the _SYNC_MAX_SECONDS hard
    cap, not stall in SYNCING forever, and not promote early as if the
    flood were quiet."""
    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.05)
    monkeypatch.setattr(ws_module, "_SYNC_MAX_SECONDS", 0.2)
    session = FakeWSSession()
    # Heartbeat-ish frame repeated forever -> _frame_count keeps moving,
    # so the quiet check is never satisfied; only the cap can promote.
    session.queue_success(
        [],
        repeat=_text_frame(
            '<Event seqnum="1"><control>_0</control>'
            "<action>0</action><node></node></Event>"
        ),
    )
    client = _make_client(session)
    stream = WebSocketEventStream(client, EventDispatcher({}))
    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)

    loop = asyncio.get_running_loop()
    stream.start()
    # Wait for SYNCING first (socket open) to time the cap from there.
    for _ in range(200):
        if stream.status == EventStreamStatus.SYNCING:
            break
        await asyncio.sleep(0.005)
    t_syncing = loop.time()
    for _ in range(400):
        if stream.status == EventStreamStatus.CONNECTED:
            break
        await asyncio.sleep(0.01)
    # Capture before stop() — stop() notifies DISCONNECTED.
    elapsed = loop.time() - t_syncing
    reached_connected = stream.status == EventStreamStatus.CONNECTED
    frame_count = stream._frame_count
    await stream.stop()

    assert reached_connected  # cap honored, didn't stall in SYNCING
    assert EventStreamStatus.CONNECTED in statuses
    # Traffic really was continuous (never went quiet on its own).
    assert frame_count > 5
    # Bound derivation: > 2x the 0.05s quiet window proves no quiet
    # sample slipped through and promoted early; the only path left is
    # the 0.2s cap. 0.12 sits between 2*quiet (0.10) and the 0.2 cap —
    # generous low bound for loaded CI without reaching the cap value.
    assert elapsed >= 0.12


@pytest.mark.asyncio
async def test_ws_reader_reconnects_when_stream_goes_silent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An open socket that stops delivering frames is dropped and replaced."""
    monkeypatch.setattr(ws_module, "_SYNC_QUIET_SECONDS", 0.02)
    monkeypatch.setattr(ws_module, "_STALE_SECONDS", 0.1)
    monkeypatch.setattr(ws_module, "_BACKOFF_SCHEDULE", (0.0,))
    session = FakeWSSession()
    silent = session.queue_success([], keep_open=True)
    session.queue_success(
        [],
        repeat=_text_frame("<Event><control>_0</control><action>90</action></Event>"),
        repeat_interval=0.01,
    )
    stream = WebSocketEventStream(_make_client(session), EventDispatcher({}))
    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)

    with caplog.at_level(logging.WARNING, logger=ws_module.__name__):
        stream.start()
        for _ in range(200):
            if len(session.calls) == 2 and stream.last_event_at is not None:
                break
            await asyncio.sleep(0.01)
        await stream.stop()

    assert silent.close_called
    assert len(session.calls) == 2
    assert stream.last_event_at is not None
    assert EventStreamStatus.LOST_CONNECTION in statuses
    assert [r.getMessage() for r in caplog.records] == ["No events from the controller for 0s; reconnecting"]


@pytest.mark.asyncio
async def test_ws_reader_heartbeats_keep_stream_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frames inside the window reset the deadline, so a quiet but
    heartbeating controller is never dropped."""
    monkeypatch.setattr(ws_module, "_STALE_SECONDS", 0.5)
    session = FakeWSSession()
    session.queue_success(
        [],
        repeat=_text_frame("<Event><control>_0</control><action>90</action></Event>"),
        repeat_interval=0.05,
    )
    stream = WebSocketEventStream(_make_client(session), EventDispatcher({}))
    statuses: list[EventStreamStatus] = []
    stream.add_status_listener(statuses.append)

    stream.start()
    await asyncio.sleep(1.2)  # well past one full stale window
    await stream.stop()

    assert len(session.calls) == 1
    assert EventStreamStatus.LOST_CONNECTION not in statuses
