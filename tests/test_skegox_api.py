"""Skegox API: discovery, the presigned MARD fetch, and write guards.

Against the loopback FakeCloud (tests/test_http_layer.py); nothing reaches
SharkNinja.
"""

from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock

import aiohttp
import pytest

from src.const import OperatingMode
from src.exc import SharkAuthError, SkegoxApiError
from src.skegox_api import SkegoxApi

from .test_http_layer import FakeCloud, fake_auth, settings


def jwt(sub: str) -> str:
    claims = base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).decode().rstrip("=")
    return f"hdr.{claims}.sig"


HH_PATH = "/skegox/householdsEndUser"


def api_for(cloud, session, tmp_path, token=None, **kw):
    return SkegoxApi(settings(tmp_path, **kw), fake_auth(token or jwt("auth0|USER1")),
                     session=session, region=cloud.region())


@pytest.mark.asyncio
async def test_discover_reads_user_from_jwt_and_finds_household(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", HH_PATH, (200, {"households": ["HH1", "HH2"]}))
        api = api_for(cloud, session, tmp_path)
        await api.discover()
        assert (api._user_id, api._household_id) == ("USER1", "HH1")
        assert cloud.calls[0]["path"] == HH_PATH


@pytest.mark.asyncio
async def test_discover_keeps_a_configured_household(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        api = api_for(cloud, session, tmp_path, token=jwt("plainsub"))
        api.set_household("MINE")
        await api.discover()
        assert (api._user_id, api._household_id) == ("plainsub", "MINE")
        assert cloud.calls == []


@pytest.mark.asyncio
async def test_discover_without_token_is_an_auth_error(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        api = SkegoxApi(settings(tmp_path), fake_auth(None), session=session,
                        region=cloud.region())
        with pytest.raises(SharkAuthError):
            await api.discover()
        assert cloud.calls == []


@pytest.mark.asyncio
async def test_no_household_is_not_rechecked_every_poll(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", HH_PATH, (200, {"households": []}))
        api = api_for(cloud, session, tmp_path)
        assert await api.get_all_devices() == []
        assert await api.get_all_devices() == []
        assert len(cloud.calls) == 1
        # Past the recheck window it asks again.
        api._no_household_at -= 10**6
        assert await api.get_all_devices() == []
        assert len(cloud.calls) == 2


@pytest.mark.asyncio
async def test_list_devices_accepts_list_dict_and_single_shapes(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        path = "/skegox/devicesEndUserController/HH/users/U"
        cloud.on("GET", path, (200, [{"deviceId": "A"}]), (200, {"deviceId": "B"}),
                 (200, {"items": [{"deviceId": "C"}]}))
        api = api_for(cloud, session, tmp_path)
        api._user_id = "U"
        api.set_household("HH")
        assert await api.list_devices() == [{"deviceId": "A"}]
        assert await api.list_devices() == [{"deviceId": "B"}]
        assert await api.list_devices() == [{"deviceId": "C"}]


@pytest.mark.asyncio
async def test_failed_robot_forces_a_roster_reread(tmp_path):
    api = SkegoxApi(settings(tmp_path), fake_auth())
    api._user_id = "U"
    api.set_household("HH")
    api._request = AsyncMock(return_value={"items": [{"deviceId": "A"}, {"snd": "B"}, {}]})
    api.get_device = AsyncMock(side_effect=[SkegoxApiError("gone"), {"deviceId": "B"}])
    assert await api.get_all_devices() == [{"deviceId": "B"}]
    assert api.last_failed == {"A"}
    assert api._device_list is None  # roster re-read next poll


@pytest.mark.asyncio
async def test_auth_error_on_one_robot_is_not_swallowed(tmp_path):
    api = SkegoxApi(settings(tmp_path), fake_auth())
    api._user_id = "U"
    api.set_household("HH")
    api._request = AsyncMock(return_value={"items": [{"deviceId": "A"}]})
    api.get_device = AsyncMock(side_effect=SharkAuthError("expired"))
    with pytest.raises(SharkAuthError):
        await api.get_all_devices()


@pytest.mark.asyncio
async def test_401_retry_still_failing_raises(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        path = "/skegox/devicesEndUserController/HH/devices/S"
        cloud.on("GET", path, (401, {}), (500, {"msg": "still bad"}))
        auth = fake_auth()
        api = SkegoxApi(settings(tmp_path), auth, session=session, region=cloud.region())
        api.set_household("HH")
        with pytest.raises(SkegoxApiError, match="500"):
            await api.get_device("S")
        assert len(cloud.calls) == 2
        auth.ensure_authenticated.assert_awaited_once()


@pytest.mark.asyncio
async def test_401_with_failing_auth_makes_no_second_request(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        path = "/skegox/devicesEndUserController/HH/devices/S"
        cloud.on("GET", path, (401, {}))
        auth = fake_auth()
        auth.ensure_authenticated = AsyncMock(side_effect=SharkAuthError("backoff"))
        api = SkegoxApi(settings(tmp_path), auth, session=session, region=cloud.region())
        api.set_household("HH")
        with pytest.raises(SharkAuthError):
            await api.get_device("S")
        assert len(cloud.calls) == 1


@pytest.mark.asyncio
async def test_writes_need_a_household(tmp_path):
    api = SkegoxApi(settings(tmp_path), fake_auth())
    api._request = AsyncMock()
    for call in (api.get_device("S"), api.send_command("S", "start"),
                 api.fetch_property_file("S", "MARD")):
        with pytest.raises(SharkAuthError, match="household"):
            await call
    api._request.assert_not_awaited()


# --- commands ---------------------------------------------------------------------


async def desired_writes(tmp_path, call, **kw):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("PATCH", "/skegox/devicesEndUserController/HH/devices/S", (200, {}))
        api = SkegoxApi(settings(tmp_path, **kw), fake_auth(), session=session,
                        region=cloud.region())
        api.set_household("HH")
        await call(api)
        return [c["json"]["shadow"]["properties"]["desired"] for c in cloud.calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("command,expected", [
    ("start", {"Operating_Mode": int(OperatingMode.START)}),
    ("stop", {"Operating_Mode": int(OperatingMode.STOP)}),
    ("locate", {"Find_Device": 1}),
    ("mop", {"Operating_Mode": int(OperatingMode.MOP)}),
    ("pause", {"Operating_Mode": 1}),
])
async def test_skegox_commands(tmp_path, command, expected):
    assert await desired_writes(tmp_path, lambda a: a.send_command("S", command)) == [expected]


@pytest.mark.asyncio
async def test_skegox_pause_honours_pause_operating_mode(tmp_path):
    writes = await desired_writes(tmp_path, lambda a: a.send_command("S", "pause"),
                                  pause_operating_mode=0)
    assert writes == [{"Operating_Mode": 0}]


@pytest.mark.asyncio
async def test_skegox_unknown_command_and_speed_send_nothing(tmp_path):
    async def call(api):
        await api.send_command("S", "explode")
        await api.set_fan_speed("S", "ludicrous")

    assert await desired_writes(tmp_path, call) == []


@pytest.mark.asyncio
async def test_skegox_fan_speed(tmp_path):
    writes = await desired_writes(tmp_path, lambda a: a.set_fan_speed("S", "normal"))
    assert writes == [{"Power_Mode": 1}]


@pytest.mark.asyncio
async def test_skegox_failed_area_write_does_not_start_the_robot(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("PATCH", "/skegox/devicesEndUserController/HH/devices/S", (500, {}))
        api = SkegoxApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region())
        api.set_household("HH")
        with pytest.raises(SkegoxApiError):
            await api.clean_rooms("S", ["Den"], "F1", use_v3=False)
        assert len(cloud.calls) == 1  # no Operating_Mode=2 after the failure


# --- presigned MARD fetch ------------------------------------------------------------


PF = "/skegox/devicesEndUserController/HH/devices/S/property-files"


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", [
    (200, {"files": [], "count": 0}),
    (200, {"files": [{"name": "MARD"}]}),  # no presignedUrl
    (200, {"files": [{"presignedUrl": 42}]}),
    (200, ["not", "a", "dict"]),
    (404, {"msg": "no such property"}),
])
async def test_property_file_missing_or_broken_is_none(tmp_path, wrapper):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", PF, wrapper)
        api = api_for(cloud, session, tmp_path)
        api.set_household("HH")
        assert await api.fetch_property_file("S", "MARD") is None
        assert len(cloud.calls) == 1


class FakeS3Session:
    def __init__(self, status=200, body=b"MARD", raise_exc=None):
        self.status, self.body, self.raise_exc, self.urls = status, body, raise_exc, []
        self.closed = False

    def get(self, url):
        outer = self

        class Ctx:
            async def __aenter__(self):
                outer.urls.append(url)
                if outer.raise_exc:
                    raise outer.raise_exc
                from unittest.mock import MagicMock

                resp = MagicMock(status=outer.status, content_length=len(outer.body))

                async def chunks(_n):
                    yield outer.body

                resp.content.iter_chunked = chunks
                return resp

            async def __aexit__(self, *a):
                return False

        return Ctx()


@pytest.mark.asyncio
@pytest.mark.parametrize("session,expected", [
    (FakeS3Session(body=b"{\"areas\": []}"), b"{\"areas\": []}"),
    (FakeS3Session(status=403), None),
    (FakeS3Session(raise_exc=aiohttp.ClientError("reset")), None),
])
async def test_presigned_fetch(tmp_path, session, expected):
    api = SkegoxApi(settings(tmp_path), fake_auth(), session=session)
    api.set_household("HH")
    api._request = AsyncMock(return_value={"files": [{"presignedUrl": "https://s3.example/m"}]})
    assert await api.fetch_property_file("S", "MARD") == expected
    assert session.urls == ["https://s3.example/m"]
    # The S3 GET is a plain one: no bearer token goes to S3.
    api._request.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_is_idempotent(tmp_path):
    api = SkegoxApi(settings(tmp_path), fake_auth())
    session = await api._get_session()
    assert await api._get_session() is session
    await api.close()
    assert session.closed and api._session is None
    await api.close()
