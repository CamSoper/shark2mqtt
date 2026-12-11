"""SHK-10, 11, 12, 23: fewer cloud calls, checked input, no secrets on disk."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import main as main_mod
from src import map_render
from src.ayla_api import AylaApi, MardData
from src.config import Settings
from src.har_scrub import scrub_har_data, scrub_har_file
from src.http_util import DownloadTooLarge, read_capped
from src.main import CommandRouter
from src.mqtt_client import MqttClient
from src.shark_device import SharkVacuum
from src.skegox_api import SkegoxApi

from .conftest import make_skegox_device


def settings(**kw) -> Settings:
    base = dict(shark_username="u", shark_password="p", mqtt_host="h")
    base.update(kw)
    return Settings(_env_file=None, **base)


class Msgs:
    def __init__(self, items):
        self.items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.items:
            return self.items.pop(0)
        raise StopAsyncIteration


def msg(topic, payload):
    return SimpleNamespace(topic=SimpleNamespace(value=topic), payload=payload)


async def listen(client, messages, devices, handler=None, event=None):
    fake = AsyncMock()
    fake.messages = Msgs(messages)
    client._client = fake
    handler = handler or AsyncMock()
    await client.command_listener(handler, devices, event)
    return handler


def robot(dsn="D1"):
    v = SharkVacuum.from_skegox(make_skegox_device(dsn=dsn))
    v.floor_id = "F1"
    return v


# --- SHK-10: fewer cloud calls ------------------------------------------------


@pytest.mark.asyncio
async def test_skegox_roster_is_cached(tmp_path):
    api = SkegoxApi(settings(token_dir=str(tmp_path)), MagicMock())
    api._user_id, api._household_id = "u", "h"
    api._request = AsyncMock(return_value={"items": [{"deviceId": "A"}]})
    api.get_device = AsyncMock(return_value={"deviceId": "A"})
    await api.get_all_devices()
    await api.get_all_devices()
    assert api._request.await_count == 1
    api._device_list_at -= 3601  # age it past the TTL
    await api.get_all_devices()
    assert api._request.await_count == 2


@pytest.mark.asyncio
async def test_failed_robot_forces_a_roster_refresh(tmp_path):
    api = SkegoxApi(settings(token_dir=str(tmp_path)), MagicMock())
    api._user_id, api._household_id = "u", "h"
    api._request = AsyncMock(return_value={"items": [{"deviceId": "A"}]})
    api.get_device = AsyncMock(side_effect=RuntimeError("404"))
    await api.get_all_devices()
    await api.get_all_devices()
    assert api._request.await_count == 2


@pytest.mark.asyncio
async def test_ayla_mard_cached_by_datapoint_url(tmp_path):
    ayla = AylaApi(settings(token_dir=str(tmp_path)), MagicMock())
    v = SharkVacuum({"dsn": "AC1", "product_name": "Bot"})
    url = ayla._region.ayla_device_url.rstrip("/") + "/apiv1/dp/1.json"
    v._properties["Mobile_App_Room_Definition"] = url
    body = json.dumps({"areas": []}).encode()
    ayla._fetch_file_datapoint = AsyncMock(return_value=body)
    first = await ayla._fetch_mard(v)
    second = await ayla._fetch_mard(v)
    assert first is second
    assert ayla._fetch_file_datapoint.await_count == 1
    # A new file URL for the same robot replaces the old entry.
    v._properties["Mobile_App_Room_Definition"] = url.replace("1.json", "2.json")
    await ayla._fetch_mard(v)
    assert ayla._fetch_file_datapoint.await_count == 2
    assert len(ayla._mard_cache) == 1


@pytest.mark.asyncio
async def test_ayla_skips_offline_robots_when_asked(tmp_path):
    ayla = AylaApi(settings(token_dir=str(tmp_path)), MagicMock())
    ayla.list_devices = AsyncMock(return_value=[
        {"dsn": "ON", "connection_status": "Online"},
        {"dsn": "OFF", "connection_status": "Offline"},
    ])
    ayla.get_device_properties = AsyncMock(return_value=[])
    ayla._fetch_mard = AsyncMock(return_value=MardData({}, [], None))
    vacs = await ayla.get_devices(skip_offline=True)
    assert [v.dsn for v in vacs] == ["ON", "OFF"]
    fetched = [c.args[0] for c in ayla.get_device_properties.await_args_list]
    # The offline one is read once to see whether it's really gone (issue
    # #74), then skipped until the hourly recheck.
    assert fetched == ["ON", "OFF"]
    ayla._fetch_mard.assert_awaited_once()
    await ayla.get_devices(skip_offline=True)
    fetched = [c.args[0] for c in ayla.get_device_properties.await_args_list]
    assert fetched == ["ON", "OFF", "ON"]


@pytest.mark.asyncio
async def test_missing_skegox_mard_is_retried_later_not_every_poll(monkeypatch, mock_mqtt):
    calls = []

    async def fetch(api, dsn, name):
        calls.append(dsn)
        return MardData({}, [], None)

    monkeypatch.setattr(main_mod, "_fetch_skegox_mard", fetch)
    cache = {}
    device = robot()
    args = (AsyncMock(), mock_mqtt, settings(map_image=False), device, {}, cache, {}, {}, {}, set(), {}, False)
    await main_mod._process_skegox_device(*args)
    await main_mod._process_skegox_device(*args)
    assert calls == ["D1"]
    cache["D1"] = (cache["D1"][0] - main_mod.SKEGOX_MARD_RETRY_SECONDS - 1, cache["D1"][1])
    await main_mod._process_skegox_device(*args)
    assert calls == ["D1", "D1"]


@pytest.mark.asyncio
async def test_clean_mode_does_not_wake_the_poller():
    client = MqttClient(settings())
    client._publish = AsyncMock()
    ev = asyncio.Event()
    await listen(client, [
        msg("shark2mqtt/D1/clean_mode", b"Matrix"),
        msg("shark2mqtt/D1/clean_mode/state", b"Matrix"),
    ], {"D1": robot()}, event=ev)
    assert not ev.is_set()
    await listen(client, [msg("shark2mqtt/D1/command", b"start")], {"D1": robot()}, event=ev)
    assert ev.is_set()


# --- SHK-11: checked input ------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_commands_never_reach_the_cloud():
    client = MqttClient(settings())
    handler = await listen(client, [
        msg("shark2mqtt/D1/command", b"self_destruct"),
        msg("shark2mqtt/D1/send_command", json.dumps({"command": "Operating_Mode"}).encode()),
        msg("shark2mqtt/D1/send_command", b"vacuum_and_mop"),
    ], {"D1": robot()})
    handler.send_command.assert_awaited_once_with("D1", "vacuum_and_mop")


@pytest.mark.asyncio
async def test_bad_levels_are_not_stored():
    client = MqttClient(settings())
    handler = await listen(client, [
        msg("shark2mqtt/D1/set_fan_speed", b"ludicrous"),
        msg("shark2mqtt/D1/set_water_flow", b"x" * 500),
        msg("shark2mqtt/D1/set_fan_speed", b"Max"),
    ], {"D1": robot()})
    assert client._fan_speed_overrides == {"D1": "max"}
    assert client._water_flow_overrides == {}
    handler.set_fan_speed.assert_awaited_once_with("D1", "max")
    handler.set_water_flow.assert_not_awaited()


@pytest.mark.parametrize("params", [
    {"rooms": []},
    {"rooms": "x" * 65},
    {"rooms": [1, 2]},
    {"rooms": ["Kitchen"] * 33},
    {"rooms": ["Kitchen"], "clean_count": 4},
    {"rooms": ["Kitchen"], "clean_count": True},
    {"rooms": ["Kitchen"], "mode": "Turbo"},
    {"rooms": ["Kitchen"], "clean_type": "steam"},
])
@pytest.mark.asyncio
async def test_clean_rooms_rejects_bad_params(params):
    client = MqttClient(settings())
    payload = json.dumps({"command": "clean_rooms", "params": params}).encode()
    handler = await listen(client, [msg("shark2mqtt/D1/send_command", payload)], {"D1": robot()})
    handler.clean_rooms.assert_not_awaited()


@pytest.mark.asyncio
async def test_clean_rooms_accepts_good_params():
    client = MqttClient(settings())
    payload = json.dumps({"command": "clean_rooms", "params": {
        "rooms": [" Kitchen ", "Den"], "clean_count": "2", "mode": "UltraClean",
    }}).encode()
    handler = await listen(client, [msg("shark2mqtt/D1/send_command", payload)], {"D1": robot()})
    kw = handler.clean_rooms.await_args.kwargs
    assert kw["clean_count"] == 2 and kw["mode"] == "UltraClean" and kw["clean_type"] == "dry"
    assert len(kw["rooms"]) == 2


@pytest.mark.asyncio
async def test_router_rate_limits_each_robot():
    api = AsyncMock()
    router = CommandRouter(api, AsyncMock(), {})
    for _ in range(main_mod.COMMAND_RATE_LIMIT + 5):
        await router.send_command("D1", "locate")
    await router.send_command("D2", "locate")
    assert api.send_command.await_count == main_mod.COMMAND_RATE_LIMIT + 1


# --- SHK-12: the DEBUG HAR -----------------------------------------------------


def har_fixture():
    return {"log": {"entries": [{
        "request": {
            "url": "https://login.sharkninja.com/u/login?state=abc&ui=1",
            "headers": [{"name": "Cookie", "value": "auth0=secret"},
                        {"name": "Accept", "value": "*/*"},
                        {"name": "Authorization", "value": "Bearer tok"}],
            "cookies": [{"name": "auth0", "value": "secret"}],
            "queryString": [{"name": "state", "value": "abc"}, {"name": "ui", "value": "1"}],
            "postData": {"text": "username=me%40x.com&password=hunter2"},
        },
        "response": {
            "headers": [{"name": "Set-Cookie", "value": "s=1"},
                        {"name": "Location", "value": "com.sharkninja.shark://cb?code=CODE123&state=abc"}],
            "cookies": [{"name": "s", "value": "1"}],
            "redirectURL": "com.sharkninja.shark://cb?code=CODE123&state=abc",
            "content": {"mimeType": "application/json", "text": '{"access_token":"tok"}'},
        },
    }]}}


def test_scrub_har_removes_secrets():
    text = json.dumps(scrub_har_data(har_fixture()))
    for secret in ("hunter2", "secret", "CODE123", "Bearer tok", "access_token", "state=abc"):
        assert secret not in text, secret
    assert "ui=1" in text and "*/*" in text


def test_scrub_har_file_is_private_and_deletes_junk(tmp_path):
    p = tmp_path / "auth_debug.har"
    p.write_text(json.dumps(har_fixture()))
    os.chmod(p, 0o644)
    scrub_har_file(p)
    assert "hunter2" not in p.read_text()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    p.write_text("not json {")
    scrub_har_file(p)
    assert not p.exists()


def test_old_har_is_scrubbed_at_startup(tmp_path):
    from src.shark_auth import SharkAuth

    p = tmp_path / "auth_debug.har"
    p.write_text(json.dumps(har_fixture()))
    SharkAuth(settings(token_dir=str(tmp_path)))
    assert "hunter2" not in p.read_text()


# --- SHK-23: untrusted downloads and maps --------------------------------------


class FakeResp:
    def __init__(self, chunks, length=None):
        self.content_length = length
        self.content = SimpleNamespace(iter_chunked=self._iter)
        self._chunks = chunks

    async def _iter(self, n):
        for c in self._chunks:
            yield c


@pytest.mark.asyncio
async def test_read_capped():
    assert await read_capped(FakeResp([b"ab", b"cd"]), limit=4) == b"abcd"
    with pytest.raises(DownloadTooLarge):
        await read_capped(FakeResp([b"abc", b"de"]), limit=4)
    with pytest.raises(DownloadTooLarge):
        await read_capped(FakeResp([], length=5), limit=4)


@pytest.mark.parametrize("url", [
    "http://ads-field.aylanetworks.com/apiv1/dp/1.json",   # not https
    "https://evil.example/apiv1/dp/1.json",                # not Ayla
    "https://ads-field.aylanetworks.com.evil.example/x",  # look-alike
    "https://evilaylanetworks.com/x",                      # suffix trick
    42,
])
@pytest.mark.asyncio
async def test_ayla_token_never_sent_off_host(tmp_path, url):
    ayla = AylaApi(settings(token_dir=str(tmp_path)), MagicMock())
    if isinstance(url, str):
        url = url.replace("ads-field.aylanetworks.com", ayla._region.ayla_device_url.split("//")[1].split("/")[0])
    ayla._request = AsyncMock()
    assert await ayla._fetch_file_datapoint(url) is None
    ayla._request.assert_not_awaited()


def _mard_with(points, w=None, h=None):
    mard = {"areas": [{"area_meta_data": "UserRoom:1", "user_room_name": "Den",
                       "points": points}]}
    if w is not None:
        grid = _pb(3, w) + _pb(4, h) + _pb_bytes(6, b"\x00")
        mard["mapStatePbFloorBase64String"] = base64.b64encode(_pb_bytes(5, grid)).decode()
    return json.dumps(mard).encode()


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pb(field, value):
    return _varint(field << 3) + _varint(value)


def _pb_bytes(field, data):
    return _varint(field << 3 | 2) + _varint(len(data)) + data


def test_map_drops_non_finite_and_absurd_points():
    pts = [{"x": 0, "y": 0}, {"x": 10, "y": 0}, {"x": 10, "y": 10},
           {"x": "nan", "y": 1}, {"x": 1e12, "y": 1}]
    svg = map_render.render_map_svg(_mard_with(pts))
    assert svg and "nan" not in svg.lower() and "1000000000000" not in svg


def _grid_mard(w, h):
    grid = _pb(3, w) + _pb(4, h) + _pb_bytes(6, b"\x01" * (w * h))
    return {"mapStatePbFloorBase64String": base64.b64encode(_pb_bytes(5, grid)).decode()}


def test_huge_floor_grid_is_not_drawn(monkeypatch):
    monkeypatch.setattr(map_render, "MAX_GRID_CELLS", 100)
    assert map_render.decode_floor_grid(_grid_mard(10, 10)) is not None
    assert map_render.decode_floor_grid(_grid_mard(11, 10)) is None


@pytest.mark.asyncio
async def test_ayla_field_host_is_allowed(tmp_path):
    ayla = AylaApi(settings(token_dir=str(tmp_path)), MagicMock())
    ayla._request = AsyncMock(return_value={"datapoint": {"file": "http://s3/x"}})
    await ayla._fetch_file_datapoint("https://ads-field-1a2b.aylanetworks.com/apiv1/dp/1.json")
    ayla._request.assert_awaited_once()


@pytest.mark.asyncio
async def test_rate_limited_level_is_not_remembered():
    client = MqttClient(settings())
    handler = AsyncMock()
    handler.set_fan_speed.return_value = False  # dropped by the rate limit
    ev = asyncio.Event()
    await listen(client, [msg("shark2mqtt/D1/set_fan_speed", b"max")], {"D1": robot()}, handler, ev)
    assert client._fan_speed_overrides == {}
    assert not ev.is_set()


@pytest.mark.asyncio
async def test_clean_rooms_is_forgiving_about_case_and_numbers():
    client = MqttClient(settings())
    payload = json.dumps({"command": "clean_rooms", "params": {
        "rooms": ["Kitchen "], "clean_count": 2.0, "mode": "ultraclean", "clean_type": "Dry",
    }}).encode()
    handler = await listen(client, [msg("shark2mqtt/D1/send_command", payload)], {"D1": robot()})
    kw = handler.clean_rooms.await_args.kwargs
    assert (kw["clean_count"], kw["mode"], kw["clean_type"]) == (2, "UltraClean", "dry")


# --- SHK-25: room source priority ----------------------------------------------


def test_choose_rooms_priority():
    from src.main import _choose_rooms

    sk = MardData({"AZ_1": "Den"}, ["Den"], "F_SK")
    ay = MardData({"AZ_2": "Hall"}, ["Hall"], "F_AY")
    empty = MardData({}, [], None)
    dev = robot()
    dev.rooms = ["Skegox List Room"]
    assert _choose_rooms(dev, sk, ay, ("F_RL", ["X"]))[0] == "Skegox MARD"
    assert _choose_rooms(dev, empty, ay, ("F_RL", ["X"]))[:2] == ("Ayla MARD", ["Hall"])
    # The skegox Robot_Room_List beats the Ayla one.
    assert _choose_rooms(dev, empty, None, ("F_RL", ["X"])) is None
    dev.rooms = []
    assert _choose_rooms(dev, empty, None, ("F_RL", ["X"])) == (
        "Ayla Robot_Room_List fallback", ["X"], None, "F_RL",
    )
    assert _choose_rooms(dev, empty, None, None) is None
