"""SHK-4, 7, 8, 9, 13, 14, 15, 24: HA shows what's really going on."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src import main as main_mod
from src.ayla_api import AylaApi
from src.commands import command_property, level_value
from src.config import Settings
from src.exc import SharkAuthError, SharkAuthTransientError
from src.main import _auth_status, _wants_fast_poll, poll_loop
from src.mqtt_client import MqttClient, room_id_slug
from src.shark_device import SharkVacuum
from src.skegox_api import SkegoxApi

from .conftest import make_skegox_device
from .ur2850_fixtures import make_ur2850


def settings(**kw) -> Settings:
    base = dict(shark_username="u", shark_password="p", mqtt_host="h")
    base.update(kw)
    return Settings(_env_file=None, **base)


def capture_client(config=None) -> tuple[MqttClient, list]:
    client = MqttClient(config or settings())
    calls: list = []

    async def pub(topic, payload, retain=False):
        calls.append((topic, payload, retain))

    client._publish = AsyncMock(side_effect=pub)
    return client, calls


def vac(**kw) -> SharkVacuum:
    return SharkVacuum.from_skegox(make_skegox_device(**kw))


# --- SHK-4 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_entity_watches_robot_and_bridge():
    client, calls = capture_client()
    raw = make_skegox_device()
    raw["shadow"]["properties"]["reported"]["Robot_Room_List"] = {"value": "F:Kitchen"}
    await client.publish_discovery(SharkVacuum.from_skegox(raw))
    configs = [p for t, p, _ in calls if t.endswith("/config") and isinstance(p, dict)]
    with_avail = [p for p in configs if "availability" in p]
    assert with_avail, "entities must declare availability"
    for p in configs:
        assert "availability_topic" not in p
    for p in with_avail:
        topics = [a["topic"] for a in p["availability"]]
        assert topics == ["shark2mqtt/DSN123/available", "shark2mqtt/status"]
        assert p["availability_mode"] == "all"


def test_status_template_treats_only_offline_as_down():
    Template = pytest.importorskip("jinja2").Template

    client, _ = capture_client()
    tpl = client._availability("X")["availability"][1]["value_template"]
    render = lambda state: Template(tpl).render(value_json={"state": state})  # noqa: E731
    assert render("offline") == "offline"
    assert render("online") == "online"
    assert render("auth_error") == "online"


# --- SHK-7 -------------------------------------------------------------------


@pytest.mark.parametrize("mode,docked,error,connected,expected", [
    (0, 1, 0, True, False),   # docked
    (0, 1, 2, True, False),   # error on the dock
    (0, 0, 0, True, False),   # stopped off the dock (idle)
    (2, 0, 0, False, False),  # cleaning but cloud-offline
    (2, 0, 0, True, True),    # cleaning
    (3, 0, 0, True, True),    # returning
    (1, 0, 0, True, True),    # paused
])
def test_fast_poll_only_when_busy(mode, docked, error, connected, expected):
    raw = make_skegox_device(operating_mode=mode, connected=connected)
    rep = raw["shadow"]["properties"]["reported"]
    rep["DockedStatus"] = {"value": docked}
    rep["Error_Code"] = {"value": error}
    assert _wants_fast_poll(SharkVacuum.from_skegox(raw)) is expected


def test_fast_poll_on_for_a_job_on_the_dock():
    assert _wants_fast_poll(make_ur2850("recharge_mid_job")) is True


def test_fast_poll_missing_operating_mode():
    raw = make_skegox_device()
    del raw["shadow"]["properties"]["reported"]["Operating_Mode"]
    rep = raw["shadow"]["properties"]["reported"]
    rep["DockedStatus"] = {"value": 0}
    assert _wants_fast_poll(SharkVacuum.from_skegox(raw)) is False


# --- SHK-8 -------------------------------------------------------------------


async def run_one_poll(api, ayla_api, mqtt, config, devices_map=None):
    auth = AsyncMock()
    ev = asyncio.Event()
    task = asyncio.create_task(poll_loop(
        api, ayla_api, mqtt, auth, config, devices_map if devices_map is not None else {},
        {}, {}, ev,
    ))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def ayla_robot(dsn="AC000W1", online=True) -> SharkVacuum:
    v = SharkVacuum({"dsn": dsn, "product_name": "Ayla Bot",
                     "connection_status": "Online" if online else "Offline"})
    return v


@pytest.mark.asyncio
async def test_skegox_outage_keeps_ayla_merge_robots(mock_mqtt, mock_ayla_api):
    config = settings(ayla_merge=True, poll_interval=60)
    api = AsyncMock()
    api.get_all_devices.side_effect = RuntimeError("skegox 503")
    mock_ayla_api.get_devices.return_value = [ayla_robot()]
    await run_one_poll(api, mock_ayla_api, mock_mqtt, config)
    published = [c.args[0].dsn for c in mock_mqtt.publish_state.await_args_list]
    assert published == ["AC000W1"]


@pytest.mark.asyncio
async def test_skegox_outage_does_not_fall_back_to_ayla(mock_mqtt, mock_ayla_api):
    config = settings(poll_interval=60)
    api = AsyncMock()
    api.get_all_devices.side_effect = RuntimeError("skegox 503")
    await run_one_poll(api, mock_ayla_api, mock_mqtt, config)
    mock_ayla_api.get_devices.assert_not_awaited()


@pytest.mark.asyncio
async def test_one_failed_robot_doesnt_take_the_rest_down(mock_mqtt, mock_ayla_api):
    config = settings(poll_interval=60)
    api = AsyncMock()
    api.get_all_devices.return_value = [make_skegox_device(dsn="OK1")]
    api.last_failed = {"BAD1"}
    api.fetch_property_file.return_value = None
    bad = vac(dsn="BAD1")
    await run_one_poll(api, mock_ayla_api, mock_mqtt, config, {"BAD1": bad})
    assert [c.args[0].dsn for c in mock_mqtt.publish_state.await_args_list] == ["OK1"]
    unreachable = [d.dsn for c in mock_mqtt.publish_unreachable.await_args_list for d in c.args[0]]
    assert unreachable == ["BAD1"]
    mock_mqtt.publish_unavailable.assert_not_awaited()
    mock_ayla_api.get_devices.assert_not_awaited()  # BAD1 is a skegox robot


@pytest.mark.asyncio
async def test_skegox_get_all_devices_isolates_failures(tmp_path):
    api = SkegoxApi(settings(token_dir=str(tmp_path)), MagicMock())
    api._user_id, api._household_id = "u", "h"
    api.list_devices = AsyncMock(return_value=[{"deviceId": "A"}, {"deviceId": "B"}])

    async def get_device(snd):
        if snd == "B":
            raise RuntimeError("boom")
        return {"deviceId": snd}

    api.get_device = AsyncMock(side_effect=get_device)
    assert await api.get_all_devices() == [{"deviceId": "A"}]
    assert api.last_failed == {"B"}


@pytest.mark.asyncio
async def test_no_skegox_household_means_no_robots_not_auth_error(tmp_path):
    auth = MagicMock()
    # header.payload.sig with sub claim
    import base64
    payload = base64.urlsafe_b64encode(json.dumps({"sub": "auth0|abc"}).encode()).decode().rstrip("=")
    auth.id_token = f"x.{payload}.y"
    api = SkegoxApi(settings(token_dir=str(tmp_path)), auth)
    api._request = AsyncMock(return_value={"households": []})
    assert await api.get_all_devices() == []
    assert await api.get_all_devices() == []
    assert api._request.await_count == 1  # remembered for the session


# --- SHK-9 -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cloud_offline_robot_goes_unavailable_after_two_polls():
    client, calls = capture_client()
    off = vac(connected=False)

    def availability():
        return [p for t, p, _ in calls if t.endswith("/available")][-1]

    await client.publish_state(off)
    assert availability() == "online"   # one blip: no flap
    await client.publish_state(off)
    assert availability() == "offline"
    await client.publish_state(vac(connected=True))
    assert availability() == "online"
    attrs = [p for t, p, _ in calls if t.endswith("/attributes")][-1]
    assert attrs["cloud_online"] is True


# --- Issue #74: Ayla says Offline but the robot is reporting -------------------


def ayla_props(reported_ago: timedelta | None, set_ago: timedelta | None = None) -> list:
    def stamp(ago):
        if ago is None:
            return "null"
        return (datetime.now(timezone.utc) - ago).strftime("%Y-%m-%dT%H:%M:%SZ")

    return [
        {"property": {"name": "GET_RSSI", "value": -54, "data_updated_at": stamp(reported_ago)}},
        {"property": {"name": "GET_Battery_Capacity", "value": 100, "data_updated_at": "null"}},
        {"property": {"name": "SET_Operating_Mode", "value": 3, "data_updated_at": stamp(set_ago)}},
    ]


@pytest.mark.asyncio
async def test_ayla_offline_flag_with_fresh_data_stays_available():
    client, calls = capture_client()
    robot = ayla_robot(online=False)
    robot.update_properties(ayla_props(timedelta(minutes=10)))
    assert robot.is_online is False and robot.is_reachable is True
    for _ in range(3):
        await client.publish_state(robot)
    assert [p for t, p, _ in calls if t.endswith("/available")] == ["online"] * 3
    # The attribute stays the cloud's raw flag.
    assert [p for t, p, _ in calls if t.endswith("/attributes")][-1]["cloud_online"] is False


@pytest.mark.asyncio
async def test_ayla_offline_flag_with_stale_data_goes_unavailable():
    client, calls = capture_client()
    robot = ayla_robot(online=False)
    # A record left behind by a migration: old reports, but a command we
    # sent last minute stamped a SET_ property. That must not count.
    robot.update_properties(ayla_props(timedelta(days=400), set_ago=timedelta(minutes=1)))
    assert robot.is_reachable is False
    await client.publish_state(robot)
    await client.publish_state(robot)
    assert [p for t, p, _ in calls if t.endswith("/available")] == ["online", "offline"]


def test_ayla_offline_flag_without_timestamps_is_unreachable():
    robot = ayla_robot(online=False)
    robot.update_properties(ayla_props(None))
    assert robot.last_reported_at is None and robot.is_reachable is False
    robot.update_properties([{"property": {"name": "GET_RSSI", "data_updated_at": "garbage"}}])
    assert robot.is_reachable is False


def test_future_timestamp_is_not_evidence():
    robot = ayla_robot(online=False)
    robot.last_reported_at = datetime.now(timezone.utc) + timedelta(days=30)
    assert robot.is_reachable is False


def test_dead_ayla_robot_doesnt_fast_poll_on_a_stale_cleaning_state():
    """Reachable for 24 h, but "busy" needs a report in the last 15 min."""
    robot = ayla_robot(online=False)
    robot.update_properties(ayla_props(timedelta(hours=20)))
    robot._properties["GET_Operating_Mode"] = 2
    assert robot.is_reachable and robot.ha_state == "cleaning"
    assert _wants_fast_poll(robot) is False
    robot.update_properties(ayla_props(timedelta(minutes=2)))
    assert _wants_fast_poll(robot) is True


@pytest.mark.asyncio
async def test_merge_mode_reads_an_offline_robots_properties_before_skipping(tmp_path):
    """skip_offline used to skip on the flag alone, so a working Ayla-only
    robot listed Offline never got the property fetch that proves it's
    alive. Stale ones are still skipped, after one fetch an hour."""
    api = AylaApi(settings(token_dir=str(tmp_path)), MagicMock())
    api.list_devices = AsyncMock(return_value=[
        {"dsn": "LIVE", "connection_status": "Offline"},
        {"dsn": "STALE", "connection_status": "Offline"},
    ])
    props = {"LIVE": ayla_props(timedelta(minutes=5)), "STALE": ayla_props(timedelta(days=400))}
    api.get_device_properties = AsyncMock(side_effect=lambda dsn: props[dsn])
    api._fetch_mard = AsyncMock(return_value=SimpleNamespace(name_map={}, rooms=[], floor_id=None))

    first = await api.get_devices(skip_offline=True)
    assert [d.dsn for d in main_mod._ayla_only_devices(first, {"SND1"})] == ["LIVE"]
    assert api.get_device_properties.await_count == 2
    api._fetch_mard.assert_awaited_once()  # not for the stale one

    await api.get_devices(skip_offline=True)
    fetched = [c.args[0] for c in api.get_device_properties.await_args_list[2:]]
    assert fetched == ["LIVE"]  # the stale verdict is remembered


# --- Skegox: short disconnects aren't "offline" -------------------------------


def skegox_dropped(ago: timedelta | None) -> SharkVacuum:
    raw = make_skegox_device(connected=False)
    if ago is not None:
        stamp = (datetime.now(timezone.utc) - ago).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        raw["connectivityStatus"]["lastDisconnectedAt"] = stamp
    return SharkVacuum.from_skegox(raw)


@pytest.mark.asyncio
async def test_skegox_reconnect_blip_stays_available():
    client, calls = capture_client()
    for _ in range(3):
        await client.publish_state(skegox_dropped(timedelta(minutes=6)))
    assert [p for t, p, _ in calls if t.endswith("/available")] == ["online"] * 3
    assert [p for t, p, _ in calls if t.endswith("/attributes")][-1]["cloud_online"] is False


@pytest.mark.asyncio
async def test_skegox_long_disconnect_goes_unavailable():
    client, calls = capture_client()
    for _ in range(2):
        await client.publish_state(skegox_dropped(timedelta(hours=2)))
    assert [p for t, p, _ in calls if t.endswith("/available")] == ["online", "offline"]


def test_skegox_disconnect_without_a_time_is_offline_as_before():
    assert skegox_dropped(None).is_reachable is False


def test_fresh_timestamps_dont_rescue_a_skegox_robot():
    off = vac(connected=False)
    off.last_reported_at = datetime.now(timezone.utc)
    assert off.is_reachable is False
    assert vac(connected=True).is_reachable is True


def test_ayla_merge_keeps_reporting_robot_and_drops_stale_one():
    live, stale = ayla_robot("AC1", online=False), ayla_robot("AC2", online=False)
    live.update_properties(ayla_props(timedelta(hours=1)))
    stale.update_properties(ayla_props(timedelta(days=400)))
    kept = main_mod._ayla_only_devices([live, stale], {"SND1"})
    assert [d.dsn for d in kept] == ["AC1"]


# --- Issue #64: MissionComplete as a raw attribute ----------------------------


@pytest.mark.parametrize("raw, want", [
    (True, True), (False, False), (1, True), (0, False), ("yes", None), (7, None),
])
def test_mission_complete_attribute(raw, want):
    device = make_skegox_device()
    device["shadow"]["properties"]["reported"]["MissionComplete"] = {"value": raw}
    attrs = SharkVacuum.from_skegox(device).to_attributes_payload()
    assert attrs.get("mission_complete") is want
    assert ("mission_complete" in attrs) is (want is not None)


def test_mission_complete_absent_adds_nothing_and_never_drives_state():
    plain = vac()
    assert "mission_complete" not in plain.to_attributes_payload()
    # UR2850 reads MissionComplete=True in the middle of a mop run.
    mopping = make_ur2850("cleaning_wet")
    assert mopping.mission_complete is True and mopping.ha_state == "cleaning"


# --- SHK-13 ------------------------------------------------------------------


def test_prefix_with_slash():
    client = MqttClient(settings(mqtt_prefix="home/shark"))
    assert client._extract_dsn("home/shark/DSN1/command") == "DSN1"
    assert client._extract_dsn("home/shark/DSN1/clean_mode/state") == "DSN1"
    assert client._extract_dsn("home/other/DSN1/command") is None
    assert client._extract_dsn("home/shark") is None
    plain = MqttClient(settings())
    assert plain._extract_dsn("shark2mqtt/DSN1/command") == "DSN1"
    assert plain._extract_dsn("shark2mqttx/DSN1/command") is None


# --- SHK-14 ------------------------------------------------------------------


def test_latin_room_slugs_unchanged():
    taken: set[str] = set()
    assert room_id_slug("Living Room", taken) == "living_room"
    assert room_id_slug("Kid's Bath #2", taken) == "kid_s_bath_2"


def test_non_latin_rooms_get_distinct_stable_ids():
    taken: set[str] = set()
    ids = []
    for room in ["Кухня", "Спальня", "厨房"]:
        s = room_id_slug(room, taken)
        taken.add(s)
        ids.append(s)
    assert len(set(ids)) == 3
    # The first keeps the empty slug it always had (unique_id ..._clean_).
    assert ids[0] == ""
    assert all(i.startswith("room_") for i in ids[1:])
    assert room_id_slug("Спальня", {""}) == ids[1]


def test_colliding_slugs_get_distinct_ids():
    taken = {room_id_slug("Den", set())}
    assert room_id_slug("den!", taken).startswith("den_")


# --- SHK-15 ------------------------------------------------------------------


def test_command_table():
    assert command_property("pause", 0) == ("Operating_Mode", 0)
    assert command_property("PAUSE", 1) == ("Operating_Mode", 1)
    assert command_property("mop", 1) == ("Operating_Mode", 7)
    assert command_property("locate", 1) == ("Find_Device", 1)
    assert command_property("dance", 1) is None
    assert level_value(" MAX ") == 2
    assert level_value("Eco") == 0
    assert level_value("turbo") is None


@pytest.mark.asyncio
async def test_ayla_backend_matches_skegox(tmp_path):
    ayla = AylaApi(settings(pause_operating_mode=0, token_dir=str(tmp_path)), MagicMock())
    ayla.set_device_property = AsyncMock()
    await ayla.send_command("D", "pause")
    await ayla.send_command("D", "mop")
    await ayla.set_fan_speed("D", "MAX")
    await ayla.set_water_flow("D", "Eco")
    assert [c.args for c in ayla.set_device_property.await_args_list] == [
        ("D", "SET_Operating_Mode", 0),
        ("D", "SET_Operating_Mode", 7),
        ("D", "SET_Power_Mode", 2),
        ("D", "SET_Flow_Mode", 0),
    ]


# --- SHK-24 ------------------------------------------------------------------


def test_auth_status_never_carries_raw_text():
    err = SharkAuthTransientError('Auth0 refresh failed (500): {"secret":"leak"}')
    status = _auth_status(err)
    assert status["state"] == "auth_error" and status["reason"] == "unavailable"
    assert "leak" not in json.dumps(status)
    assert _auth_status(SharkAuthError("Auth backoff active, 10s"))["reason"] == "backoff"
    assert _auth_status(SharkAuthError("Shark login needed: x"))["reason"] == "login_needed"


@pytest.mark.asyncio
async def test_status_returns_to_online_after_auth_recovers(mock_mqtt, mock_ayla_api):
    config = settings(poll_interval=0)
    api = AsyncMock()
    api.get_all_devices.return_value = []
    auth = AsyncMock()
    auth.ensure_authenticated.side_effect = [SharkAuthError("Auth backoff active"), "tok", "tok"]
    ev = asyncio.Event()
    task = asyncio.create_task(poll_loop(api, mock_ayla_api, mock_mqtt, auth, config, {}, {}, {}, ev))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    states = [c.args[0]["state"] for c in mock_mqtt.publish_status.await_args_list]
    assert states[:2] == ["auth_error", "online"]
    assert states.count("online") == 1


@pytest.mark.asyncio
async def test_clean_mode_restored_from_retained_state():
    client, calls = capture_client()
    client._expect_listener = True  # as after a real connect
    raw = make_skegox_device(dsn="D1")
    raw["shadow"]["properties"]["reported"]["Robot_Room_List"] = {"value": "F:Kitchen"}

    async def broker_replays_retained():
        await asyncio.sleep(0.05)
        client._clean_modes["D1"] = "Matrix"   # what the listener does
        client._retained_ready.set()

    asyncio.create_task(broker_replays_retained())
    await client.publish_discovery(SharkVacuum.from_skegox(raw))
    states = [p for t, p, _ in calls if t == "shark2mqtt/D1/clean_mode/state"]
    assert states == ["Matrix"]


@pytest.mark.asyncio
async def test_listener_restores_clean_mode_and_ignores_junk():
    client = MqttClient(settings())
    fake = AsyncMock()

    class Msgs:
        def __init__(self, items):
            self.items = list(items)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.items:
                return self.items.pop(0)
            raise StopAsyncIteration

    m = lambda t, p: SimpleNamespace(topic=SimpleNamespace(value=t), payload=p)  # noqa: E731
    fake.messages = Msgs([
        m("shark2mqtt/D1/clean_mode/state", b"Matrix"),
        m("shark2mqtt/D2/clean_mode/state", b"Bogus"),
        m("shark2mqtt/D1/clean_mode/state", b"Normal"),  # first value wins
    ])
    client._client = fake
    await client.command_listener(AsyncMock(), {})
    assert client._clean_modes == {"D1": "Matrix"}


@pytest.mark.asyncio
async def test_skegox_mard_refreshes_after_ttl(monkeypatch, mock_mqtt, mock_ayla_api):
    from src.ayla_api import MardData

    calls = []

    async def fetch(api, dsn, name):
        calls.append(dsn)
        return MardData({}, ["Kitchen"], "F1")

    monkeypatch.setattr(main_mod, "_fetch_skegox_mard", fetch)
    cache = {}
    device = vac(dsn="D1")
    args = (AsyncMock(), mock_mqtt, settings(map_image=False), device, {}, cache, {}, {}, {}, set(), {}, False)
    await main_mod._process_skegox_device(*args)
    await main_mod._process_skegox_device(*args)
    assert calls == ["D1"]
    cache["D1"] = (cache["D1"][0] - main_mod.SKEGOX_MARD_TTL_SECONDS - 1, cache["D1"][1])
    await main_mod._process_skegox_device(*args)
    assert calls == ["D1", "D1"]


@pytest.mark.asyncio
async def test_ayla_auth_trouble_in_merge_mode_spares_skegox(mock_mqtt, mock_ayla_api):
    config = settings(ayla_merge=True, poll_interval=60)
    api = AsyncMock()
    api.get_all_devices.return_value = [make_skegox_device(dsn="SK1")]
    api.last_failed = set()
    api.fetch_property_file.return_value = None
    mock_ayla_api.get_devices.side_effect = SharkAuthError("Ayla token_sign_in failed (500)")
    await run_one_poll(api, mock_ayla_api, mock_mqtt, config)
    assert [c.args[0].dsn for c in mock_mqtt.publish_state.await_args_list] == ["SK1"]
    mock_mqtt.publish_unavailable.assert_not_awaited()
    states = [c.args[0]["state"] for c in mock_mqtt.publish_status.await_args_list]
    assert "auth_error" not in states


def test_missing_connectivity_counts_as_online():
    raw = make_skegox_device()
    del raw["connectivityStatus"]
    assert SharkVacuum.from_skegox(raw).is_online
    raw["connectivityStatus"] = {}
    assert SharkVacuum.from_skegox(raw).is_online
    raw["connectivityStatus"] = {"connected": False}
    assert not SharkVacuum.from_skegox(raw).is_online


@pytest.mark.asyncio
async def test_one_failed_fetch_doesnt_flap():
    client, calls = capture_client()
    d = vac(dsn="D1")
    await client.publish_unreachable([d])
    assert not [t for t, _, _ in calls if t.endswith("/available")]
    await client.publish_unreachable([d])
    assert [p for t, p, _ in calls if t.endswith("/available")] == ["offline"]
    await client.publish_state(d)  # back: counter resets
    await client.publish_unreachable([d])
    assert [p for t, p, _ in calls if t.endswith("/available")] == ["offline", "online"]


@pytest.mark.asyncio
async def test_no_household_is_rechecked_hourly(tmp_path, monkeypatch):
    import base64

    from src import skegox_api as sk

    auth = MagicMock()
    payload = base64.urlsafe_b64encode(json.dumps({"sub": "auth0|abc"}).encode()).decode().rstrip("=")
    auth.id_token = f"x.{payload}.y"
    api = SkegoxApi(settings(token_dir=str(tmp_path)), auth)
    api._request = AsyncMock(return_value={"households": []})
    await api.get_all_devices()
    api._no_household_at -= sk.NO_HOUSEHOLD_RECHECK_SECONDS + 1
    await api.get_all_devices()
    assert api._request.await_count == 2
