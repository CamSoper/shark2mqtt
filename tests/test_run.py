"""main.run(): --auth-once, and the clients are always closed.

SharkAuth and the two API clients are replaced with stubs; no network.
"""

from __future__ import annotations

import asyncio
import signal
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import main as main_mod
from src.config import Settings
from src.shark_device import SharkVacuum

from .conftest import make_skegox_device


def settings(tmp_path, **kw) -> Settings:
    base = dict(shark_username="u", shark_password="p", mqtt_host="h", token_dir=str(tmp_path))
    base.update(kw)
    return Settings(_env_file=None, **base)


@pytest.fixture
def stubs(monkeypatch):
    s = MagicMock()
    s.auth = MagicMock(id_token="tok")
    s.auth.ensure_authenticated = AsyncMock(return_value="tok")
    s.skegox = MagicMock()
    s.skegox.get_all_devices = AsyncMock(return_value=[])
    s.skegox.close = AsyncMock()
    s.ayla = MagicMock()
    s.ayla.get_devices = AsyncMock(return_value=[])
    s.ayla.close = AsyncMock()
    s.connected = AsyncMock()
    monkeypatch.setattr(main_mod, "SharkAuth", lambda config: s.auth)
    monkeypatch.setattr(main_mod, "SkegoxApi", lambda config, auth: s.skegox)
    monkeypatch.setattr(main_mod, "AylaApi", lambda config, auth: s.ayla)
    monkeypatch.setattr(main_mod, "MqttClient", lambda config: MagicMock())
    monkeypatch.setattr(main_mod, "_run_connected", s.connected)
    yield s


def _drop_signal_handlers():
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.remove_signal_handler(sig)


@pytest.mark.asyncio
async def test_auth_once_lists_skegox_robots_and_exits(tmp_path, stubs):
    stubs.skegox.get_all_devices.return_value = [make_skegox_device(dsn="S1")]
    await main_mod.run(settings(tmp_path, auth_once=True, shark_household_id="HH"))
    stubs.auth.ensure_authenticated.assert_awaited_once()
    stubs.skegox.set_household.assert_called_once_with("HH")
    stubs.ayla.get_devices.assert_not_awaited()  # skegox had robots
    stubs.connected.assert_not_awaited()  # never starts the MQTT loop
    stubs.skegox.close.assert_awaited_once()
    stubs.ayla.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_auth_once_falls_back_to_ayla(tmp_path, stubs):
    stubs.ayla.get_devices.return_value = [SharkVacuum({"dsn": "A1"})]
    await main_mod.run(settings(tmp_path, auth_once=True))
    stubs.skegox.set_household.assert_not_called()
    stubs.ayla.get_devices.assert_awaited_once()
    stubs.connected.assert_not_awaited()


@pytest.mark.asyncio
async def test_auth_once_without_token_touches_no_device_api(tmp_path, stubs):
    stubs.auth.id_token = None
    await main_mod.run(settings(tmp_path, auth_once=True))
    stubs.skegox.get_all_devices.assert_not_awaited()
    stubs.ayla.get_devices.assert_not_awaited()
    stubs.connected.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_closes_clients_even_when_the_loop_fails(tmp_path, stubs):
    stubs.connected.side_effect = RuntimeError("boom")
    try:
        with pytest.raises(RuntimeError):
            await main_mod.run(settings(tmp_path, shark_household_id="HH"))
    finally:
        _drop_signal_handlers()
    stubs.skegox.set_household.assert_called_once_with("HH")
    stubs.skegox.close.assert_awaited_once()
    stubs.ayla.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_hands_the_loop_a_shared_device_map_and_router(tmp_path, stubs):
    try:
        await main_mod.run(settings(tmp_path))
    finally:
        _drop_signal_handlers()
    args = stubs.connected.await_args.args
    config, _mqtt, api, ayla, auth, router, devices_map, prefetch, stop = args
    assert (api, ayla, auth) == (stubs.skegox, stubs.ayla, stubs.auth)
    assert isinstance(router, main_mod.CommandRouter) and router._devices is devices_map
    assert isinstance(prefetch, main_mod.AylaPrefetch)
    assert isinstance(stop, asyncio.Event) and not stop.is_set()
