"""SHK-22: Chromium's sandbox is on unless we're root, with a fallback."""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.shark_auth import chromium_launch_kwargs


def test_sandbox_on_for_non_root():
    kw = chromium_launch_kwargs(False, "/x/chrome", sandbox=True)
    assert kw["chromium_sandbox"] is True
    assert "--no-sandbox" not in kw["args"]
    assert kw["executable_path"] == "/x/chrome" and "--disable-gpu" in kw["args"]


def test_headless_has_no_executable_override():
    kw = chromium_launch_kwargs(True, None, sandbox=False)
    assert "executable_path" not in kw and kw["headless"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("euid,always_fail,expected", [
    (1000, False, [True, False]),  # non-root: sandbox first, then the fallback
    (0, False, [False]),           # root (the add-on): never tries the sandbox
    (0, True, [False]),            # root failure: raised, no second attempt
])
async def test_launch_falls_back_without_sandbox(
    monkeypatch, tmp_path, euid, always_fail, expected,
):
    import patchright.async_api as pw

    from src.config import Settings
    from src.shark_auth import SharkAuth

    tried = []
    browser = MagicMock()
    browser.new_context = AsyncMock(side_effect=RuntimeError("stop here"))
    browser.close = AsyncMock()

    async def launch(**kw):
        tried.append(kw["chromium_sandbox"])
        if kw["chromium_sandbox"] or always_fail:
            raise RuntimeError("No usable sandbox!")
        return browser

    @contextlib.asynccontextmanager
    async def fake_playwright():
        yield MagicMock(chromium=MagicMock(launch=launch))

    monkeypatch.setattr(pw, "async_playwright", fake_playwright)
    monkeypatch.setattr(SharkAuth, "_sandbox_failed", False)
    monkeypatch.setattr("os.geteuid", lambda: euid)
    monkeypatch.delenv("DISPLAY", raising=False)
    auth = SharkAuth(Settings(_env_file=None, shark_username="u", shark_password="p",
                              mqtt_host="h", token_dir=str(tmp_path)))
    auth._check_browser_rate_limit = lambda: None
    auth._record_browser_launch = lambda: None
    with pytest.raises(Exception):
        await auth._browser_authenticate()
    assert tried == expected
    if always_fail:
        browser.close.assert_not_awaited()
    else:
        browser.close.assert_awaited()
        # Remembered: the next login doesn't try the sandbox again.
        tried.clear()
        with pytest.raises(Exception):
            await auth._browser_authenticate()
        assert tried == [False]
