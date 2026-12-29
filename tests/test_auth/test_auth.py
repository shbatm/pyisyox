"""Tests for PortalAuth and LocalAuth.

Uses a hand-rolled fake aiohttp ClientSession that records POST calls and
returns scripted responses. Avoids aresponses/aioresponses to keep the
test suite zero-dep beyond pytest itself.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import Any

import aiohttp
import pytest

from pyisyox.auth import AuthError, LocalAuth, PortalAuth, TokenPair, _jwt_exp
from pyisyox.exceptions import ClientError, HTTPError

# --- helpers --------------------------------------------------------------


def _make_jwt(exp: float, kind: str = "at+jwt") -> str:
    """Forge a minimal ES256-shaped JWT with the given ``exp`` claim.

    Signature is bogus — we never verify, so it doesn't matter for tests.
    """
    header = {"alg": "ES256", "typ": kind}
    payload = {"exp": exp, "iss": "eisy"}

    def b64(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{b64(header)}.{b64(payload)}.signature"


class _FakeResponse:
    def __init__(self, status: int, body: dict[str, Any] | None = None) -> None:
        self.status = status
        self._body = body or {}

    async def json(self) -> dict[str, Any]:
        # Yield once so concurrent coroutines actually interleave —
        # without this, asyncio.gather runs each task to completion
        # before the next starts, masking concurrency-correctness bugs.
        await asyncio.sleep(0)
        return self._body

    async def __aenter__(self) -> _FakeResponse:
        await asyncio.sleep(0)
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class FakeSession:
    """Records POST calls and returns scripted responses in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.headers: list[dict[str, str]] = []
        self._responses: list[_FakeResponse] = []

    def queue(self, status: int, body: dict[str, Any] | None = None) -> None:
        self._responses.append(_FakeResponse(status, body))

    def post(
        self,
        url: str,
        *,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> _FakeResponse:
        self.calls.append((url, json or {}))
        self.headers.append(dict(headers or {}))
        if not self._responses:
            raise RuntimeError(f"no scripted response for POST {url}")
        return self._responses.pop(0)


# --- TokenPair / _jwt_exp ------------------------------------------------


def test_jwt_exp_extracts_claim() -> None:
    in_one_hour = time.time() + 3600
    token = _make_jwt(in_one_hour)
    assert _jwt_exp(token) == pytest.approx(in_one_hour, abs=1)


def test_jwt_exp_returns_zero_on_garbage() -> None:
    assert _jwt_exp("not-a-jwt") == 0.0
    assert _jwt_exp("a.b.c") == 0.0


def test_jwt_exp_warns_on_undecodable_token(caplog: pytest.LogCaptureFixture) -> None:
    """Returning 0 silently would let proactive refresh fail forever; we
    must emit a warning so operators see when the eisy's token format
    drifts away from what we expect."""
    with caplog.at_level(logging.WARNING, logger="pyisyox.auth"):
        _jwt_exp("not-a-jwt")
    assert any("three dot-separated segments" in rec.message for rec in caplog.records)


def test_jwt_exp_warns_on_payload_without_exp(caplog: pytest.LogCaptureFixture) -> None:
    """A well-formed JWT lacking the 'exp' claim is still 'expiry unknown'.
    Warn and keep returning 0 (skip-proactive sentinel)."""

    def _b64(d: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    no_exp_token = f"{_b64({'alg': 'ES256'})}.{_b64({'iss': 'eisy'})}.sig"
    with caplog.at_level(logging.WARNING, logger="pyisyox.auth"):
        result = _jwt_exp(no_exp_token)
    assert result == 0.0
    assert any("missing numeric 'exp'" in rec.message for rec in caplog.records)


def test_token_pair_from_response_decodes_expiry() -> None:
    in_one_hour = time.time() + 3600
    in_thirty_days = time.time() + 30 * 86400
    pair = TokenPair.from_response(
        {
            "accessToken": _make_jwt(in_one_hour),
            "refreshToken": _make_jwt(in_thirty_days, kind="rt+jwt"),
        }
    )
    assert pair.access_expires_at == pytest.approx(in_one_hour, abs=1)
    assert pair.refresh_expires_at == pytest.approx(in_thirty_days, abs=1)


def test_access_expires_within() -> None:
    in_one_hour = time.time() + 3600
    pair = TokenPair(
        access_token="x",
        refresh_token="y",
        access_expires_at=in_one_hour,
    )
    assert not pair.access_expires_within(60)
    assert pair.access_expires_within(3600 + 1)


# --- LocalAuth ------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_auth_attaches_basic() -> None:
    auth = LocalAuth("admin", "hunter2")
    sess = FakeSession()
    await auth.authenticate(sess, "https://eisy.local:8443")  # no-op
    kwargs = await auth.request_kwargs(sess, "https://eisy.local:8443")
    assert kwargs["headers"]["Authorization"] == aiohttp.encode_basic_auth("admin", "hunter2")


@pytest.mark.asyncio
async def test_local_auth_cannot_recover_from_401() -> None:
    auth = LocalAuth("admin", "wrong")
    assert (await auth.handle_unauthorized(FakeSession(), "https://x")) is False


def test_local_auth_implements_protocol() -> None:
    """Static-only check (Auth is not runtime_checkable) — assert the
    class has the methods the protocol requires."""
    auth = LocalAuth("u", "p")
    assert callable(auth.authenticate)
    assert callable(auth.request_kwargs)
    assert callable(auth.handle_unauthorized)
    assert callable(auth.close)


# --- PortalAuth -----------------------------------------------------------


def _login_body(access_exp: float, refresh_exp: float, with_ssl: bool = True) -> dict[str, Any]:
    data: dict[str, Any] = {
        "accessToken": _make_jwt(access_exp),
        "refreshToken": _make_jwt(refresh_exp, kind="rt+jwt"),
    }
    if with_ssl:
        data["ssl"] = {"key": "PRIVATE", "cert": "CERT", "ca": "CA"}
    return {"successful": True, "data": data}


@pytest.mark.asyncio
async def test_portal_auth_login_stores_tokens() -> None:
    auth = PortalAuth("user@example.com", "pass")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))

    await auth.authenticate(sess, "https://eisy.local")

    assert auth.tokens is not None
    assert auth.tokens.access_token.count(".") == 2
    url, body = sess.calls[0]
    assert url == "https://eisy.local/api/login"
    assert body == {"username": "user@example.com", "password": "pass"}


@pytest.mark.asyncio
async def test_portal_auth_request_kwargs_attaches_bearer() -> None:
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")

    kwargs = await auth.request_kwargs(sess, "https://eisy")

    auth_header = kwargs["headers"]["Authorization"]
    assert auth_header.startswith("Bearer ")
    assert auth.tokens is not None
    assert auth_header[len("Bearer ") :] == auth.tokens.access_token


@pytest.mark.asyncio
async def test_portal_auth_request_kwargs_before_login_raises() -> None:
    auth = PortalAuth("u@x", "p")
    with pytest.raises(AuthError, match="before authenticate"):
        await auth.request_kwargs(FakeSession(), "https://eisy")


@pytest.mark.asyncio
async def test_portal_auth_proactive_refresh_within_leeway() -> None:
    """If the access token expires within PROACTIVE_REFRESH_LEEWAY seconds,
    request_kwargs triggers a refresh before returning headers."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    # First login: access token expires in 30 s (under the 60 s leeway).
    sess.queue(200, _login_body(time.time() + 30, time.time() + 30 * 86400))
    # Refresh: fresh tokens with comfortable expiry.
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))

    await auth.authenticate(sess, "https://eisy")
    kwargs = await auth.request_kwargs(sess, "https://eisy")

    assert len(sess.calls) == 2  # login + refresh
    assert sess.calls[1][0] == "https://eisy/api/jwt/refresh"
    # The bearer header reflects the post-refresh access token.
    assert auth.tokens is not None
    assert kwargs["headers"]["Authorization"].endswith(auth.tokens.access_token)


@pytest.mark.asyncio
async def test_portal_auth_handle_unauthorized_refreshes() -> None:
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")

    retry = await auth.handle_unauthorized(sess, "https://eisy")
    assert retry is True
    assert sess.calls[-1][0] == "https://eisy/api/jwt/refresh"


@pytest.mark.asyncio
async def test_portal_auth_handle_unauthorized_falls_back_to_relogin() -> None:
    """If the refresh token is rejected (e.g., expired), PortalAuth falls back
    to a fresh /api/login."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    sess.queue(401)  # refresh rejected
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")

    retry = await auth.handle_unauthorized(sess, "https://eisy")
    assert retry is True
    paths = [url.rsplit("/", 1)[-1] for url, _ in sess.calls]
    assert paths == ["login", "refresh", "login"]


@pytest.mark.asyncio
async def test_portal_auth_handle_unauthorized_returns_false_when_relogin_fails() -> None:
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    sess.queue(401)  # refresh rejected
    sess.queue(401)  # re-login also rejected
    await auth.authenticate(sess, "https://eisy")

    assert (await auth.handle_unauthorized(sess, "https://eisy")) is False


@pytest.mark.asyncio
async def test_portal_auth_login_response_envelope_validation() -> None:
    """Reject responses lacking ``successful: true`` or the token fields."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, {"successful": False, "data": {}})
    with pytest.raises(AuthError, match="not successful"):
        await auth.authenticate(sess, "https://eisy")

    sess.queue(200, {"successful": True, "data": {"accessToken": "x"}})  # missing refresh
    with pytest.raises(AuthError, match="missing accessToken"):
        await auth.authenticate(sess, "https://eisy")


@pytest.mark.asyncio
async def test_portal_auth_login_http_failure() -> None:
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(401)
    with pytest.raises(AuthError, match="login failed"):
        await auth.authenticate(sess, "https://eisy")


@pytest.mark.parametrize("status", [400, 401, 403])
@pytest.mark.asyncio
async def test_portal_auth_login_rejection_is_auth_error(status: int) -> None:
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(status)
    with pytest.raises(AuthError, match=f"HTTP {status}"):
        await auth.authenticate(sess, "https://eisy")


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503])
@pytest.mark.asyncio
async def test_portal_auth_transient_login_failure_is_http_error(status: int) -> None:
    """A controller that can't process the login hasn't rejected the
    credentials, so consumers must be able to retry."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(status)
    with pytest.raises(HTTPError) as exc:
        await auth.authenticate(sess, "https://eisy")
    assert exc.value.status == status


@pytest.mark.asyncio
async def test_portal_auth_login_invalid_json_is_client_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _bad_json(_self: _FakeResponse) -> dict[str, Any]:
        raise json.JSONDecodeError("bad", "", 0)

    monkeypatch.setattr(_FakeResponse, "json", _bad_json)
    sess = FakeSession()
    sess.queue(200)
    with pytest.raises(ClientError, match="invalid JSON"):
        await PortalAuth("u@x", "p").authenticate(sess, "https://eisy")


@pytest.mark.asyncio
async def test_portal_auth_refresh_5xx_falls_back_to_login() -> None:
    """The firmware answers a dead session with 404 or 500, so any failed
    refresh is followed by a login."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    sess.queue(500)  # refresh
    sess.queue(200, _login_body(time.time() + 7200, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")

    assert await auth.handle_unauthorized(sess, "https://eisy") is True


@pytest.mark.asyncio
async def test_portal_auth_handle_unauthorized_propagates_transient_login_failure() -> None:
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    sess.queue(401)  # refresh rejected
    sess.queue(503)  # login unavailable
    await auth.authenticate(sess, "https://eisy")

    with pytest.raises(HTTPError):
        await auth.handle_unauthorized(sess, "https://eisy")


@pytest.mark.asyncio
async def test_portal_auth_recovers_after_transient_relogin_failure() -> None:
    """Refresh rejected, then the login fails for a moment: the next
    request must log in again instead of failing for lack of tokens."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 30, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")

    sess.queue(401)  # refresh rejected
    sess.queue(503)  # login unavailable
    with pytest.raises(HTTPError):
        await auth.request_kwargs(sess, "https://eisy")

    sess.queue(401)  # refresh still rejected
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    kwargs = await auth.request_kwargs(sess, "https://eisy")
    assert kwargs["headers"]["Authorization"].startswith("Bearer ")


@pytest.mark.asyncio
async def test_portal_auth_rejected_relogin_clears_tokens() -> None:
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    sess.queue(401)  # refresh rejected
    sess.queue(401)  # login rejected
    await auth.authenticate(sess, "https://eisy")

    assert await auth.handle_unauthorized(sess, "https://eisy") is False
    assert auth.tokens is None


@pytest.mark.asyncio
async def test_portal_auth_close_logs_out_and_clears_tokens() -> None:
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")
    assert auth.tokens is not None

    sess.queue(200, {"successful": True, "data": None})  # /api/jwt/logout
    await auth.close(sess, "https://eisy")

    assert auth.tokens is None
    # Last call should be POST /api/jwt/logout with the bearer token attached.
    # eisy 1.0.3 confirms this is the actual logout endpoint (the previous
    # /api/logout 404s).
    assert sess.calls[-1][0].endswith("/api/jwt/logout")


@pytest.mark.parametrize("access_ttl", [3600, 10], ids=["logout", "pre-logout refresh"])
@pytest.mark.asyncio
async def test_portal_auth_close_gives_up_on_hung_controller(
    monkeypatch: pytest.MonkeyPatch, access_ttl: float
) -> None:
    monkeypatch.setattr("pyisyox.auth._LOGOUT_TIMEOUT", 0.01)
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + access_ttl, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")

    async def _hang(_self: _FakeResponse) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(_FakeResponse, "__aenter__", _hang)
    sess.queue(200)
    async with asyncio.timeout(1):
        await auth.close(sess, "https://eisy")
    assert auth.tokens is None


@pytest.mark.asyncio
async def test_portal_auth_close_swallows_logout_errors() -> None:
    """Network errors during logout are non-fatal — we still clear local
    state so the consumer can construct a fresh PortalAuth."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")
    assert auth.tokens is not None

    sess.queue(500, None)  # logout call returns 500
    await auth.close(sess, "https://eisy")  # must not raise

    assert auth.tokens is None


@pytest.mark.asyncio
async def test_portal_auth_close_refreshes_stale_token_before_logout() -> None:
    """A WebSocket-only consumer's access token is usually expired by
    shutdown (proactive refresh only fires on REST calls). close() must
    refresh first so the logout call carries a live bearer — posting an
    expired one is what produced the intermittent 404/500 at shutdown."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    # Login: access token expires in 10 s (inside the 60 s leeway).
    sess.queue(200, _login_body(time.time() + 10, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")
    stale_access = auth.tokens.access_token if auth.tokens else None

    # Refresh then logout.
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    sess.queue(200, {"successful": True, "data": None})
    await auth.close(sess, "https://eisy")

    assert auth.tokens is None
    paths = [url.rsplit("/", 1)[-1] for url, _ in sess.calls]
    assert paths == ["login", "refresh", "logout"]
    # The logout call used the post-refresh bearer, not the stale one.
    logout_url, _ = sess.calls[-1]
    assert logout_url.endswith("/api/jwt/logout")
    assert sess.headers[-1]["Authorization"] != f"Bearer {stale_access}"


@pytest.mark.asyncio
async def test_portal_auth_close_skips_logout_when_refresh_fails() -> None:
    """If the pre-logout refresh is rejected the refresh token is already
    dead (or the controller is unreachable) — nothing to invalidate, so
    skip the logout call; still clear local state."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 10, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")

    sess.queue(401)  # refresh rejected
    await auth.close(sess, "https://eisy")  # must not raise

    assert auth.tokens is None
    paths = [url.rsplit("/", 1)[-1] for url, _ in sess.calls]
    assert paths == ["login", "refresh"]  # no logout round-trip


@pytest.mark.asyncio
async def test_portal_auth_close_skips_logout_when_no_tokens() -> None:
    """No tokens → no /api/jwt/logout round-trip (nothing to invalidate)."""
    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    await auth.close(sess, "https://eisy")
    assert sess.calls == []


@pytest.mark.asyncio
async def test_local_auth_close_is_noop() -> None:
    auth = LocalAuth("admin", "p")
    sess = FakeSession()
    await auth.close(sess, "https://eisy")
    assert sess.calls == [], "LocalAuth has no server-side session to tear down"


def test_portal_auth_implements_protocol() -> None:
    """Static-only check; see test_local_auth_implements_protocol."""
    auth = PortalAuth("u@x", "p")
    assert callable(auth.authenticate)
    assert callable(auth.request_kwargs)
    assert callable(auth.handle_unauthorized)
    assert callable(auth.close)


# --- concurrency ----------------------------------------------------------


@pytest.mark.asyncio
async def test_portal_auth_concurrent_authenticate_collapses_to_one_login() -> None:
    """Two coroutines both call authenticate() before either completes;
    the lock + post-acquire re-check ensures only one POST /api/login fires."""

    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))

    await asyncio.gather(
        auth.authenticate(sess, "https://eisy"),
        auth.authenticate(sess, "https://eisy"),
        auth.authenticate(sess, "https://eisy"),
    )

    login_calls = [c for c in sess.calls if c[0].endswith("/api/login")]
    assert len(login_calls) == 1, "concurrent authenticate() must collapse to one login"


@pytest.mark.asyncio
async def test_portal_auth_concurrent_proactive_refresh_collapses() -> None:
    """N coroutines all see an expiring token in request_kwargs at the same
    time. Only one /api/jwt/refresh round-trip should fire; the runners-up
    re-check inside the lock and skip."""

    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    # Initial login: token expires in 30 s (under 60 s leeway).
    sess.queue(200, _login_body(time.time() + 30, time.time() + 30 * 86400))
    # Single refresh queued — if more than one fires the test fails with
    # "no scripted response".
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")

    results = await asyncio.gather(
        auth.request_kwargs(sess, "https://eisy"),
        auth.request_kwargs(sess, "https://eisy"),
        auth.request_kwargs(sess, "https://eisy"),
    )

    refresh_calls = [c for c in sess.calls if c[0].endswith("/api/jwt/refresh")]
    assert len(refresh_calls) == 1, "concurrent proactive refresh must collapse to one POST"
    # All callers see the same fresh access token in their headers.
    headers = [r["headers"]["Authorization"] for r in results]
    assert len(set(headers)) == 1


@pytest.mark.asyncio
async def test_portal_auth_concurrent_handle_unauthorized_collapses() -> None:
    """Two parallel requests both get 401 and call handle_unauthorized.
    The first refreshes; the second observes a different access token at
    lock-acquire time and no-ops."""

    auth = PortalAuth("u@x", "p")
    sess = FakeSession()
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    sess.queue(200, _login_body(time.time() + 3600, time.time() + 30 * 86400))
    await auth.authenticate(sess, "https://eisy")

    results = await asyncio.gather(
        auth.handle_unauthorized(sess, "https://eisy"),
        auth.handle_unauthorized(sess, "https://eisy"),
        auth.handle_unauthorized(sess, "https://eisy"),
    )
    assert all(results), "all callers should report retry-OK"
    refresh_calls = [c for c in sess.calls if c[0].endswith("/api/jwt/refresh")]
    assert len(refresh_calls) == 1, "concurrent 401s must share a single refresh"
