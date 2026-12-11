"""The browser login, end to end, against a fake patchright (no Chromium).

The fake plays Auth0's login page: it records what was typed, and when the
password is submitted it fires the CDP redirect the real page would. So
these tests cover the PKCE/state handling, the daily launch allowance, the
failure diagnostics and the token file, without a browser or network.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import json
import logging
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest

from src.const import AUTH0_CUSTOM_SCHEME, REGIONS
from src.exc import SharkAuthDailyLimitError, SharkAuthError, SharkAuthTransientError
from src.shark_auth import (
    AUTH_STATE_FILENAME,
    DEBUG_HAR_FILENAME,
    MAX_BROWSER_LAUNCHES_PER_DAY,
    SharkAuth,
    TokenData,
)


def make_config(tmp_path, log_level="INFO"):
    config = MagicMock()
    config.shark_region = "us"
    config.shark_username = "cam@example.com"
    config.shark_password = "hunter2"
    config.token_dir = str(tmp_path)
    config.log_level = log_level
    config.browser_login = True
    return config


class FakeLocator:
    def __init__(self, page, selector):
        self.page, self.selector = page, selector

    @property
    def first(self):
        return self

    def locator(self, _sub):
        return self

    async def wait_for(self, **_kw):
        if "password" in self.selector and self.page.reject_email:
            raise TimeoutError("password field never appeared")

    async def fill(self, value):
        self.page.typed[self.selector] = value

    async def click(self, **_kw):
        if "passkeys" in self.selector:
            raise TimeoutError("no passkey interstitial")
        self.page.clicks.append(self.selector)

    async def press(self, key):
        assert key == "Enter"
        self.page.submitted = True
        if self.page.redirect is not None:
            self.page.fire(self.page.redirect(self.page.state))

    async def count(self):
        if "challenges.cloudflare.com" in self.selector:
            return 1 if self.page.turnstile else 0
        return 1 if self.selector in self.page.errors else 0

    async def inner_text(self):
        return self.page.errors[self.selector]


class FakePage:
    def __init__(self, scenario):
        self.typed: dict[str, str] = {}
        self.clicks: list[str] = []
        self.submitted = False
        self.reject_email = scenario.get("reject_email", False)
        self.turnstile = scenario.get("turnstile", False)
        self.errors = scenario.get("errors", {})
        self.redirect = scenario.get("redirect", lambda state: (
            f"{AUTH0_CUSTOM_SCHEME}login.sharkninja.com/ios/callback?code=CODE123&state={state}"
        ))
        self.goto_url = None
        self.state = None
        self.handler = None
        self.screenshots: list[str] = []

    def fire(self, url):
        self.handler({"request": {"url": url}})

    async def goto(self, url, **_kw):
        self.goto_url = url
        self.state = parse_qs(urlparse(url).query)["state"][0]

    def locator(self, selector):
        return FakeLocator(self, selector)

    def frame_locator(self, _sel):
        return MagicMock(locator=lambda _s: FakeLocator(self, "turnstile-checkbox"))

    async def wait_for_timeout(self, _ms):
        return None

    async def screenshot(self, path):
        Path(path).write_bytes(b"png")
        self.screenshots.append(path)


class FakeBrowser:
    """Records launches and how the browser/context were torn down."""

    def __init__(self, scenario):
        self.page = FakePage(scenario)
        self.context_kwargs = None
        self.closed = False
        self.context_closed = False

    async def new_context(self, **kwargs):
        self.context_kwargs = kwargs
        browser = self

        class Ctx:
            async def new_page(self):
                return browser.page

            async def new_cdp_session(self, _page):
                cdp = MagicMock()

                def on(event, handler):
                    assert event == "Network.requestWillBeSent"
                    browser.page.handler = handler

                cdp.on = on
                cdp.send = AsyncMock()
                return cdp

            async def close(self):
                browser.context_closed = True
                har = kwargs.get("record_har_path")
                if har:
                    # Playwright writes the HAR when the context closes.
                    Path(har).write_text(json.dumps({"log": {"entries": [{
                        "request": {"url": "https://login.example/u/login?state=S",
                                    "headers": [{"name": "Cookie", "value": "sid=1"}],
                                    "postData": {"text": "password=hunter2",
                                                 "params": [{"name": "password",
                                                             "value": "hunter2"}]}},
                        "response": {"headers": []},
                    }]}}))

        return Ctx()

    async def close(self):
        self.closed = True


@pytest.fixture
def fake_patchright(monkeypatch):
    """Patch patchright's async_playwright; returns a driver for the test."""
    import patchright.async_api as pw

    driver = MagicMock()
    driver.scenario = {}
    driver.launches = []
    driver.browser = None

    async def launch(**kwargs):
        driver.launches.append(kwargs)
        driver.browser = FakeBrowser(driver.scenario)
        return driver.browser

    @contextlib.asynccontextmanager
    async def fake_playwright():
        yield MagicMock(chromium=MagicMock(launch=launch))

    monkeypatch.setattr(pw, "async_playwright", fake_playwright)
    monkeypatch.setattr(SharkAuth, "_sandbox_failed", False)
    monkeypatch.setattr("os.geteuid", lambda: 0)  # the add-on runs as root
    monkeypatch.delenv("DISPLAY", raising=False)
    return driver


@pytest.fixture
def short_redirect_wait(monkeypatch):
    """The real wait for the redirect is 60 s; cap it for tests."""
    real = asyncio.wait_for

    async def capped(fut, timeout):
        return await real(fut, timeout=min(timeout, 0.05))

    monkeypatch.setattr(asyncio, "wait_for", capped)


def make_auth(tmp_path, **kw):
    auth = SharkAuth(make_config(tmp_path, **kw))
    auth.exchange_code_for_tokens = AsyncMock()
    return auth


# --- the happy path ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_fills_credentials_and_exchanges_the_captured_code(tmp_path, fake_patchright):
    auth = make_auth(tmp_path)
    await auth._browser_authenticate()

    page = fake_patchright.browser.page
    assert "cam@example.com" in page.typed.values()
    assert "hunter2" in page.typed.values()
    code, verifier = auth.exchange_code_for_tokens.await_args.args
    assert code == "CODE123"

    # PKCE: the challenge we sent is S256 of the verifier we exchange.
    qs = parse_qs(urlparse(page.goto_url).query)
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert qs["code_challenge"] == [expected]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["client_id"] == [REGIONS["us"].auth0_client_id]
    assert qs["prompt"] == ["login"]

    # As root (the HA add-on), Chromium goes straight to --no-sandbox.
    (launch,) = fake_patchright.launches
    assert launch["chromium_sandbox"] is False and "--no-sandbox" in launch["args"]
    assert launch["headless"] is True  # no DISPLAY
    assert fake_patchright.browser.closed and fake_patchright.browser.context_closed
    # Not DEBUG: no HAR is recorded.
    assert fake_patchright.browser.context_kwargs == {}


@pytest.mark.asyncio
async def test_turnstile_is_clicked_when_present(tmp_path, fake_patchright):
    fake_patchright.scenario = {"turnstile": True}
    auth = make_auth(tmp_path)
    await auth._browser_authenticate()
    assert "turnstile-checkbox" in fake_patchright.browser.page.clicks


@pytest.mark.asyncio
async def test_headed_when_a_display_and_chromium_exist(tmp_path, fake_patchright, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr(SharkAuth, "_find_chromium", staticmethod(lambda: "/opt/chrome"))
    await make_auth(tmp_path)._browser_authenticate()
    (launch,) = fake_patchright.launches
    assert launch["headless"] is False and launch["executable_path"] == "/opt/chrome"


@pytest.mark.asyncio
async def test_headless_when_display_but_no_full_chromium(tmp_path, fake_patchright, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setattr(SharkAuth, "_find_chromium", staticmethod(lambda: None))
    await make_auth(tmp_path)._browser_authenticate()
    assert fake_patchright.launches[0]["headless"] is True


# --- redirects that aren't ours, and failures ---------------------------------------------


@pytest.mark.asyncio
async def test_redirect_with_a_foreign_state_is_ignored(
    tmp_path, fake_patchright, short_redirect_wait,
):
    fake_patchright.scenario = {"redirect": lambda state: (
        f"{AUTH0_CUSTOM_SCHEME}cb?code=EVIL&state=not-{state}")}
    auth = make_auth(tmp_path)
    with pytest.raises(SharkAuthError, match="timed out"):
        await auth._browser_authenticate()
    auth.exchange_code_for_tokens.assert_not_awaited()
    assert fake_patchright.browser.closed
    assert fake_patchright.browser.page.screenshots  # a diagnostic screenshot


@pytest.mark.asyncio
async def test_rejected_password_is_reported_with_the_step(
    tmp_path, fake_patchright, short_redirect_wait, caplog,
):
    fake_patchright.scenario = {
        "redirect": None,
        "errors": {'[role="alert"]': "Wrong email or password"},
    }
    auth = make_auth(tmp_path)
    with caplog.at_level(logging.ERROR, logger="src.shark_auth"):
        with pytest.raises(SharkAuthError):
            await auth._browser_authenticate()
    assert "password step" in caplog.text and "Wrong email or password" in caplog.text
    assert fake_patchright.browser.page.submitted


@pytest.mark.asyncio
async def test_rejected_email_never_types_the_password(tmp_path, fake_patchright, caplog):
    fake_patchright.scenario = {"reject_email": True}
    auth = make_auth(tmp_path)
    with caplog.at_level(logging.ERROR, logger="src.shark_auth"):
        with pytest.raises(SharkAuthError, match="timed out"):
            await auth._browser_authenticate()
    assert "hunter2" not in fake_patchright.browser.page.typed.values()
    assert "email step" in caplog.text
    assert fake_patchright.browser.closed


# --- the daily allowance (account lockout guard) --------------------------------------


@pytest.mark.asyncio
async def test_launch_is_counted_and_saved_before_the_browser_starts(tmp_path, monkeypatch):
    """A crash or hang mid-login must still use up one of the day's launches."""
    import patchright.async_api as pw

    def boom():
        raise RuntimeError("chromium missing")

    monkeypatch.setattr(pw, "async_playwright", boom)
    auth = make_auth(tmp_path)
    with pytest.raises(RuntimeError):
        await auth._browser_authenticate()
    state = json.loads((tmp_path / AUTH_STATE_FILENAME).read_text())
    assert state["browser_launches_today"] == 1
    assert SharkAuth(make_config(tmp_path))._browser_launches_today == 1


@pytest.mark.asyncio
async def test_daily_allowance_stops_the_browser(tmp_path, fake_patchright):
    auth = make_auth(tmp_path)
    for _ in range(MAX_BROWSER_LAUNCHES_PER_DAY):
        await auth._browser_authenticate()
    assert len(fake_patchright.launches) == MAX_BROWSER_LAUNCHES_PER_DAY
    with pytest.raises(SharkAuthDailyLimitError):
        await auth._browser_authenticate()
    assert len(fake_patchright.launches) == MAX_BROWSER_LAUNCHES_PER_DAY
    # A restart doesn't hand out a fresh allowance.
    again = make_auth(tmp_path)
    with pytest.raises(SharkAuthDailyLimitError):
        await again._browser_authenticate()
    assert len(fake_patchright.launches) == MAX_BROWSER_LAUNCHES_PER_DAY


@pytest.mark.asyncio
async def test_allowance_resets_on_a_new_utc_day(tmp_path, fake_patchright, monkeypatch):
    auth = make_auth(tmp_path)
    auth._browser_launches_today = MAX_BROWSER_LAUNCHES_PER_DAY
    auth._browser_launch_day = "2000-01-01"
    await auth._browser_authenticate()
    assert auth._browser_launches_today == 1
    assert auth._browser_launch_day == datetime.now(timezone.utc).date().isoformat()


# --- DEBUG HAR -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_debug_har_is_recorded_then_scrubbed(tmp_path, fake_patchright):
    auth = make_auth(tmp_path, log_level="DEBUG")
    await auth._browser_authenticate()
    har = tmp_path / DEBUG_HAR_FILENAME
    assert fake_patchright.browser.context_kwargs == {"record_har_path": str(har)}
    text = har.read_text()
    assert "hunter2" not in text and "sid=1" not in text


@pytest.mark.asyncio
async def test_debug_har_is_scrubbed_after_a_failed_login(
    tmp_path, fake_patchright, short_redirect_wait,
):
    fake_patchright.scenario = {"redirect": None}
    auth = make_auth(tmp_path, log_level="debug")
    with pytest.raises(SharkAuthError):
        await auth._browser_authenticate()
    assert "hunter2" not in (tmp_path / DEBUG_HAR_FILENAME).read_text()


# --- page helpers ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_page_error_skips_empty_and_broken_selectors():
    page = MagicMock()

    def locator(sel):
        loc = MagicMock()
        if sel.startswith("span[id"):
            loc.count = AsyncMock(side_effect=RuntimeError("detached"))
        elif sel == ".ulp-input-error-message":
            loc.count = AsyncMock(return_value=1)
            loc.first.inner_text = AsyncMock(return_value="   ")
        elif sel == '[role="alert"]':
            loc.count = AsyncMock(return_value=0)
        else:
            loc.count = AsyncMock(return_value=1)
            loc.first.inner_text = AsyncMock(return_value=" Account blocked ")
        return loc

    page.locator = locator
    assert await SharkAuth._extract_page_error(page) == "Account blocked"


@pytest.mark.asyncio
async def test_extract_page_error_none_when_page_is_clean():
    page = MagicMock()
    page.locator.return_value.count = AsyncMock(return_value=0)
    assert await SharkAuth._extract_page_error(page) is None


@pytest.mark.asyncio
async def test_screenshot_failure_is_not_fatal(tmp_path):
    auth = SharkAuth(make_config(tmp_path))
    page = MagicMock()
    page.screenshot = AsyncMock(side_effect=RuntimeError("page closed"))
    await auth._save_failure_screenshot(page)  # must not raise


def test_find_chromium_prefers_playwright_browsers_path(tmp_path, monkeypatch):
    chrome = tmp_path / "chromium-1234" / "chrome-linux64" / "chrome"
    chrome.parent.mkdir(parents=True)
    chrome.write_text("")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    assert SharkAuth._find_chromium() == str(chrome)


def test_find_chromium_none_when_nothing_installed(tmp_path, monkeypatch):
    import glob

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(glob, "glob", lambda _p: [])
    assert SharkAuth._find_chromium() is None


# --- token file -------------------------------------------------------------------------


def test_corrupt_token_file_is_ignored_not_fatal(tmp_path):
    (tmp_path / "shark2mqtt_tokens.json").write_text("{not json")
    assert SharkAuth(make_config(tmp_path))._load_tokens() is None


def test_token_file_with_wrong_types_is_ignored(tmp_path):
    (tmp_path / "shark2mqtt_tokens.json").write_text(json.dumps({"auth0_id_token": ["x"]}))
    assert SharkAuth(make_config(tmp_path))._load_tokens() is None


def test_token_file_with_unknown_keys_still_loads(tmp_path):
    """An older or newer version's extra field mustn't cost the login."""
    (tmp_path / "shark2mqtt_tokens.json").write_text(json.dumps({
        "auth0_refresh_token": "r", "something_new": 1}))
    tokens = SharkAuth(make_config(tmp_path))._load_tokens()
    assert tokens is not None and tokens.auth0_refresh_token == "r"


def test_failed_token_write_leaves_the_old_file_and_no_temp(tmp_path, monkeypatch):
    path = tmp_path / "shark2mqtt_tokens.json"
    path.write_text(json.dumps({"auth0_refresh_token": "old"}))
    auth = SharkAuth(make_config(tmp_path))
    auth._tokens = TokenData(auth0_refresh_token="new")

    def fail(*_a):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError):
        auth._save_tokens()
    assert json.loads(path.read_text())["auth0_refresh_token"] == "old"
    assert list(tmp_path.glob("*.tmp")) == []


def test_ayla_tokens_persist_across_restart(tmp_path):
    auth = SharkAuth(make_config(tmp_path))
    expiry = datetime(2030, 1, 1, tzinfo=timezone.utc)
    auth.update_ayla_tokens("A", "R", expiry)
    path = tmp_path / "shark2mqtt_tokens.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    again = SharkAuth(make_config(tmp_path))
    again._tokens = again._load_tokens()
    assert (again.ayla_access_token, again.ayla_refresh_token) == ("A", "R")
    assert again.ayla_token_expiry == expiry


@pytest.mark.parametrize("raw,expected", [
    ("2030-01-01T00:00:00", datetime(2030, 1, 1, tzinfo=timezone.utc)),  # naive = UTC
    ("garbage", None),
    (None, None),
])
def test_ayla_expiry_parsing(tmp_path, raw, expected):
    auth = SharkAuth(make_config(tmp_path))
    auth._tokens = TokenData(ayla_token_expiry=raw)
    assert auth.ayla_token_expiry == expected


def test_no_tokens_means_no_token_properties(tmp_path):
    auth = SharkAuth(make_config(tmp_path))
    assert (auth.id_token, auth.ayla_access_token, auth.ayla_refresh_token,
            auth.ayla_token_expiry) == (None, None, None, None)


# --- refresh grant details --------------------------------------------------------------


class Auth0:
    """A one-route token endpoint on loopback."""

    def __init__(self, status, body):
        self.status, self.body, self.calls = status, body, []

    async def __aenter__(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        async def handler(request):
            self.calls.append(await request.json())
            return web.json_response(self.body, status=self.status)

        app = web.Application()
        app.router.add_post("/oauth/token", handler)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        return self

    async def __aexit__(self, *a):
        await self.server.close()

    def point(self, auth):
        auth._region = dataclasses.replace(
            auth._region, auth0_token_url=str(self.server.make_url("/oauth/token")))


@pytest.mark.asyncio
async def test_rotated_refresh_token_is_saved(tmp_path):
    async with Auth0(200, {"id_token": "ID2", "refresh_token": "R2"}) as a0:
        auth = SharkAuth(make_config(tmp_path))
        a0.point(auth)
        auth._tokens = TokenData(auth0_refresh_token="R1")
        await auth._refresh_auth0_token()
        assert a0.calls[0]["refresh_token"] == "R1"
        saved = json.loads((tmp_path / "shark2mqtt_tokens.json").read_text())
        assert (saved["auth0_id_token"], saved["auth0_refresh_token"]) == ("ID2", "R2")


@pytest.mark.asyncio
async def test_unrotated_refresh_token_is_kept(tmp_path):
    async with Auth0(200, {"id_token": "ID2"}) as a0:
        auth = SharkAuth(make_config(tmp_path))
        a0.point(auth)
        auth._tokens = TokenData(auth0_refresh_token="R1")
        await auth._refresh_auth0_token()
        assert auth._tokens.auth0_refresh_token == "R1"


@pytest.mark.asyncio
async def test_refresh_reply_without_id_token_does_not_start_a_browser(tmp_path):
    async with Auth0(200, {"access_token": "only"}) as a0:
        auth = SharkAuth(make_config(tmp_path))
        a0.point(auth)
        auth._tokens = TokenData(auth0_refresh_token="R1")
        auth._browser_authenticate = AsyncMock()
        with pytest.raises(SharkAuthTransientError):
            await auth.ensure_authenticated()
        auth._browser_authenticate.assert_not_awaited()


@pytest.mark.asyncio
async def test_cached_id_token_is_used_without_any_request(tmp_path):
    (tmp_path / "shark2mqtt_tokens.json").write_text(json.dumps({
        "auth0_id_token": "cached", "auth0_refresh_token": "R"}))
    auth = SharkAuth(make_config(tmp_path))
    auth._refresh_auth0_token = AsyncMock()
    auth._browser_authenticate = AsyncMock()
    assert await auth.ensure_authenticated() == "cached"
    auth._refresh_auth0_token.assert_not_awaited()
    auth._browser_authenticate.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_tokens_at_all_goes_straight_to_the_browser(tmp_path):
    auth = SharkAuth(make_config(tmp_path))

    async def login():
        auth._tokens = TokenData(auth0_id_token="fresh")

    auth._refresh_auth0_token = AsyncMock()
    auth._browser_authenticate = AsyncMock(side_effect=login)
    assert await auth.ensure_authenticated() == "fresh"
    auth._refresh_auth0_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_backoff_blocks_before_any_request(tmp_path):
    auth = SharkAuth(make_config(tmp_path))
    auth._backoff_until = datetime.now(timezone.utc).timestamp() + 600
    auth._refresh_auth0_token = AsyncMock()
    auth._browser_authenticate = AsyncMock()
    with pytest.raises(SharkAuthError, match="backoff"):
        await auth.ensure_authenticated()
    auth._refresh_auth0_token.assert_not_awaited()
    auth._browser_authenticate.assert_not_awaited()
