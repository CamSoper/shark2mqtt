"""Auth0 authentication and token management.

Handles the full auth cascade:
1. Load cached tokens from disk
2. Refresh via Auth0 refresh_token grant (no browser)
3. Browser login (headed Chromium under Xvfb when DISPLAY is set)

The circuit breaker (consecutive failures, backoff, browser launches per
day) is persisted next to the token file, so a container that restarts
after an auth failure does not get a fresh allowance of browser logins.
"""

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import tempfile
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import aiohttp
from pydantic import BaseModel

from .config import Settings
from .har_scrub import scrub_har_file
from .const import AUTH0_CUSTOM_SCHEME, AUTH0_SCOPES, REGIONS, RegionConfig
from .exc import (
    SharkAuthDailyLimitError,
    SharkAuthError,
    SharkAuthLockedError,
    SharkAuthTransientError,
)

logger = logging.getLogger(__name__)

TOKEN_FILENAME = "shark2mqtt_tokens.json"
# Circuit-breaker state, kept apart from the token file so that file's
# format (which the HA add-on and manual-login users rely on) never changes.
AUTH_STATE_FILENAME = "shark2mqtt_authstate.json"
# Written only at LOG_LEVEL=DEBUG, and scrubbed (SHK-12).
DEBUG_HAR_FILENAME = "auth_debug.har"

# Circuit breaker limits
MAX_CONSECUTIVE_FAILURES = 2
BACKOFF_SECONDS = 30 * 60  # 30 minutes
MAX_BROWSER_LAUNCHES_PER_DAY = 3
# Auth0 5xx or unreachable: shorter than a lockout, but enough that a
# command burst can't hammer it.
TRANSIENT_BACKOFF_SECONDS = 5 * 60
# Failure screenshots kept in TOKEN_DIR (oldest are deleted).
MAX_FAILURE_SCREENSHOTS = 5
# Auth0 errors that mean the refresh token itself is dead, so only a new
# login can help. Anything else (429, 5xx, network) must not start a browser.
_DEAD_REFRESH_ERRORS = frozenset({"invalid_grant"})


class TokenData(BaseModel):
    """Persisted authentication tokens."""

    auth0_refresh_token: str | None = None
    auth0_id_token: str | None = None
    auth0_access_token: str | None = None
    ayla_access_token: str | None = None
    ayla_refresh_token: str | None = None
    ayla_token_expiry: str | None = None
    saved_at: str | None = None


def parse_auth_redirect(url: Any, expected_state: str) -> str | None:
    """The auth code from Auth0's custom-scheme redirect, or None.

    A redirect carrying a different `state` than the one we sent isn't
    ours and is ignored.
    """
    if not isinstance(url, str) or not url.startswith(AUTH0_CUSTOM_SCHEME):
        return None
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    code = (qs.get("code") or [None])[0]
    state = (qs.get("state") or [None])[0]
    if state is not None and state != expected_state:
        logger.warning("Ignoring an auth redirect with an unexpected state")
        return None
    return code or None


def chromium_launch_kwargs(
    headless: bool, chromium_path: str | None, sandbox: bool,
) -> dict[str, Any]:
    """Arguments for chromium.launch(). Without the sandbox (root, or a
    container that can't run it) Chromium needs --no-sandbox."""
    args = [] if sandbox else ["--no-sandbox", "--disable-setuid-sandbox"]
    kwargs: dict[str, Any] = {
        "headless": headless,
        "args": args,
        "chromium_sandbox": sandbox,
    }
    if not headless:
        args.append("--disable-gpu")
        kwargs["executable_path"] = chromium_path
        logger.debug("Using Chromium at %s", chromium_path)
    return kwargs


class SharkAuth:
    # Set once Chromium's sandbox has failed to start in this process.
    _sandbox_failed = False
    """Manages Auth0 authentication lifecycle."""

    def __init__(self, config: Settings) -> None:
        self._config = config
        self._region: RegionConfig = REGIONS[config.shark_region]
        self._token_path = Path(config.token_dir) / TOKEN_FILENAME
        self._tokens: TokenData | None = None
        self._state_path = Path(config.token_dir) / AUTH_STATE_FILENAME
        # A login HAR left by an older version still holds the password.
        scrub_har_file(Path(config.token_dir) / DEBUG_HAR_FILENAME)
        # One refresh at a time: a poll and a command that both hit a 401
        # must not send two refresh grants or launch two browsers.
        self._lock = asyncio.Lock()

        # Circuit breaker state (wall-clock, persisted across restarts)
        self._consecutive_failures = 0
        self._backoff_until: float = 0  # time.time() epoch
        self._browser_launches_today: int = 0
        self._browser_launch_day: str = ""  # UTC date, ISO format
        # Bumped by every finished refresh/browser attempt. A caller that
        # waited on the lock while an attempt FAILED gets that failure
        # instead of starting another one (no second browser in seconds).
        self._attempt_gen = 0
        self._last_failure: SharkAuthError | None = None
        self._state_salt = secrets.token_hex(8)
        self._load_state()

    @property
    def id_token(self) -> str | None:
        """Current Auth0 id_token for Ayla sign-in."""
        return self._tokens.auth0_id_token if self._tokens else None

    @property
    def ayla_access_token(self) -> str | None:
        return self._tokens.ayla_access_token if self._tokens else None

    @property
    def ayla_refresh_token(self) -> str | None:
        return self._tokens.ayla_refresh_token if self._tokens else None

    @property
    def ayla_token_expiry(self) -> datetime | None:
        """Saved Ayla token expiry, so a restart can reuse a live token."""
        raw = self._tokens.ayla_token_expiry if self._tokens else None
        if not raw:
            return None
        try:
            expiry = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return expiry

    def update_ayla_tokens(
        self,
        access_token: str,
        refresh_token: str,
        expiry: datetime,
    ) -> None:
        """Called by AylaApi after sign-in or refresh to persist Ayla tokens."""
        if not self._tokens:
            self._tokens = TokenData()
        self._tokens.ayla_access_token = access_token
        self._tokens.ayla_refresh_token = refresh_token
        self._tokens.ayla_token_expiry = expiry.isoformat()
        self._save_tokens()

    async def ensure_authenticated(
        self, force_refresh: bool = False, stale_token: str | None = None,
    ) -> str:
        """Return a valid Auth0 id_token, refreshing if needed.

        Auth cascade:
        1. Load cached tokens from disk
        2. Try Auth0 refresh_token grant
        3. Launch the browser login (if browser_login is on), but only when
           Auth0 said the refresh token is dead, never on a 429/5xx/outage

        force_refresh: the caller got a 401 with the current token.
        stale_token: the token that got the 401. If another caller already
        replaced it while this one waited for the lock, the new token is
        returned instead of refreshing a second time.

        Raises SharkAuthError if all methods fail.
        """
        self._check_backoff()
        gen = self._attempt_gen
        async with self._lock:
            self._check_backoff()
            if self._attempt_gen != gen and self._last_failure is not None:
                err = self._last_failure
                raise type(err)(f"{err} (attempt made by another caller)")
            return await self._ensure_authenticated_locked(force_refresh, stale_token)

    def _check_backoff(self) -> None:
        if time.time() < self._backoff_until:
            remaining = int(self._backoff_until - time.time())
            raise SharkAuthError(
                f"Auth backoff active, {remaining}s remaining. "
                "Too many recent failures."
            )

    async def _ensure_authenticated_locked(
        self, force_refresh: bool, stale_token: str | None,
    ) -> str:
        # Step 1: Load cached tokens
        if not self._tokens:
            self._tokens = self._load_tokens()

        if force_refresh and self._tokens:
            current = self._tokens.auth0_id_token
            if stale_token is not None and current and current != stale_token:
                # Someone else refreshed while we waited for the lock.
                logger.debug("Auth0 id_token already refreshed by another caller")
                return current
            # Invalidate the stale id_token the caller got a 401 with
            self._tokens.auth0_id_token = None

        # If we have a valid id_token, return it
        if self._tokens and self._tokens.auth0_id_token:
            logger.debug("Using cached Auth0 id_token")
            return self._tokens.auth0_id_token

        try:
            # Step 2: Try refresh_token grant
            if self._tokens and self._tokens.auth0_refresh_token:
                try:
                    await self._refresh_auth0_token()
                    self._record_success()
                    return self._tokens.auth0_id_token  # type: ignore[return-value]
                except (SharkAuthTransientError, SharkAuthLockedError) as e:
                    # Rate-limited or unreachable: the refresh token may
                    # still be fine, and a browser login would only add load
                    # and risk a lockout. Back off and retry the refresh.
                    logger.warning("Auth0 refresh_token grant failed (transient): %s", e)
                    raise
                except SharkAuthError as e:
                    logger.warning("Auth0 refresh_token grant failed: %s", e)

            # Step 3: Try browser auth
            if not self._config.browser_login:
                raise SharkAuthError(
                    "Shark login needed: no usable token, and browser login "
                    "is turned off (BROWSER_LOGIN=false). Put a fresh "
                    "shark2mqtt_tokens.json in the token directory, then "
                    "restart."
                )
            await self._browser_authenticate()
            self._record_success()
            return self._tokens.auth0_id_token  # type: ignore[return-value]
        except SharkAuthError as e:
            self._record_failure(e)
            raise

    def _record_success(self) -> None:
        self._attempt_gen += 1
        self._last_failure = None
        if self._consecutive_failures or self._backoff_until:
            self._consecutive_failures = 0
            self._backoff_until = 0
            self._save_state()

    def _record_failure(self, err: SharkAuthError) -> None:
        self._attempt_gen += 1
        self._last_failure = err
        self._consecutive_failures += 1
        backoff = 0
        if isinstance(err, SharkAuthDailyLimitError):
            # No point re-sending a dead refresh token every 30 minutes
            # until the allowance resets: wait for the next UTC day.
            now = datetime.now(timezone.utc)
            tomorrow = datetime.combine(
                now.date() + timedelta(days=1), datetime.min.time(), timezone.utc,
            )
            backoff = max(int((tomorrow - now).total_seconds()), 60)
        elif isinstance(err, SharkAuthLockedError):
            backoff = BACKOFF_SECONDS
        elif self._consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            backoff = BACKOFF_SECONDS
        elif isinstance(err, SharkAuthTransientError):
            backoff = TRANSIENT_BACKOFF_SECONDS
        if backoff:
            self._backoff_until = max(self._backoff_until, time.time() + backoff)
            logger.error(
                "Auth circuit breaker tripped after %d failure(s). "
                "Backing off for %d minutes.",
                self._consecutive_failures,
                backoff // 60,
            )
        self._save_state()

    async def _refresh_auth0_token(self) -> None:
        """Exchange Auth0 refresh_token for a new id_token."""
        if not self._tokens or not self._tokens.auth0_refresh_token:
            raise SharkAuthError("No Auth0 refresh token available")

        payload = {
            "grant_type": "refresh_token",
            "client_id": self._region.auth0_client_id,
            "refresh_token": self._tokens.auth0_refresh_token,
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    self._region.auth0_token_url, json=payload
                ) as resp:
                    status = resp.status
                    data = await _json_or_empty(resp)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise SharkAuthTransientError(f"Auth0 unreachable: {e}") from e

        if status != 200:
            error = data.get("error", "unknown")
            desc = data.get("error_description", "")
            if status == 429:
                raise SharkAuthLockedError(f"Auth0 rate limited: {error} {desc}")
            if status >= 500:
                raise SharkAuthTransientError(
                    f"Auth0 refresh failed ({status}): {error} {desc}"
                )
            if error in _DEAD_REFRESH_ERRORS:
                # The refresh token is dead; a new login is the only fix.
                raise SharkAuthError(
                    f"Auth0 refresh failed ({status}): {error} {desc}"
                )
            # Some other 4xx (or an HTML error page): a browser login uses
            # the same client and would not help. Back off instead.
            raise SharkAuthTransientError(
                f"Auth0 refresh failed ({status}): {error} {desc}. If this "
                "persists, log in again (--auth-once, or a fresh "
                "shark2mqtt_tokens.json)."
            )
        if "id_token" not in data:
            raise SharkAuthTransientError("Auth0 refresh returned no id_token")

        self._tokens.auth0_id_token = data["id_token"]
        self._tokens.auth0_access_token = data.get("access_token")
        # Auth0 may rotate the refresh token
        if "refresh_token" in data:
            self._tokens.auth0_refresh_token = data["refresh_token"]
        self._save_tokens()
        logger.info("Auth0 token refreshed successfully")

    async def _browser_authenticate(self) -> None:
        """Authenticate via the Chromium browser login with PKCE.

        Launches Playwright, navigates to Auth0 login, fills credentials,
        intercepts the custom-scheme redirect to extract the auth code,
        and exchanges it for tokens.
        """
        self._check_browser_rate_limit()
        self._record_browser_launch()

        from patchright.async_api import async_playwright

        state = secrets.token_urlsafe(16)
        verifier, challenge = self.generate_pkce_pair()
        authorize_url = self.build_authorize_url(state, challenge)

        # Use headed mode if DISPLAY is set (e.g., via xvfb-run).
        # Headed mode bypasses Cloudflare Turnstile CAPTCHA.
        # In Docker, use: xvfb-run python -m src.main
        has_display = bool(os.environ.get("DISPLAY"))
        chromium_path = self._find_chromium() if has_display else None
        headless = not has_display or chromium_path is None

        if headless:
            logger.info("Launching headless browser for Auth0 login")
        else:
            logger.info("Launching headed browser for Auth0 login (DISPLAY=%s)", os.environ["DISPLAY"])

        auth_code_future: asyncio.Future[str] = asyncio.get_event_loop().create_future()

        async with async_playwright() as p:
            # Chromium's sandbox can't run as root, and the HA add-on runs us
            # as root, so there it stays off. As any other user, try it
            # first and fall back if the container can't support it (SHK-22).
            # Most Docker setups can't run it (seccomp blocks user
            # namespaces), so a failure is remembered for this process.
            sandbox = os.geteuid() != 0 and not SharkAuth._sandbox_failed
            try:
                browser = await p.chromium.launch(
                    **chromium_launch_kwargs(headless, chromium_path, sandbox),
                )
            except Exception as exc:
                if not sandbox:
                    raise
                SharkAuth._sandbox_failed = True
                logger.info(
                    "Chromium didn't start with its sandbox (%s); starting it "
                    "without. Normal in most containers.",
                    str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__,
                )
                browser = await p.chromium.launch(
                    **chromium_launch_kwargs(headless, chromium_path, False),
                )
            debug_har: str | None = None
            context = None
            try:
                context_kwargs: dict[str, Any] = {}
                if self._config.log_level.upper() == "DEBUG":
                    debug_har = str(Path(self._config.token_dir) / DEBUG_HAR_FILENAME)
                    context_kwargs["record_har_path"] = debug_har
                    logger.debug("Recording HAR to %s", debug_har)

                context = await browser.new_context(**context_kwargs)
                page = await context.new_page()

                # Use CDP (Chrome DevTools Protocol) to intercept the auth code.
                # Auth0's /authorize/resume returns a 302 to the custom scheme
                # com.sharkninja.shark://...?code=...&state=...
                # Chromium can't navigate to custom schemes, so Playwright's
                # route/response handlers don't catch it. CDP's
                # Network.requestWillBeSent with redirectResponse does.
                cdp = await context.new_cdp_session(page)

                def _on_cdp_request(params: dict) -> None:
                    url = params.get("request", {}).get("url", "")
                    code = parse_auth_redirect(url, state)
                    if code and not auth_code_future.done():
                        logger.info("Auth code captured via CDP redirect")
                        auth_code_future.set_result(code)

                cdp.on("Network.requestWillBeSent", _on_cdp_request)
                await cdp.send("Network.enable")

                auth_error: Exception | None = None
                # Tracks how far the flow got, so a failure can report whether
                # navigation itself failed, or the email/password was rejected.
                auth_step = "navigate"
                try:
                    # Navigate to Auth0 authorize. Kept inside this try (not
                    # before it) so a navigation failure — e.g. the login
                    # page not loading at all, as opposed to the Turnstile
                    # checkbox getting stuck — still gets a screenshot and
                    # becomes a SharkAuthError, so it properly trips the
                    # circuit breaker instead of escaping as a raw
                    # patchright/Playwright exception that bypasses backoff.
                    await page.goto(authorize_url, wait_until="domcontentloaded")
                    auth_step = "email"

                    # Fill email — Auth0 uses a multi-step flow
                    username_input = page.locator(
                        'input[name="username"], input[type="email"]'
                    ).first
                    await username_input.wait_for(state="visible", timeout=15000)
                    await username_input.fill(self._config.shark_username)

                    # Handle Cloudflare Turnstile CAPTCHA if present
                    # The checkbox is inside an iframe from challenges.cloudflare.com
                    try:
                        turnstile_frame = page.frame_locator(
                            'iframe[src*="challenges.cloudflare.com"]'
                        )
                        checkbox = turnstile_frame.locator(
                            'input[type="checkbox"], '
                            'label, '
                            'body'
                        ).first
                        # Wait briefly for Turnstile to load
                        await page.wait_for_timeout(2000)
                        if await page.locator('iframe[src*="challenges.cloudflare.com"]').count() > 0:
                            logger.debug("Turnstile CAPTCHA detected, clicking")
                            await checkbox.click(timeout=10000)
                            # Wait for Turnstile to verify
                            await page.wait_for_timeout(5000)
                    except Exception as captcha_err:
                        logger.debug("CAPTCHA handling: %s", captcha_err)

                    # Click Continue/Submit (Auth0 uses "Continue" button)
                    submit_btn = page.locator(
                        'button[type="submit"]:not([aria-hidden="true"]), '
                        'button:has-text("Continue"):not([aria-hidden="true"])'
                    ).first
                    try:
                        await submit_btn.click(timeout=10000)
                    except Exception as click_err:
                        logger.debug(
                            "Continue click failed (%s); pressing Enter instead",
                            type(click_err).__name__,
                        )
                        await username_input.press("Enter")

                    # Wait for password field to appear (second step)
                    password_input = page.locator(
                        'input[name="password"], input[type="password"]'
                    ).locator("visible=true").first
                    await password_input.wait_for(state="visible", timeout=30000)
                    # Password field appeared, so the email was accepted.
                    # A failure from here on is a rejected password, not email.
                    auth_step = "password"
                    await password_input.fill(self._config.shark_password)

                    # Submit password via Enter key (more reliable than button click)
                    logger.debug("Submitting password")
                    await password_input.press("Enter")
                    logger.debug("Password submitted, waiting for response")

                    # Wait for page navigation after password submit
                    await page.wait_for_timeout(3000)

                    # Handle passkey enrollment interstitial
                    try:
                        skip_btn = page.locator('text="Continue without passkeys"')
                        await skip_btn.click(timeout=10000)
                        logger.debug("Skipped passkey enrollment")
                    except Exception:
                        pass  # Interstitial may not appear

                    # Wait for the redirect interception to capture the code
                    code = await asyncio.wait_for(auth_code_future, timeout=60)
                    logger.info("Auth code captured from redirect")

                except Exception as exc:
                    auth_error = exc
                    # Scrape any visible Auth0 error and note which step we
                    # reached, then screenshot — all while the page is alive.
                    # This turns an opaque timeout into a self-diagnosing log
                    # line (e.g. a rejected email vs. a rejected password).
                    page_error = await self._extract_page_error(page)
                    if page_error:
                        logger.error(
                            "Auth0 rejected login at the %s step: %r",
                            auth_step,
                            page_error,
                        )
                    else:
                        logger.error(
                            "Browser auth failed at the %s step "
                            "(no visible error message on page)",
                            auth_step,
                        )
                    await self._save_failure_screenshot(page)

            finally:
                try:
                    if context is not None:
                        # The HAR is written when the context closes, not
                        # when the browser does.
                        with contextlib.suppress(Exception):
                            await context.close()
                    await browser.close()
                finally:
                    if debug_har:
                        # Closing the browser writes the HAR; strip the
                        # password, cookies and codes out of it right away.
                        scrub_har_file(debug_har)

            if auth_error is not None:
                if isinstance(auth_error, (asyncio.TimeoutError, TimeoutError)):
                    raise SharkAuthError(
                        "Browser auth timed out waiting for redirect. "
                        "Check credentials or screenshot in TOKEN_DIR."
                    )
                raise SharkAuthError(
                    f"Browser auth failed: {auth_error}"
                ) from auth_error

        # Exchange code for tokens
        await self.exchange_code_for_tokens(code, verifier)

    # --- Browser helpers ---

    @staticmethod
    def _find_chromium() -> str | None:
        """Find the full Chromium binary (not headless shell)."""
        import glob
        browsers_path = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
        patterns = []
        if browsers_path:
            patterns.append(f"{browsers_path}/chromium-*/chrome-linux*/chrome")
        patterns.extend([
            os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome"),
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
        ])
        for pattern in patterns:
            matches = glob.glob(pattern)
            if matches:
                logger.debug("Found Chromium at %s", matches[0])
                return matches[0]
        return None

    # --- Screenshot helpers ---

    @staticmethod
    async def _extract_page_error(page: Any) -> str | None:
        """Scrape the visible Auth0 error message from the login page.

        Auth0's New and Classic Universal Login render validation/credential
        errors in a handful of known elements. Return the first non-empty
        message found, or None.
        """
        selectors = [
            'span[id^="error-element-"]',  # New ULP field error
            ".ulp-input-error-message",  # New ULP field error (alt)
            '[role="alert"]',  # New ULP page-level alert
            "span.animated.fadeInUp",  # Classic ULP error text
            "div.error-cloud",  # Classic ULP error banner
        ]
        for selector in selectors:
            try:
                loc = page.locator(selector)
                if await loc.count() == 0:
                    continue
                text = (await loc.first.inner_text()).strip()
                if text:
                    return text
            except Exception:
                continue
        return None

    async def _save_failure_screenshot(self, page: Any) -> None:
        """Save a screenshot on auth failure for debugging."""
        try:
            screenshot_path = str(
                Path(self._config.token_dir)
                / f"auth_failure_{int(time.time())}.png"
            )
            await page.screenshot(path=screenshot_path)
            logger.error("Auth failure screenshot saved to %s", screenshot_path)
        except Exception:
            logger.debug("Could not save failure screenshot")
        self._prune_failure_screenshots()

    def _prune_failure_screenshots(self) -> None:
        """Keep only the newest few auth_failure_*.png files in TOKEN_DIR."""
        try:
            shots = sorted(
                Path(self._config.token_dir).glob("auth_failure_*.png"),
                key=lambda p: p.stat().st_mtime,
            )
            for old in shots[:-MAX_FAILURE_SCREENSHOTS]:
                old.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not prune failure screenshots", exc_info=True)

    @staticmethod
    def generate_pkce_pair() -> tuple[str, str]:
        """Generate a PKCE code_verifier and code_challenge pair."""
        verifier = secrets.token_urlsafe(32)
        challenge_bytes = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(challenge_bytes).rstrip(b"=").decode("ascii")
        return verifier, challenge

    def build_authorize_url(self, state: str, code_challenge: str) -> str:
        """Build the Auth0 /authorize URL with PKCE params."""
        params = {
            "response_type": "code",
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
            "client_id": self._region.auth0_client_id,
            "redirect_uri": self._region.auth0_redirect_uri,
            "scope": AUTH0_SCOPES,
            "state": state,
            "prompt": "login",
        }
        return f"{self._region.auth0_url}/authorize?{urlencode(params)}"

    async def exchange_code_for_tokens(
        self, code: str, code_verifier: str
    ) -> None:
        """Exchange an authorization code for Auth0 tokens."""
        payload = {
            "grant_type": "authorization_code",
            "client_id": self._region.auth0_client_id,
            "code_verifier": code_verifier,
            "code": code,
            "redirect_uri": self._region.auth0_redirect_uri,
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    self._region.auth0_token_url, json=payload
                ) as resp:
                    status = resp.status
                    data = await _json_or_empty(resp)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise SharkAuthError(f"Auth0 code exchange failed: {e}") from e
        if status != 200 or "id_token" not in data:
            error = data.get("error", "unknown")
            desc = data.get("error_description", "")
            raise SharkAuthError(
                f"Auth0 code exchange failed ({status}): {error} {desc}"
            )

        if not self._tokens:
            self._tokens = TokenData()
        self._tokens.auth0_id_token = data["id_token"]
        self._tokens.auth0_access_token = data.get("access_token")
        self._tokens.auth0_refresh_token = data.get("refresh_token")
        self._save_tokens()
        logger.info("Auth0 code exchange successful")

    # --- Token persistence ---

    def _load_tokens(self) -> TokenData | None:
        """Load tokens from disk."""
        if not self._token_path.exists():
            logger.debug("No token file found at %s", self._token_path)
            return None
        try:
            data = json.loads(self._token_path.read_text())
            tokens = TokenData(**data)
            logger.info("Loaded cached tokens from %s", self._token_path)
            return tokens
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning("Failed to load token file: %s", e)
            return None

    def _save_tokens(self) -> None:
        """Atomically write tokens to disk."""
        if not self._tokens:
            return

        self._tokens.saved_at = datetime.now(timezone.utc).isoformat()
        self._token_path.parent.mkdir(parents=True, exist_ok=True)

        fd, tmp_path = tempfile.mkstemp(
            dir=self._token_path.parent, suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as f:
                f.write(self._tokens.model_dump_json(indent=2))
            os.replace(tmp_path, self._token_path)
            logger.debug("Tokens saved to %s", self._token_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    # --- Circuit breaker helpers ---

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).date().isoformat()

    def _creds_fingerprint(self) -> str:
        """A salted, slow one-way fingerprint of the login settings.

        Only used to notice that the username/password/region changed. It
        sits next to the token file, which is worth more than the password,
        but it's still a slow KDF so it can't be cheaply brute-forced.
        """
        cached = getattr(self, "_creds_fp", None)
        if cached and cached[0] == self._state_salt:
            return cached[1]
        raw = "\0".join([
            str(self._config.shark_username),
            str(self._config.shark_password),
            str(self._config.shark_region),
        ]).encode()
        fp = hashlib.pbkdf2_hmac("sha256", raw, self._state_salt.encode(), 100_000).hex()[:32]
        self._creds_fp = (self._state_salt, fp)
        return fp

    def _token_mtime(self) -> float | None:
        try:
            return self._token_path.stat().st_mtime
        except OSError:
            return None

    def _load_state(self) -> None:
        """Load the persisted circuit breaker, if any. Never raises."""
        try:
            data = json.loads(self._state_path.read_text())
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            logger.warning("Ignoring unreadable auth state file %s", self._state_path)
            return
        if isinstance(data, dict) and isinstance(data.get("salt"), str):
            self._state_salt = data["salt"]
        try:
            self._consecutive_failures = int(data.get("consecutive_failures", 0))
            self._backoff_until = float(data.get("backoff_until", 0))
            self._browser_launches_today = int(data.get("browser_launches_today", 0))
            self._browser_launch_day = str(data.get("browser_launch_day", ""))
        except (TypeError, ValueError, AttributeError):
            logger.warning("Ignoring malformed auth state file %s", self._state_path)
            self._consecutive_failures = 0
            self._backoff_until = 0
            self._browser_launches_today = 0
            self._browser_launch_day = ""
            return
        # Never trust a backoff further out than the longest we set (a Pi
        # that boots before NTP syncs can carry a wild clock).
        self._backoff_until = min(self._backoff_until, time.time() + 86400)
        changed = []
        if data.get("token_mtime") != self._token_mtime():
            changed.append("token file")
        if data.get("creds") != self._creds_fingerprint():
            changed.append("Shark login settings")
        if (self._consecutive_failures or self._backoff_until) and changed:
            # A fresh token file (e.g. a manual login with BROWSER_LOGIN=false)
            # or a corrected password, then a restart: try again right away.
            # The browser launches/day count is kept regardless.
            logger.info(
                "%s changed since the last auth failure; clearing backoff",
                " and ".join(changed).capitalize(),
            )
            self._consecutive_failures = 0
            self._backoff_until = 0
            return
        if self._backoff_until > time.time():
            logger.warning(
                "Auth backoff carried over from before restart: %d min left",
                int(self._backoff_until - time.time()) // 60,
            )

    def _save_state(self) -> None:
        """Atomically persist the circuit breaker (0600). Never raises."""
        data = {
            "token_mtime": self._token_mtime(),
            "salt": self._state_salt,
            "creds": self._creds_fingerprint(),
            "consecutive_failures": self._consecutive_failures,
            "backoff_until": self._backoff_until,
            "browser_launches_today": self._browser_launches_today,
            "browser_launch_day": self._browser_launch_day,
        }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                dir=self._state_path.parent, suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(data, f)
                os.replace(tmp_path, self._state_path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise
        except OSError:
            logger.warning("Could not save auth state to %s", self._state_path, exc_info=True)

    def _check_browser_rate_limit(self) -> None:
        """Check if we've exceeded browser launch limits."""
        today = self._today()
        if today != self._browser_launch_day:
            self._browser_launches_today = 0
            self._browser_launch_day = today

        if self._browser_launches_today >= MAX_BROWSER_LAUNCHES_PER_DAY:
            raise SharkAuthDailyLimitError(
                f"Browser launch limit ({MAX_BROWSER_LAUNCHES_PER_DAY}/day) reached. "
                "Waiting until tomorrow to prevent account lockout."
            )

    def _record_browser_launch(self) -> None:
        """Record a browser launch for rate limiting (persisted at once)."""
        today = self._today()
        if today != self._browser_launch_day:
            self._browser_launches_today = 0
            self._browser_launch_day = today
        self._browser_launches_today += 1
        self._save_state()


async def _json_or_empty(resp: aiohttp.ClientResponse) -> dict[str, Any]:
    """Parse a JSON body, or {} for an HTML error page or garbage."""
    try:
        data = await resp.json(content_type=None)
    except (ValueError, aiohttp.ClientError):
        return {}
    return data if isinstance(data, dict) else {}
