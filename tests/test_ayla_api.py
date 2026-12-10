"""Ayla API: error handling, token lifecycle and the writes that move a robot.

Every request goes to the loopback FakeCloud (tests/test_http_layer.py) or a
stub; nothing reaches Ayla. What matters here: an Ayla error never loops or
hammers the cloud, a dead token is replaced through the Auth0 cascade (not
replayed), and clean/command writes carry the payloads the robot expects.
"""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from src.ayla_api import AylaApi, MardData, debug_dump_mard_structure, parse_mard
from src.const import OperatingMode
from src.exc import AylaApiError, SharkAuthError

from .test_http_layer import FakeCloud, ayla_tokens, fake_auth, settings

DEV = "/ayla/apiv1/devices.json"
REFRESH = "/ayla-login/users/refresh_token.json"
SIGN_IN = "/ayla-login/api/v1/token_sign_in"


def datapoints(dsn: str, prop: str) -> str:
    return f"/ayla/apiv1/dsns/{dsn}/properties/{prop}/datapoints.json"


def live(api: AylaApi, token="a1", refresh="r1") -> AylaApi:
    """An API holding a token that is good for another hour."""
    api._access_token, api._refresh_token = token, refresh
    api._token_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    return api


def paths(cloud: FakeCloud) -> list[tuple[str, str]]:
    return [(c["method"], c["path"]) for c in cloud.calls]


# --- sign-in and refresh ----------------------------------------------------------


@pytest.mark.asyncio
async def test_rejected_sign_in_raises_and_saves_nothing(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("POST", SIGN_IN, (401, {"error": "bad token"}))
        auth = fake_auth()
        api = AylaApi(settings(tmp_path), auth, session=session, region=cloud.region())
        with pytest.raises(SharkAuthError, match="401"):
            await api.sign_in("idtok")
        auth.update_ayla_tokens.assert_not_called()
        assert api._access_token is None


@pytest.mark.asyncio
async def test_sign_in_persists_tokens_and_expiry(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("POST", SIGN_IN, (200, {"access_token": "A", "refresh_token": "R",
                                         "expires_in": 600}))
        auth = fake_auth()
        api = AylaApi(settings(tmp_path), auth, session=session, region=cloud.region())
        await api.sign_in("idtok")
        access, refresh, expiry = auth.update_ayla_tokens.call_args.args
        assert (access, refresh) == ("A", "R")
        left = (expiry - datetime.now(timezone.utc)).total_seconds()
        assert 590 < left <= 600
        # 10 minutes left is more than the 5-minute refresh buffer.
        assert not api.token_expiring_soon


@pytest.mark.asyncio
async def test_refresh_without_any_refresh_token_makes_no_request(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        api = AylaApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region())
        with pytest.raises(SharkAuthError, match="No Ayla refresh token"):
            await api.refresh_auth()
        assert cloud.calls == []


@pytest.mark.asyncio
async def test_refresh_falls_back_to_the_saved_refresh_token(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("POST", REFRESH, (200, ayla_tokens(2)))
        auth = fake_auth()
        auth.ayla_refresh_token = "saved-r"
        api = AylaApi(settings(tmp_path), auth, session=session, region=cloud.region())
        await api.refresh_auth()
        assert cloud.calls[0]["json"] == {"user": {"refresh_token": "saved-r"}}
        assert api._access_token == "a2"
        auth.update_ayla_tokens.assert_called_once()


@pytest.mark.asyncio
async def test_rejected_refresh_raises(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("POST", REFRESH, (401, {"error": "expired"}))
        auth = fake_auth()
        api = live(AylaApi(settings(tmp_path), auth, session=session, region=cloud.region()))
        with pytest.raises(SharkAuthError, match="refresh failed"):
            await api.refresh_auth()
        auth.update_ayla_tokens.assert_not_called()


@pytest.mark.asyncio
async def test_restart_reuses_a_saved_token_that_is_still_good(tmp_path):
    """A restart must not spend a refresh on a token with life left."""
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", DEV, (200, []))
        auth = fake_auth()
        auth.ayla_access_token = "saved-a"
        auth.ayla_refresh_token = "saved-r"
        auth.ayla_token_expiry = datetime.now(timezone.utc) + timedelta(minutes=30)
        api = AylaApi(settings(tmp_path), auth, session=session, region=cloud.region())
        assert await api.list_devices() == []
        assert paths(cloud) == [("GET", DEV)]
        assert cloud.calls[0]["headers"]["Authorization"] == "auth_token saved-a"
        auth.ensure_authenticated.assert_not_awaited()


@pytest.mark.asyncio
async def test_saved_token_near_expiry_is_refreshed_first(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("POST", REFRESH, (200, ayla_tokens(5)))
        cloud.on("GET", DEV, (200, []))
        auth = fake_auth()
        auth.ayla_access_token = "saved-a"
        auth.ayla_refresh_token = "saved-r"
        auth.ayla_token_expiry = datetime.now(timezone.utc) + timedelta(minutes=2)
        api = AylaApi(settings(tmp_path), auth, session=session, region=cloud.region())
        await api.list_devices()
        assert paths(cloud) == [("POST", REFRESH), ("GET", DEV)]
        assert cloud.calls[1]["headers"]["Authorization"] == "auth_token a5"


# --- request errors: no loops, no replayed dead tokens ------------------------------


@pytest.mark.asyncio
async def test_http_error_raises_once_without_retrying(tmp_path):
    """tenacity retries network errors only: a 5xx is one request, not three."""
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", DEV, (503, {"error": "down"}))
        api = live(AylaApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region()))
        with pytest.raises(AylaApiError, match="503"):
            await api.list_devices()
        assert paths(cloud) == [("GET", DEV)]


@pytest.mark.asyncio
async def test_401_twice_refreshes_once_then_gives_up(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", DEV, (401, {}), (403, {"error": "forbidden"}))
        cloud.on("POST", REFRESH, (200, ayla_tokens(2)))
        api = live(AylaApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region()))
        with pytest.raises(AylaApiError, match="403"):
            await api.list_devices()
        assert paths(cloud) == [("GET", DEV), ("POST", REFRESH), ("GET", DEV)]


@pytest.mark.asyncio
async def test_401_with_dead_refresh_token_signs_in_again_next_time(tmp_path):
    """A rejected token isn't replayed until its saved expiry: the next call
    goes through the Auth0 sign-in instead."""
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", DEV, (401, {}), (200, []))
        cloud.on("POST", REFRESH, (401, {"error": "expired"}))
        cloud.on("POST", SIGN_IN, (200, ayla_tokens(9)))
        auth = fake_auth("idtok")
        api = live(AylaApi(settings(tmp_path), auth, session=session, region=cloud.region()))
        with pytest.raises(SharkAuthError):
            await api.list_devices()
        assert api._token_expiry is None and api.token_expiring_soon
        assert paths(cloud) == [("GET", DEV), ("POST", REFRESH)]

        cloud.calls.clear()
        assert await api.list_devices() == []
        assert paths(cloud) == [("POST", REFRESH), ("POST", SIGN_IN), ("GET", DEV)]
        assert cloud.calls[1]["json"]["token"] == "idtok"
        assert cloud.calls[2]["headers"]["Authorization"] == "auth_token a9"
        auth.ensure_authenticated.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_sign_in_failing_twice_stops_after_one_forced_auth0_refresh(tmp_path):
    """Refresh dead, sign-in refused even with a fresh Auth0 token: raise,
    don't keep asking Auth0 (the account can get locked)."""
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("POST", REFRESH, (401, {}))
        cloud.on("POST", SIGN_IN, (401, {}))
        auth = fake_auth()
        auth.ensure_authenticated = AsyncMock(side_effect=["stale", "fresh"])
        api = AylaApi(settings(tmp_path), auth, session=session, region=cloud.region())
        api._refresh_token = "r1"
        with pytest.raises(SharkAuthError):
            await api.list_devices()
        assert auth.ensure_authenticated.await_count == 2
        assert [p for _, p in paths(cloud)] == [REFRESH, SIGN_IN, SIGN_IN]
        assert not any(p == DEV for _, p in paths(cloud))


# --- device listing ------------------------------------------------------------------


def prop(name, value):
    return {"property": {"name": name, "value": value}}


@pytest.mark.asyncio
async def test_list_devices_unwraps_and_skips_junk(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", DEV, (200, [{"device": {"dsn": "A"}}, {"other": 1},
                                    {"device": {"dsn": "B"}}]))
        api = live(AylaApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region()))
        assert await api.list_devices() == [{"dsn": "A"}, {"dsn": "B"}]


@pytest.mark.asyncio
async def test_get_devices_one_robot_failing_keeps_the_others(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", DEV, (200, [
            {"device": {"dsn": "BAD", "connection_status": "Online"}},
            {"device": {"dsn": "OK", "connection_status": "Online"}},
        ]))
        cloud.on("GET", "/ayla/apiv1/dsns/BAD/properties.json", (500, {}))
        cloud.on("GET", "/ayla/apiv1/dsns/OK/properties.json", (200, [
            prop("GET_Robot_Room_List", "FL1:Kitchen:Den"),
            prop("SET_AreasToClean_V3", None),
            prop("GET_Battery_Capacity", 77),
        ]))
        api = live(AylaApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region()))
        vacs = await api.get_devices()
        assert [v.dsn for v in vacs] == ["BAD", "OK"]
        bad, ok = vacs
        assert bad.rooms == [] and not bad.has_areas_v3
        assert (ok.floor_id, ok.rooms, ok.has_areas_v3) == ("FL1", ["Kitchen", "Den"], True)


@pytest.mark.asyncio
async def test_get_devices_without_v3_property_uses_legacy_format(tmp_path):
    api = live(AylaApi(settings(tmp_path), fake_auth()))
    api.list_devices = AsyncMock(return_value=[{"dsn": "L", "connection_status": "Online"}])
    api.get_device_properties = AsyncMock(return_value=[prop("SET_Areas_To_Clean", None)])
    api._fetch_mard = AsyncMock(return_value=MardData({}, [], None))
    (v,) = await api.get_devices()
    assert v.has_areas_v3 is False


@pytest.mark.asyncio
async def test_mard_overrides_room_list_and_floor(tmp_path):
    api = live(AylaApi(settings(tmp_path), fake_auth()))
    api.list_devices = AsyncMock(return_value=[{"dsn": "M", "connection_status": "Online"}])
    api.get_device_properties = AsyncMock(return_value=[
        prop("GET_Robot_Room_List", "OLDFLOOR:AZ_1:Phantom"),
    ])
    api._fetch_mard = AsyncMock(return_value=MardData({"AZ_1": "Kitchen"}, ["Kitchen"], "NEWFLOOR"))
    (v,) = await api.get_devices()
    assert (v.rooms, v.floor_id, v.room_name_map) == (["Kitchen"], "NEWFLOOR", {"AZ_1": "Kitchen"})
    # A clean of "Kitchen" goes to the robot as its own name.
    assert v.to_robot_room_names(["Kitchen"]) == ["AZ_1"]


@pytest.mark.asyncio
async def test_empty_mard_keeps_the_room_list(tmp_path):
    api = live(AylaApi(settings(tmp_path), fake_auth()))
    api.list_devices = AsyncMock(return_value=[{"dsn": "M", "connection_status": "Online"}])
    api.get_device_properties = AsyncMock(return_value=[prop("GET_Robot_Room_List", "F:Den")])
    api._fetch_mard = AsyncMock(return_value=MardData({}, [], None))
    (v,) = await api.get_devices()
    assert (v.rooms, v.floor_id) == (["Den"], "F")


@pytest.mark.asyncio
async def test_debug_logging_never_sends_the_token_off_host(tmp_path, caplog):
    """At LOG_LEVEL=DEBUG get_devices also dumps file datapoints; a URL from
    the cloud that isn't Ayla's must not get our token."""
    api = live(AylaApi(settings(tmp_path), fake_auth()))
    api.list_devices = AsyncMock(return_value=[{"dsn": "D", "connection_status": "Online"}])
    api.get_device_properties = AsyncMock(return_value=[
        prop("Mobile_App_Room_Definition", "https://evil.example/dp.json"),
        prop("GET_Zones", None),
        prop("GET_Persistent_Floor_1", "https://evil.example/floor.json"),
        prop("GET_Map_Url", "x" * 500),
    ])
    sent = []
    api._request = AsyncMock(side_effect=lambda *a, **k: sent.append(a))
    with caplog.at_level(logging.DEBUG, logger="src.ayla_api"):
        (v,) = await api.get_devices()
    assert sent == []
    assert "truncated" in caplog.text  # the long value was shortened
    assert v.dsn == "D"


@pytest.mark.asyncio
async def test_debug_dump_of_file_datapoints(tmp_path, caplog):
    api = live(AylaApi(settings(tmp_path), fake_auth()))
    v = MagicMock(product_name="Bot", _properties={
        "Mobile_App_Room_Definition": "https://x.aylanetworks.com/1",
        "GET_Zones": "https://x.aylanetworks.com/2",
        "GET_Persistent_Floor_1": "https://x.aylanetworks.com/3",
    })
    mard = json.dumps({"areas": [], "floor_id": "F"}).encode()
    api._fetch_file_datapoint = AsyncMock(side_effect=[mard, b"plain text", b"\xff\xfe"])
    with caplog.at_level(logging.DEBUG, logger="src.ayla_api"):
        await api._debug_dump_file_datapoints(v)
    assert "(JSON," in caplog.text and "(text," in caplog.text and "(binary," in caplog.text


# --- file datapoints -----------------------------------------------------------------


class FakeFileSession:
    """Stands in for the plain (unauthenticated) GET of the file URL."""

    def __init__(self, status=200, body=b"data"):
        self.status, self.body, self.urls = status, body, []
        self.closed = False

    @asynccontextmanager
    async def _get(self, url):
        self.urls.append(url)
        resp = MagicMock(status=self.status, content_length=len(self.body))

        async def chunks(_n):
            yield self.body

        resp.content.iter_chunked = chunks
        yield resp

    def get(self, url):
        return self._get(url)


DP_URL = "https://ads-field.aylanetworks.com/apiv1/dp/1.json"


@pytest.mark.asyncio
async def test_file_datapoint_is_fetched(tmp_path):
    sess = FakeFileSession(body=b"MARD")
    api = AylaApi(settings(tmp_path), fake_auth(), session=sess)
    api._request = AsyncMock(return_value={"datapoint": {"file": "https://s3.example/f"}})
    assert await api._fetch_file_datapoint(DP_URL) == b"MARD"
    assert sess.urls == ["https://s3.example/f"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dp", [
    {"datapoint": {"file": "http://s3.example/f"}},  # plain http
    {"datapoint": {}},
    {},
])
async def test_file_datapoint_without_https_file_is_skipped(tmp_path, dp):
    sess = FakeFileSession()
    api = AylaApi(settings(tmp_path), fake_auth(), session=sess)
    api._request = AsyncMock(return_value=dp)
    assert await api._fetch_file_datapoint(DP_URL) is None
    assert sess.urls == []


@pytest.mark.asyncio
async def test_file_datapoint_errors_are_swallowed(tmp_path):
    api = AylaApi(settings(tmp_path), fake_auth(), session=FakeFileSession(status=403))
    api._request = AsyncMock(return_value={"datapoint": {"file": "https://s3.example/f"}})
    assert await api._fetch_file_datapoint(DP_URL) is None
    api._request = AsyncMock(side_effect=AylaApiError("boom"))
    assert await api._fetch_file_datapoint(DP_URL) is None


@pytest.mark.asyncio
async def test_missing_mard_is_empty_and_not_cached(tmp_path):
    api = AylaApi(settings(tmp_path), fake_auth())
    v = MagicMock(dsn="D", product_name="Bot", _properties={})
    api._fetch_file_datapoint = AsyncMock(return_value=None)
    assert await api._fetch_mard(v) == MardData({}, [], None)
    assert api._mard_cache == {}


# --- commands that move the robot ----------------------------------------------------


async def ayla_writes(tmp_path, call, **kw):
    """Run `call(api)` against the fake cloud; return the property writes."""
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        for name in ("SET_Operating_Mode", "SET_Power_Mode", "SET_Flow_Mode",
                     "SET_Find_Device", "SET_AreasToClean_V3", "SET_Areas_To_Clean"):
            cloud.on("POST", datapoints("D1", name), (201, {}))
        api = live(AylaApi(settings(tmp_path, **kw), fake_auth(), session=session,
                           region=cloud.region()))
        await call(api)
        return [(c["path"].split("/")[-2], c["json"]["datapoint"]["value"]) for c in cloud.calls]


@pytest.mark.asyncio
@pytest.mark.parametrize("command,prop_name,value", [
    ("start", "SET_Operating_Mode", int(OperatingMode.START)),
    ("STOP ", "SET_Operating_Mode", int(OperatingMode.STOP)),
    ("return_to_base", "SET_Operating_Mode", int(OperatingMode.RETURN)),
    ("locate", "SET_Find_Device", 1),
    ("vacuum_and_mop", "SET_Operating_Mode", int(OperatingMode.VACUUM_AND_MOP)),
])
async def test_ayla_commands(tmp_path, command, prop_name, value):
    writes = await ayla_writes(tmp_path, lambda api: api.send_command("D1", command))
    assert writes == [(prop_name, value)]


@pytest.mark.asyncio
async def test_ayla_pause_honours_pause_operating_mode(tmp_path):
    writes = await ayla_writes(tmp_path, lambda api: api.send_command("D1", "pause"),
                               pause_operating_mode=0)
    assert writes == [("SET_Operating_Mode", 0)]


@pytest.mark.asyncio
async def test_unknown_ayla_command_and_levels_send_nothing(tmp_path):
    async def call(api):
        await api.send_command("D1", "self_destruct")
        await api.set_fan_speed("D1", "turbo")
        await api.set_water_flow("D1", "flood")

    assert await ayla_writes(tmp_path, call) == []


@pytest.mark.asyncio
async def test_ayla_fan_and_water_levels(tmp_path):
    async def call(api):
        await api.set_fan_speed("D1", "Max")
        await api.set_water_flow("D1", " eco ")

    assert await ayla_writes(tmp_path, call) == [("SET_Power_Mode", 2), ("SET_Flow_Mode", 0)]


@pytest.mark.asyncio
async def test_ayla_v3_room_clean_is_one_write(tmp_path):
    writes = await ayla_writes(tmp_path, lambda api: api.clean_rooms(
        "D1", ["AZ_1"], "F1", "wet", 1, "UserRoom", use_v3=True))
    assert len(writes) == 1
    name, value = writes[0]
    assert name == "SET_AreasToClean_V3"
    assert json.loads(value) == {"areas_to_clean": {"UserRoom": ["AZ_1"]},
                                 "clean_count": 1, "floor_id": "F1", "cleantype": "wet"}


@pytest.mark.asyncio
async def test_ayla_legacy_room_clean_sets_areas_then_starts(tmp_path):
    writes = await ayla_writes(tmp_path, lambda api: api.clean_rooms(
        "D1", ["Kitchen", "Den"], "F1", "dry", 2, "UltraClean", use_v3=False))
    assert [n for n, _ in writes] == ["SET_Areas_To_Clean", "SET_Operating_Mode"]
    assert json.loads(writes[0][1]) == {
        "floor_id": "F1", "areas_to_clean": ["UltraClean:Kitchen", "UltraClean:Den"],
        "clean_count": 2,
    }
    assert writes[1][1] == int(OperatingMode.START)


@pytest.mark.asyncio
async def test_failed_area_write_does_not_start_the_robot(tmp_path):
    """Legacy format: if the room list didn't land, don't send START (the
    robot would clean the whole floor)."""
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("POST", datapoints("D1", "SET_Areas_To_Clean"), (500, {}))
        cloud.on("POST", datapoints("D1", "SET_Operating_Mode"), (201, {}))
        api = live(AylaApi(settings(tmp_path), fake_auth(), session=session,
                           region=cloud.region()))
        with pytest.raises(AylaApiError):
            await api.clean_rooms("D1", ["Den"], "F1")
        assert [c["path"] for c in cloud.calls] == [datapoints("D1", "SET_Areas_To_Clean")]


# --- MARD parsing --------------------------------------------------------------------


def test_parse_mard_display_names_and_floor():
    body = json.dumps({"floor_id": "F9", "areas": [
        {"area_meta_data": "UserRoom:1", "robot_room_name": "AZ_1", "user_room_name": "Kitchen"},
        {"area_meta_data": "UserRoom:2", "robot_room_name": "Den", "user_room_name": ""},
        {"area_meta_data": "UserRoom:3", "robot_room_name": "", "user_room_name": "Ghost"},
        {"area_meta_data": "NoGo:1", "robot_room_name": "AZ_9", "user_room_name": "Wall"},
        {"robot_room_name": "AZ_8"},
    ]}).encode()
    m = parse_mard(body, "Bot", "D")
    assert m.name_map == {"AZ_1": "Kitchen", "Den": "Den"}
    assert m.rooms == ["Kitchen", "Den"]
    assert m.floor_id == "F9" and m.raw == body


@pytest.mark.parametrize("body", [b"not json", b"\xff\xfe", b"{}"])
def test_parse_mard_bad_or_empty_is_empty(body):
    m = parse_mard(body, "Bot", "D")
    assert (m.name_map, m.rooms, m.floor_id) == ({}, [], None)


@pytest.mark.parametrize("floor", [None, "", 42, ["F"]])
def test_parse_mard_ignores_a_non_string_floor(floor):
    body = json.dumps({"floor_id": floor, "areas": []}).encode()
    assert parse_mard(body, "Bot", "D").floor_id is None


@pytest.mark.parametrize("body", [
    b"garbage",
    b"[1, 2]",
    json.dumps({"areas": "nope"}).encode(),
    json.dumps({"floor_id": "F", "extra": [1, 2], "meta": {"a": 1},
                "areas": [1, {"area_meta_data": None}, {"area_meta_data": "UserRoom:1",
                                                        "robot_room_name": "AZ_1"}]}).encode(),
])
def test_mard_debug_dump_survives_odd_shapes(body, caplog):
    with caplog.at_level(logging.DEBUG, logger="src.ayla_api"):
        debug_dump_mard_structure(body, "Bot")
    assert "Bot" in caplog.text
