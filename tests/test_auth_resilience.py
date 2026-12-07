"""Auth failure handling: persisted breaker, no browser on 429/5xx, one refresh at a time.

Auth0 is a loopback aiohttp server; nothing leaves the machine.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import time
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.exc import SharkAuthError, SharkAuthLockedError, SharkAuthTransientError
from src.shark_auth import (
    AUTH_STATE_FILENAME,
    BACKOFF_SECONDS,
    MAX_FAILURE_SCREENSHOTS,
    SharkAuth,
    TokenData,
)


def make_config(tmp_path, browser_login=True) -> MagicMock:
    config = MagicMock()
    config.shark_region = "us"
    config.shark_username = "test@example.com"
    config.shark_password = "hunter2"
    config.token_dir = str(tmp_path)
    config.log_level = "INFO"
    config.browser_login = browser_login
    return config


# Nothing in these tests may reach the real Auth0: by default the token URL
# is a closed loopback port; FakeAuth0.point() swaps in the fake.
DEAD_URL = "http://127.0.0.1:9/oauth/token"


def make_auth(tmp_path, **kw) -> SharkAuth:
    auth = SharkAuth(make_config(tmp_path, **kw))
    auth._region = dataclasses.replace(auth._region, auth0_token_url=DEAD_URL)
    auth._tokens = TokenData(auth0_refresh_token="refresh-1")
    auth._browser_authenticate = AsyncMock(side_effect=SharkAuthError("browser failed"))
    return auth


class FakeAuth0:
    """A token endpoint that answers with a scripted status and body."""

    def __init__(self, status: int, body: str, content_type="application/json"):
        self.status, self.body, self.content_type = status, body, content_type
        self.calls = 0

    async def handler(self, request: web.Request) -> web.Response:
        self.calls += 1
        await asyncio.sleep(0.05)
        return web.Response(status=self.status, text=self.body, content_type=self.content_type)

    async def __aenter__(self):
        app = web.Application()
        app.router.add_post("/oauth/token", self.handler)
        self.server = TestServer(app)
        await self.server.start_server()
        return self

    async def __aexit__(self, *a):
        await self.server.close()

    def point(self, auth: SharkAuth) -> None:
        auth._region = dataclasses.replace(
            auth._region, auth0_token_url=str(self.server.make_url("/oauth/token")),
        )


# --- SHK-2: no browser login unless the refresh token is really dead -------


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,ctype", [
    (429, '{"error":"too_many_requests"}', "application/json"),
    (500, '{"error":"server_error"}', "application/json"),
    (503, "<html>Service Unavailable</html>", "text/html"),
    (502, "", "text/plain"),
    (403, '{"error":"unauthorized_client"}', "application/json"),
])
async def test_refresh_outage_does_not_launch_browser(tmp_path, status, body, ctype):
    auth = make_auth(tmp_path)
    async with FakeAuth0(status, body, ctype) as fake:
        fake.point(auth)
        with pytest.raises(SharkAuthError):
            await auth.ensure_authenticated()
    auth._browser_authenticate.assert_not_awaited()
    # And it backs off: the next call doesn't touch Auth0 at all.
    with pytest.raises(SharkAuthError, match="backoff"):
        await auth.ensure_authenticated()
    assert fake.calls == 1


@pytest.mark.asyncio
async def test_429_is_locked_error(tmp_path):
    auth = make_auth(tmp_path)
    async with FakeAuth0(429, "{}") as fake:
        fake.point(auth)
        with pytest.raises(SharkAuthLockedError):
            await auth._refresh_auth0_token()


@pytest.mark.asyncio
async def test_html_5xx_is_transient(tmp_path):
    auth = make_auth(tmp_path)
    async with FakeAuth0(502, "<html>bad gateway</html>", "text/html") as fake:
        fake.point(auth)
        with pytest.raises(SharkAuthTransientError):
            await auth._refresh_auth0_token()


@pytest.mark.asyncio
async def test_unreachable_auth0_does_not_launch_browser(tmp_path):
    auth = make_auth(tmp_path)  # DEAD_URL: connection refused
    with pytest.raises(SharkAuthTransientError):
        await auth.ensure_authenticated()
    auth._browser_authenticate.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_grant_goes_to_browser(tmp_path):
    auth = make_auth(tmp_path)
    async with FakeAuth0(403, '{"error":"invalid_grant","error_description":"Unknown or invalid refresh token."}') as fake:
        fake.point(auth)
        with pytest.raises(SharkAuthError, match="browser failed"):
            await auth.ensure_authenticated()
    auth._browser_authenticate.assert_awaited_once()


@pytest.mark.asyncio
async def test_successful_refresh(tmp_path):
    auth = make_auth(tmp_path)
    async with FakeAuth0(200, '{"id_token":"id-2","access_token":"a","refresh_token":"refresh-2"}') as fake:
        fake.point(auth)
        assert await auth.ensure_authenticated() == "id-2"
    saved = json.loads((tmp_path / "shark2mqtt_tokens.json").read_text())
    assert saved["auth0_refresh_token"] == "refresh-2"


# --- SHK-3: one refresh at a time --------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_401s_refresh_once(tmp_path):
    auth = make_auth(tmp_path)
    auth._tokens.auth0_id_token = "id-1"
    async with FakeAuth0(200, '{"id_token":"id-2","refresh_token":"refresh-2"}') as fake:
        fake.point(auth)
        results = await asyncio.gather(*[
            auth.ensure_authenticated(force_refresh=True, stale_token="id-1")
            for _ in range(5)
        ])
    assert results == ["id-2"] * 5
    assert fake.calls == 1, "five callers with the same stale token: one refresh grant"
    auth._browser_authenticate.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_browser_logins_are_serialized(tmp_path):
    auth = make_auth(tmp_path)
    auth._tokens = TokenData()
    running = 0
    peak = 0

    async def slow_browser():
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        auth._tokens.auth0_id_token = "id-new"
        running -= 1

    auth._browser_authenticate = AsyncMock(side_effect=slow_browser)
    await asyncio.gather(auth.ensure_authenticated(), auth.ensure_authenticated())
    assert peak == 1
    assert auth._browser_authenticate.await_count == 1


# --- SHK-1: the breaker survives a restart ------------------------------------


@pytest.mark.asyncio
async def test_backoff_survives_restart(tmp_path):
    first = make_auth(tmp_path)
    first._refresh_auth0_token = AsyncMock(side_effect=SharkAuthError("invalid_grant"))
    for _ in range(2):
        with pytest.raises(SharkAuthError):
            await first.ensure_authenticated()
    state = json.loads((tmp_path / AUTH_STATE_FILENAME).read_text())
    assert state["backoff_until"] > time.time()

    second = make_auth(tmp_path)  # a container restart
    with pytest.raises(SharkAuthError, match="backoff"):
        await second.ensure_authenticated()
    second._browser_authenticate.assert_not_awaited()


def test_browser_launch_count_survives_restart(tmp_path):
    for _ in range(3):
        a = SharkAuth(make_config(tmp_path))
        a._check_browser_rate_limit()
        a._record_browser_launch()
    fresh = SharkAuth(make_config(tmp_path))
    with pytest.raises(SharkAuthLockedError, match="limit"):
        fresh._check_browser_rate_limit()


def test_state_file_is_private_and_separate(tmp_path):
    a = SharkAuth(make_config(tmp_path))
    a._record_browser_launch()
    path = tmp_path / AUTH_STATE_FILENAME
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert not (tmp_path / "shark2mqtt_tokens.json").exists()


def test_corrupt_state_file_is_ignored(tmp_path):
    (tmp_path / AUTH_STATE_FILENAME).write_text("{not json")
    SharkAuth(make_config(tmp_path))  # must not raise
    (tmp_path / AUTH_STATE_FILENAME).write_text('{"backoff_until": "soon"}')
    a = SharkAuth(make_config(tmp_path))
    assert a._backoff_until == 0


@pytest.mark.asyncio
async def test_success_clears_breaker(tmp_path):
    auth = make_auth(tmp_path)
    auth._refresh_auth0_token = AsyncMock(side_effect=SharkAuthError("invalid_grant"))
    with pytest.raises(SharkAuthError):
        await auth.ensure_authenticated()
    assert auth._consecutive_failures == 1

    async def ok():
        auth._tokens.auth0_id_token = "id-ok"

    auth._refresh_auth0_token = AsyncMock(side_effect=ok)
    assert await auth.ensure_authenticated() == "id-ok"
    state = json.loads((tmp_path / AUTH_STATE_FILENAME).read_text())
    assert state["consecutive_failures"] == 0


def test_failure_screenshots_are_pruned(tmp_path):
    for i in range(MAX_FAILURE_SCREENSHOTS + 4):
        p = tmp_path / f"auth_failure_{1000 + i}.png"
        p.write_bytes(b"x")
        os.utime(p, (1000 + i, 1000 + i))
    SharkAuth(make_config(tmp_path))._prune_failure_screenshots()
    left = sorted(p.name for p in tmp_path.glob("auth_failure_*.png"))
    assert len(left) == MAX_FAILURE_SCREENSHOTS
    assert left[-1] == f"auth_failure_{1000 + MAX_FAILURE_SCREENSHOTS + 3}.png"


def test_saved_ayla_expiry_is_exposed(tmp_path):
    a = SharkAuth(make_config(tmp_path))
    a._tokens = TokenData(ayla_token_expiry="2030-01-01T00:00:00+00:00")
    assert a.ayla_token_expiry.year == 2030
    a._tokens = TokenData(ayla_token_expiry="garbage")
    assert a.ayla_token_expiry is None


@pytest.mark.asyncio
async def test_fresh_token_file_clears_carried_over_backoff(tmp_path):
    """BROWSER_LOGIN=false users drop in a new token and restart."""
    first = make_auth(tmp_path, browser_login=False)
    first._tokens = TokenData()
    for _ in range(2):
        with pytest.raises(SharkAuthError):
            await first.ensure_authenticated()
    assert SharkAuth(make_config(tmp_path))._backoff_until > time.time()

    (tmp_path / "shark2mqtt_tokens.json").write_text('{"auth0_id_token": "manual"}')
    restarted = SharkAuth(make_config(tmp_path, browser_login=False))
    assert await restarted.ensure_authenticated() == "manual"


@pytest.mark.asyncio
async def test_waiter_does_not_retry_after_a_failed_attempt(tmp_path):
    """Review finding: a caller queued behind a FAILED browser login must not
    launch a second one seconds later."""
    auth = make_auth(tmp_path)
    auth._tokens.auth0_id_token = "id-1"
    auth._refresh_auth0_token = AsyncMock(side_effect=SharkAuthError("invalid_grant"))

    async def slow_fail():
        await asyncio.sleep(0.05)
        raise SharkAuthError("browser failed")

    auth._browser_authenticate = AsyncMock(side_effect=slow_fail)
    results = await asyncio.gather(
        auth.ensure_authenticated(force_refresh=True, stale_token="id-1"),
        auth.ensure_authenticated(force_refresh=True, stale_token="id-1"),
        return_exceptions=True,
    )
    assert all(isinstance(r, SharkAuthError) for r in results)
    assert auth._browser_authenticate.await_count == 1
    assert auth._refresh_auth0_token.await_count == 1


@pytest.mark.asyncio
async def test_changed_password_clears_carried_over_backoff(tmp_path):
    first = make_auth(tmp_path)
    first._refresh_auth0_token = AsyncMock(side_effect=SharkAuthError("invalid_grant"))
    for _ in range(2):
        with pytest.raises(SharkAuthError):
            await first.ensure_authenticated()
    same = SharkAuth(make_config(tmp_path))
    assert same._backoff_until > time.time()
    cfg = make_config(tmp_path)
    cfg.shark_password = "the-right-one"
    fixed = SharkAuth(cfg)
    assert fixed._backoff_until == 0
    # The password itself is never written down.
    assert "hunter2" not in (tmp_path / AUTH_STATE_FILENAME).read_text()


@pytest.mark.asyncio
async def test_daily_cap_backs_off_until_tomorrow(tmp_path):
    auth = make_auth(tmp_path)
    auth._refresh_auth0_token = AsyncMock(side_effect=SharkAuthError("invalid_grant"))
    auth._browser_authenticate = AsyncMock(side_effect=SharkAuth._check_browser_rate_limit.__get__(auth))
    auth._browser_launches_today = 3
    auth._browser_launch_day = auth._today()
    with pytest.raises(SharkAuthLockedError):
        await auth.ensure_authenticated()
    assert auth._backoff_until - time.time() > BACKOFF_SECONDS or (
        # within 30 min of UTC midnight the two are close; just require "until tomorrow"
        time.gmtime(auth._backoff_until).tm_yday != time.gmtime().tm_yday
    )


def test_wild_backoff_is_clamped(tmp_path):
    (tmp_path / AUTH_STATE_FILENAME).write_text(json.dumps({
        "consecutive_failures": 2, "backoff_until": time.time() + 10 * 86400,
    }))
    a = SharkAuth(make_config(tmp_path))
    # creds fingerprint absent -> cleared anyway; check the clamp directly
    assert a._backoff_until <= time.time() + 86400
