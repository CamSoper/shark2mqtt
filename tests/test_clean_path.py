"""Room clean end to end: MQTT message -> CommandRouter -> API -> the wire.

The pieces are tested on their own elsewhere; this pins the whole path that
makes a robot move, per model family (V3 dict vs legacy Areas_To_Clean
list) and per backend (skegox vs Ayla), against the loopback FakeCloud.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from src import main as main_mod
from src.ayla_api import AylaApi
from src.main import CommandRouter
from src.mqtt_client import MqttClient
from src.shark_device import SharkVacuum
from src.skegox_api import SkegoxApi

from .conftest import make_skegox_device
from .test_http_layer import FakeCloud, fake_auth, settings

SK_PATH = "/skegox/devicesEndUserController/HH/devices/S1"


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
    return SimpleNamespace(topic=SimpleNamespace(value=topic), payload=payload.encode())


def skegox_robot(v3: bool) -> SharkVacuum:
    raw = make_skegox_device(dsn="S1")
    reported = raw["shadow"]["properties"]["reported"]
    reported["Robot_Room_List"] = {"value": "FL1:AZ_1:AZ_2"}
    if v3:
        reported["AreasToClean_V3"] = {"value": ""}
    v = SharkVacuum.from_skegox(raw)
    v.room_name_map = {"AZ_1": "Kitchen", "AZ_2": "Den"}
    v.rooms = ["Kitchen", "Den"]
    return v


async def press(tmp_path, cloud, session, devices, messages):
    cfg = settings(tmp_path)
    sk = SkegoxApi(cfg, fake_auth(), session=session, region=cloud.region())
    sk.set_household("HH")
    ay = AylaApi(cfg, fake_auth(), session=session, region=cloud.region())
    ay._access_token = "a1"
    ay._token_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    router = CommandRouter(sk, ay, devices)
    client = MqttClient(cfg)
    fake = AsyncMock()
    fake.messages = Msgs(messages)
    client._client = fake
    client._publish = AsyncMock()
    await client.command_listener(router, devices, None)
    return router


@pytest.mark.asyncio
@pytest.mark.parametrize("v3", [True, False])
async def test_room_button_on_skegox_robot(tmp_path, v3):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("PATCH", SK_PATH, (200, {}))
        robot = skegox_robot(v3)
        assert robot.has_areas_v3 is v3
        await press(tmp_path, cloud, session, {"S1": robot},
                    [msg("shark2mqtt/S1/clean_room", json.dumps({"room": "Kitchen"}))])
        desired = [c["json"]["shadow"]["properties"]["desired"] for c in cloud.calls]
        if v3:
            assert len(desired) == 1
            assert json.loads(desired[0]["AreasToClean_V3"]) == {
                "areas_to_clean": {"UserRoom": ["AZ_1"]}, "clean_count": 1,
                "floor_id": "FL1", "cleantype": "dry",
            }
        else:
            assert json.loads(desired[0]["Areas_To_Clean"]) == {
                "floor_id": "FL1", "areas_to_clean": ["UserRoom:AZ_1"], "clean_count": 1,
            }
            assert desired[1] == {"Operating_Mode": 2}


@pytest.mark.asyncio
async def test_matrix_clean_rooms_on_ayla_robot_goes_to_ayla(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        for prop in ("SET_Areas_To_Clean", "SET_Operating_Mode"):
            cloud.on("POST", f"/ayla/apiv1/dsns/A1/properties/{prop}/datapoints.json", (201, {}))
        robot = SharkVacuum({"dsn": "A1", "connection_status": "Online"})
        robot.floor_id = "FA"
        robot.rooms = ["Hall"]
        payload = json.dumps({"command": "clean_rooms", "params": {
            "rooms": ["Hall"], "mode": "UltraClean", "clean_count": 2}})
        await press(tmp_path, cloud, session, {"A1": robot},
                    [msg("shark2mqtt/A1/send_command", payload)])
        assert all(c["path"].startswith("/ayla/") for c in cloud.calls)
        first = json.loads(cloud.calls[0]["json"]["datapoint"]["value"])
        assert first == {"floor_id": "FA", "areas_to_clean": ["UltraClean:Hall"],
                         "clean_count": 2}
        assert cloud.calls[1]["json"] == {"datapoint": {"value": 2}}


@pytest.mark.asyncio
async def test_room_button_flood_is_rate_limited(tmp_path, monkeypatch):
    """A stuck automation pressing a room button can't hammer the cloud."""
    monkeypatch.setattr(main_mod, "COMMAND_RATE_LIMIT", 3)
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("PATCH", SK_PATH, (200, {}))
        robot = skegox_robot(v3=True)
        presses = [msg("shark2mqtt/S1/clean_room", json.dumps({"room": "Den"}))] * 10
        await press(tmp_path, cloud, session, {"S1": robot}, presses)
        assert len(cloud.calls) == 3


@pytest.mark.asyncio
async def test_room_without_floor_sends_nothing(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("PATCH", SK_PATH, (200, {}))
        robot = skegox_robot(v3=False)
        robot.floor_id = ""
        await press(tmp_path, cloud, session, {"S1": robot},
                    [msg("shark2mqtt/S1/clean_room", json.dumps({"room": "Den"})),
                     msg("shark2mqtt/S1/send_command",
                         json.dumps({"command": "clean_room", "room": "Den"}))])
        assert cloud.calls == []
