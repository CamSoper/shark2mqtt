"""shark2mqtt — Shark vacuum to MQTT bridge for Home Assistant."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import time
from collections import deque

from typing import Any

import aiomqtt
from aiomqtt.exceptions import MqttConnectError

from .ayla_api import AylaApi, MardData, debug_dump_mard_structure, parse_mard
from .config import Settings
from .const import REGIONS
from .exc import SharkAuthError
from .map_render import render_map_svg
from .mqtt_client import MqttClient
from .shark_auth import SharkAuth
from .shark_device import SharkVacuum
from .skegox_api import SkegoxApi

logger = logging.getLogger("shark2mqtt")

# Broker CONNACK codes that mean "your credentials were refused" rather than
# "the broker is unreachable". 4/5 are MQTT 3.1.1 CONNACK codes; 134/135 are
# the MQTT 5 reason codes for the same two conditions.
_MQTT_AUTH_RCS = frozenset({4, 5, 134, 135})


# Reconnect backoff after the broker drops or refuses us.
MQTT_RECONNECT_MIN_SECONDS = 2
MQTT_RECONNECT_MAX_SECONDS = 300
# A connection must stay up this long before the backoff starts over, so a
# broker that accepts and then drops us still gets an ever-longer wait.
MQTT_STABLE_SECONDS = 60
# Tries at the Ayla room prefetch (one per poll) before giving up on it.
AYLA_PREFETCH_ATTEMPTS = 3


def _is_mqtt_auth_failure(err: BaseException) -> bool:
    """Whether an MQTT error is a credential rejection.

    Only a refused CONNECT counts: paho also uses rc 4 for "not connected"
    (MQTT_ERR_NO_CONN) when a publish hits a dropped connection, which is
    not a credentials problem at all.

    aiomqtt carries the code on `rc`, as a bare int on MQTT 3.1.1 and a
    paho ReasonCode (which holds the number in `.value`) on MQTT 5, so the
    number has to be dug out rather than matched in the message text.
    """
    if not isinstance(err, MqttConnectError):
        return False
    rc = getattr(err, "rc", None)
    return getattr(rc, "value", rc) in _MQTT_AUTH_RCS


def _log_mqtt_error(config: Settings, err: BaseException, retry_in: float) -> None:
    """Log a broker failure, with the credentials hint only when it applies."""
    logger.error(
        "MQTT broker error (%s:%s): %s. Reconnecting in %ds.",
        config.mqtt_host, config.mqtt_port, err, retry_in,
    )
    if _is_mqtt_auth_failure(err):
        logger.error(
            "The broker rejected the connection as unauthorized. "
            "MQTT_USERNAME is %s. If the broker requires a login, "
            "anonymous connections are refused — set MQTT_USERNAME and "
            "MQTT_PASSWORD to match a broker account.",
            f"set to {config.mqtt_username!r}"
            if config.mqtt_username else "not set (connecting anonymously)",
        )


class _Shutdown(Exception):
    """Raised by the shutdown watcher to end the task group cleanly.

    A plain Exception, not SystemExit: asyncio re-raises SystemExit out of
    the event loop itself, which would skip closing the HTTP sessions.
    """


class AylaPrefetch:
    """Ayla room data, fetched once, after the first successful Shark login.

    MARD (Mobile_App_Room_Definition) is the authoritative source for room
    names and floor_id; Robot_Room_List from either API may contain
    phantoms or placeholders (issue #4). Fetching it lazily, from the poll
    loop, means a broker or auth outage at startup costs no Ayla calls.
    """

    def __init__(
        self,
        room_data: dict[str, tuple[str, list[str]]],
        mard: dict[str, MardData],
    ) -> None:
        self.room_data = room_data
        self.mard = mard
        self.done = False
        self.attempts = 0
        # Skegox MARD per device, kept across MQTT reconnects so a broker
        # flap doesn't re-download every map.
        self.skegox_mard: dict[str, tuple[float, MardData]] = {}

    async def ensure(self, ayla_api: AylaApi) -> None:
        if self.done:
            return
        self.attempts += 1
        if self.attempts >= AYLA_PREFETCH_ATTEMPTS:
            self.done = True  # last try, whatever happens
        try:
            ayla_vacuums = await ayla_api.get_devices()
            for v in ayla_vacuums:
                # The property can be present with a None value (seen on an RV2820ZEUS).
                bsn = v._properties.get("GET_Battery_Serial_Num") or ""
                snd = bsn.split("-")[-1] if "-" in bsn else ""
                if snd and v.rooms:
                    self.room_data[snd] = (v.floor_id, v.rooms)
                    logger.info("Ayla room fallback for %s: %s", snd, v.rooms)
                if snd and (v.room_name_map or v.rooms):
                    self.mard[snd] = MardData(
                        v.room_name_map or {},
                        v.rooms,
                        v.floor_id or None,
                    )
            self.done = True
        except Exception:
            logger.warning("Failed to prefetch Ayla room data", exc_info=True)


# After a command, wait this long before polling so the robot's state has
# caught up. A module setting so tests can set it to 0.
COMMAND_SETTLE_SECONDS = 5.0

# At most this many cloud writes per robot per window; extra ones are
# dropped with a warning, so a runaway automation or a flood of MQTT
# messages can't hammer Shark's API (and our account) (SHK-11).
COMMAND_RATE_LIMIT = 10
COMMAND_RATE_WINDOW_SECONDS = 60.0


class CommandRouter:
    """Routes commands to the correct API based on per-device api_backend."""

    def __init__(
        self,
        skegox: SkegoxApi,
        ayla: AylaApi,
        devices: dict[str, SharkVacuum],
    ) -> None:
        self._skegox = skegox
        self._ayla = ayla
        self._devices = devices
        self._recent: dict[str, deque[float]] = {}

    def _api_for(self, device_id: str) -> Any:
        """The backend for this robot, or None if the cloud write is
        over the per-robot rate limit."""
        now = time.monotonic()
        recent = self._recent.setdefault(device_id, deque())
        while recent and now - recent[0] >= COMMAND_RATE_WINDOW_SECONDS:
            recent.popleft()
        if len(recent) >= COMMAND_RATE_LIMIT:
            logger.warning(
                "Dropping command for %s: more than %d in %d s",
                device_id, COMMAND_RATE_LIMIT, int(COMMAND_RATE_WINDOW_SECONDS),
            )
            return None
        recent.append(now)
        device = self._devices.get(device_id)
        if device and device.api_backend == "ayla":
            return self._ayla
        return self._skegox

    # Each returns False if the command was dropped by the rate limit, so
    # the caller doesn't record a level or wake a poll for it.
    async def send_command(self, device_id: str, command: str) -> bool:
        if api := self._api_for(device_id):
            await api.send_command(device_id, command)
            return True
        return False

    async def set_fan_speed(self, device_id: str, speed: str) -> bool:
        if api := self._api_for(device_id):
            await api.set_fan_speed(device_id, speed)
            return True
        return False

    async def set_water_flow(self, device_id: str, level: str) -> bool:
        if api := self._api_for(device_id):
            await api.set_water_flow(device_id, level)
            return True
        return False

    async def clean_rooms(
        self,
        device_id: str,
        rooms: list[str],
        floor_id: str,
        clean_type: str = "dry",
        clean_count: int = 1,
        mode: str = "UserRoom",
        use_v3: bool = False,
    ) -> None:
        if api := self._api_for(device_id):
            await api.clean_rooms(
                device_id, rooms, floor_id, clean_type, clean_count, mode, use_v3,
            )


async def _fetch_skegox_mard(
    api: SkegoxApi, dsn: str, product_name: str,
) -> MardData:
    """Fetch and parse the skegox MARD file for a device.

    Skegox exposes its own MARD file at the property-files endpoint
    (two-hop fetch: wrapper returns a presigned S3 URL). Same schema
    as Ayla MARD but can have a different floor_id and different
    AZ_N -> name mappings on skegox-migrated accounts. See issue #4.
    """
    try:
        body = await api.fetch_property_file(dsn, "MARD")
    except Exception:
        logger.debug("Skegox MARD fetch failed for %s", product_name, exc_info=True)
        return MardData({}, [], None)
    if not body:
        logger.debug(
            "Skegox MARD for %s (%s): not available", product_name, dsn,
        )
        return MardData({}, [], None)
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "Skegox MARD fetched for %s (%s): %d bytes",
            product_name, dsn, len(body),
        )
        debug_dump_mard_structure(body, product_name, source="Skegox MARD")
    return parse_mard(body, product_name, dsn, source="Skegox MARD")


async def _publish_floor_plan(
    mqtt: MqttClient,
    config: Settings,
    device: SharkVacuum,
    mard: MardData | None,
    rendered: dict[str, bytes],
) -> None:
    """Render the device's MARD as a floor plan and publish it, once per file.

    Never raises: a plan that can't be drawn is logged and skipped so it can
    never interrupt polling.
    """
    if not config.map_image or mard is None or not isinstance(mard.raw, bytes):
        return
    if rendered.get(device.dsn) is mard.raw:
        return  # this exact file was already rendered this session
    rendered[device.dsn] = mard.raw
    try:
        # Rendering is CPU work (the scan PNG especially): keep it off the
        # event loop so MQTT keepalives and commands aren't held up (SHK-23).
        svg = await asyncio.to_thread(
            render_map_svg, mard.raw, show_scan=config.map_show_scan,
        )
        if svg:
            await mqtt.publish_map(device, svg)
        else:
            logger.debug("No rooms with outlines in MARD for %s", device.product_name)
    except Exception:
        logger.warning("Could not publish floor plan for %s", device.product_name, exc_info=True)


def _ayla_snd(device: SharkVacuum) -> str:
    """The skegox device ID an Ayla robot migrated to, from its battery serial.

    GET_Battery_Serial_Num looks like "<prefix>-<snd>". It can be missing or
    present with a None value (issue #46), so both read as no match.
    """
    bsn = device._properties.get("GET_Battery_Serial_Num") or ""
    return bsn.split("-")[-1] if "-" in bsn else ""


def _ayla_only_devices(
    ayla_devices: list[SharkVacuum], skegox_snds: set[str], *, log: bool = False,
) -> list[SharkVacuum]:
    """Ayla robots that skegox doesn't already report (AYLA_MERGE).

    Migrated robots usually keep a stale Ayla record, so a robot is skipped
    when its battery serial maps to a skegox device, and also when it is
    unreachable: Ayla lists it Offline and it hasn't reported anything
    lately (migrated robots read Offline there, issue #48; working ones
    sometimes do too, issue #74).
    Without both checks, those stale records would show up in Home
    Assistant as duplicate vacuums.
    """
    kept = []
    for device in ayla_devices:
        snd = _ayla_snd(device)
        if device.dsn in skegox_snds or (snd and snd in skegox_snds):
            reason = "already on skegox"
        elif not device.is_reachable:
            reason = "offline on Ayla"
        else:
            kept.append(device)
            if log:
                logger.info(
                    "AYLA_MERGE: adding Ayla-only robot %s (%s)",
                    device.product_name, device.dsn,
                )
            continue
        if log:
            logger.info(
                "AYLA_MERGE: skipping Ayla robot %s (%s): %s",
                device.product_name, device.dsn, reason,
            )
    return kept


def _robot_set(value: str) -> set[str]:
    return {v.strip().lower() for v in value.split(",") if v.strip()}


def _apply_mop_settings(
    device: SharkVacuum, config: Settings, wet_dry_seen: set[str],
) -> None:
    """Apply MOP_ROBOTS / NO_MOP_ROBOTS and the per-session wet/dry latch."""
    keys = {device.product_name.lower(), device.dsn.lower()}
    if keys & _robot_set(config.no_mop_robots):
        device.mop_override = False
    elif keys & _robot_set(config.mop_robots):
        device.mop_override = True
    if device.dsn in wet_dry_seen:
        device.wet_dry_seen = True
    elif device.mop_override is None and device.has_wet_dry:
        wet_dry_seen.add(device.dsn)


# Skegox MARD (room map) is re-fetched this often, so a remap in the Shark
# app reaches room cleans without a restart (SHK-24).
SKEGOX_MARD_TTL_SECONDS = 6 * 3600
# ...and a missing or failed one is retried this often (most robots that
# don't have one never will).
SKEGOX_MARD_RETRY_SECONDS = 30 * 60

# HA vacuum states that mean "something is happening right now".
_ACTIVE_STATES = frozenset({"cleaning", "returning", "paused"})


def _wants_fast_poll(device: SharkVacuum) -> bool:
    """Poll at POLL_INTERVAL_ACTIVE only while the robot is actually busy.

    Not for "anything but docked": an error on the dock, idle off the dock,
    a cloud-offline robot or a missing Operating_Mode used to keep fast
    polling on for hours (SHK-7).
    """
    if not device.is_live:
        return False
    return device.ha_state in _ACTIVE_STATES or bool(device.job_active)


def _auth_status(err: SharkAuthError) -> dict[str, str]:
    """A fixed, safe status payload for an auth failure.

    The raw error text can carry Auth0 response bodies, so the retained
    status topic gets a category and a canned sentence instead (SHK-24).
    """
    from .exc import (
        SharkAuthDailyLimitError,
        SharkAuthLockedError,
        SharkAuthTransientError,
    )

    msg = str(err)
    if isinstance(err, SharkAuthDailyLimitError):
        reason, text = "daily_limit", "Browser login limit reached for today; retrying tomorrow."
    elif isinstance(err, SharkAuthLockedError):
        reason, text = "rate_limited", "SharkNinja login is rate-limiting; backing off."
    elif isinstance(err, SharkAuthTransientError):
        reason, text = "unavailable", "SharkNinja login is unreachable or failing; retrying later."
    elif msg.startswith("Auth backoff active"):
        reason, text = "backoff", "Waiting before the next login attempt after recent failures."
    elif msg.startswith("Shark login needed"):
        reason, text = "login_needed", "Shark login needed: supply a fresh token file, then restart."
    else:
        reason, text = "failed", "SharkNinja login failed; see the logs."
    return {"state": "auth_error", "reason": reason, "message": text}


def _choose_rooms(
    device: SharkVacuum,
    skegox_mard: MardData,
    ayla_mard: MardData | None,
    ayla_room_list: tuple[str, list[str]] | None,
) -> tuple[str, list[str], dict[str, str] | None, str | None] | None:
    """Which room source wins for a skegox robot (see the priority list in
    _process_skegox_device): (source, rooms, name map, floor id), or None
    to keep the skegox Robot_Room_List already on the device."""
    if skegox_mard.rooms:
        return "Skegox MARD", skegox_mard.rooms, skegox_mard.name_map, skegox_mard.floor_id
    if ayla_mard and ayla_mard.rooms:
        return "Ayla MARD", ayla_mard.rooms, ayla_mard.name_map, ayla_mard.floor_id
    if not device.rooms and ayla_room_list is not None:
        floor_id, rooms = ayla_room_list
        return "Ayla Robot_Room_List fallback", rooms, None, floor_id
    return None


async def _process_skegox_device(
    api: SkegoxApi,
    mqtt: MqttClient,
    config: Settings,
    device: SharkVacuum,
    devices_map: dict[str, SharkVacuum],
    skegox_mard_cache: dict[str, tuple[float, MardData]],
    ayla_mard: dict[str, MardData],
    ayla_room_data: dict[str, tuple[str, list[str]]],
    rendered_maps: dict[str, bytes],
    wet_dry_seen: set[str],
    prev_errors: dict[str, int],
    first_poll: bool,
) -> bool:
    """Rooms, discovery, map and state for one skegox robot. True if busy."""
    _apply_mop_settings(device, config, wet_dry_seen)

    # Room source priority (issue #4), first one with rooms wins:
    # 1. Skegox MARD: authoritative for migrated devices,
    #    has current floor_id and current AZ_N -> name map.
    # 2. Ayla MARD: authoritative for pure-Ayla accounts.
    #    Stale on migrated accounts (frozen at migration).
    # 3. Skegox Robot_Room_List (already on the device from
    #    from_skegox).
    # 4. Ayla Robot_Room_List, only when the skegox list is empty
    #    (rooms set up before the skegox migration).
    now = time.monotonic()
    cached = skegox_mard_cache.get(device.dsn)
    if cached is not None and now - cached[0] < SKEGOX_MARD_TTL_SECONDS:
        skegox_mard = cached[1]
    else:
        skegox_mard = await _fetch_skegox_mard(api, device.dsn, device.product_name)
        if skegox_mard.rooms:
            skegox_mard_cache[device.dsn] = (now, skegox_mard)
        else:
            # Empty or failed: keep the last good map, if any, and try again
            # in SKEGOX_MARD_RETRY_SECONDS rather than on every poll (SHK-10).
            if cached is not None:
                skegox_mard = cached[1]
            skegox_mard_cache[device.dsn] = (
                now - SKEGOX_MARD_TTL_SECONDS + SKEGOX_MARD_RETRY_SECONDS,
                skegox_mard,
            )
    ayla = ayla_mard.get(device.dsn)
    choice = _choose_rooms(device, skegox_mard, ayla, ayla_room_data.get(device.dsn))
    if choice is not None:
        source, rooms, name_map, floor_id = choice
        if first_poll:
            logger.info(
                "Using %s rooms for %s (%s): %s (floor_id=%s)",
                source, device.product_name, device.dsn, rooms, floor_id,
            )
        device.rooms = rooms
        if name_map is not None:
            device.room_name_map = name_map
        if floor_id:
            device.floor_id = floor_id

    devices_map[device.dsn] = device
    await mqtt.publish_discovery(device)
    # Floor plan from whichever MARD supplied the rooms.
    await _publish_floor_plan(
        mqtt, config, device,
        skegox_mard if skegox_mard.rooms else ayla, rendered_maps,
    )
    await mqtt.publish_state(device, prev_error=prev_errors)
    prev_errors[device.dsn] = device.error_code
    return _wants_fast_poll(device)


async def poll_loop(
    api: SkegoxApi,
    ayla_api: AylaApi,
    mqtt: MqttClient,
    auth: SharkAuth,
    config: Settings,
    devices_map: dict[str, SharkVacuum],
    ayla_room_data: dict[str, tuple[str, list[str]]],
    ayla_mard: dict[str, MardData],
    command_event: asyncio.Event,
    ayla_prefetch: AylaPrefetch | None = None,
) -> None:
    """Periodically poll device state and publish to MQTT.

    MQTT errors propagate (the caller reconnects); everything else is
    logged and retried next cycle.
    """
    prev_errors: dict[str, int] = {}
    first_poll = True
    # Skegox MARD cache: (fetched_at, MARD) per device, refreshed every
    # SKEGOX_MARD_TTL_SECONDS. MARD only changes on room edits/map saves,
    # so re-fetching every cycle would waste API calls and S3 URLs.
    skegox_mard_cache: dict[str, tuple[float, MardData]] = (
        ayla_prefetch.skegox_mard if ayla_prefetch is not None else {}
    )
    # MARD file last rendered per device, so the plan is drawn once per file.
    rendered_maps: dict[str, bytes] = {}
    # Robots that have reported a real CleaningParameters value this session.
    wet_dry_seen: set[str] = set()

    # The bridge publishes "online" on connect; flip back to it after an
    # auth_error clears (SHK-24).
    status_ok = True

    while True:
        any_active = False
        try:
            # Shielded: a broker drop cancels this task, and cancelling a
            # browser login or a refresh grant halfway could waste a login
            # or lose a rotated refresh token. Let it finish on its own.
            await asyncio.shield(auth.ensure_authenticated())
            # Skegox-only regions (apac) have no Ayla backend at all.
            has_ayla = REGIONS[config.shark_region].has_ayla
            if ayla_prefetch is not None and has_ayla:
                await ayla_prefetch.ensure(ayla_api)

            # --- Skegox devices (primary) ---
            # Each backend, and each robot, fails on its own: a skegox error
            # must not hide AYLA_MERGE robots, and one robot's failed fetch
            # must not mark the whole household unavailable (SHK-8).
            skegox_snds: set[str] = set()
            skegox_ok = True
            try:
                raw_devices = await api.get_all_devices()
            except SharkAuthError:
                raise
            except Exception:
                logger.warning("Skegox device fetch failed", exc_info=True)
                skegox_ok = False
                raw_devices = []
                await mqtt.publish_unreachable([
                    d for d in devices_map.values() if d.api_backend != "ayla"
                ])
            failed = getattr(api, "last_failed", None)
            failed = failed if isinstance(failed, set) else set()
            if failed:
                skegox_snds |= failed
                await mqtt.publish_unreachable([
                    devices_map[d] for d in failed if d in devices_map
                ])
            for raw in raw_devices:
                try:
                    device = SharkVacuum.from_skegox(raw)
                except Exception:
                    logger.warning("Could not parse a skegox device", exc_info=True)
                    continue
                skegox_snds.add(device.dsn)
                try:
                    if await _process_skegox_device(
                        api, mqtt, config, device, devices_map, skegox_mard_cache,
                        ayla_mard, ayla_room_data, rendered_maps, wet_dry_seen,
                        prev_errors, first_poll,
                    ):
                        any_active = True
                except (SharkAuthError, aiomqtt.MqttError):
                    raise
                except Exception:
                    logger.warning(
                        "Poll failed for %s (%s)", device.product_name, device.dsn,
                        exc_info=True,
                    )
                    await mqtt.publish_unreachable([devices_map.get(device.dsn, device)])

            # --- Ayla: fallback when skegox has no robots, or AYLA_MERGE ---
            if first_poll and skegox_ok:
                skegox_names = [
                    devices_map[d].product_name for d in skegox_snds if d in devices_map
                ]
                logger.info(
                    "Skegox returned %d device(s): %s",
                    len(skegox_snds), skegox_names or "(none)",
                )
            known_skegox = {
                d for d, dev in devices_map.items() if dev.api_backend != "ayla"
            }
            if not skegox_ok:
                # Don't fall back to Ayla on a skegox outage: robots that
                # migrated keep stale Ayla records. Merge users still get
                # their Ayla-only robots, filtered against the known ones.
                skegox_snds |= known_skegox
            use_ayla = has_ayla and (
                config.ayla_merge or (skegox_ok and not skegox_snds)
            )
            if has_ayla and skegox_snds and not config.ayla_merge:
                if first_poll:
                    logger.info("Using skegox API, skipping Ayla")
            if first_poll and config.ayla_merge and not has_ayla:
                logger.warning(
                    "AYLA_MERGE is set, but region %s has no Ayla backend; ignoring it",
                    config.shark_region,
                )
            if use_ayla:
                try:
                    # In merge mode, offline Ayla robots are dropped below
                    # anyway, so don't spend a property fetch on each.
                    ayla_devices = await ayla_api.get_devices(
                        skip_offline=bool(skegox_snds),
                    )
                except SharkAuthError:
                    if not skegox_snds:
                        raise  # Ayla is the only backend: a real auth error
                    # AYLA_MERGE: Ayla sign-in trouble (its errors are also
                    # SharkAuthError) mustn't take the skegox robots down.
                    logger.warning("Ayla auth failed; skegox robots unaffected", exc_info=True)
                    ayla_devices = None
                except Exception:
                    logger.warning("Ayla device fetch failed", exc_info=True)
                    ayla_devices = None
                if ayla_devices is None:
                    await mqtt.publish_unreachable([
                        d for d in devices_map.values() if d.api_backend == "ayla"
                    ])
                if ayla_devices is not None:
                    if skegox_snds:
                        # AYLA_MERGE (issue #46): a half-migrated account
                        # has robots on both backends. Add only the Ayla
                        # robots that skegox doesn't already cover.
                        ayla_devices = _ayla_only_devices(
                            ayla_devices, skegox_snds, log=first_poll,
                        )
                    elif first_poll:
                        ayla_names = [d.product_name for d in ayla_devices]
                        logger.info(
                            "Falling back to Ayla, found %d device(s): %s",
                            len(ayla_devices), ayla_names or "(none)",
                        )
                    for device in ayla_devices:
                        try:
                            _apply_mop_settings(device, config, wet_dry_seen)
                            devices_map[device.dsn] = device
                            await mqtt.publish_discovery(device)
                            await mqtt.publish_state(device, prev_error=prev_errors)
                            prev_errors[device.dsn] = device.error_code
                            if _wants_fast_poll(device):
                                any_active = True
                        except aiomqtt.MqttError:
                            raise
                        except Exception:
                            logger.warning(
                                "Poll failed for Ayla robot %s", device.dsn, exc_info=True,
                            )

            if not status_ok:
                await mqtt.publish_status({"state": "online"})
                status_ok = True
            first_poll = False

        except aiomqtt.MqttError:
            raise
        except SharkAuthError as e:
            logger.error("Auth error during poll: %s", e)
            await mqtt.publish_status(_auth_status(e))
            status_ok = False
            await mqtt.publish_unavailable(list(devices_map.values()))
        except Exception:
            logger.exception("Poll cycle failed")
            await mqtt.publish_unavailable(list(devices_map.values()))

        interval = config.poll_interval_active if any_active else config.poll_interval
        try:
            await asyncio.wait_for(command_event.wait(), timeout=interval)
            command_event.clear()
            logger.debug("Poll triggered early by command, waiting for device to update")
            await asyncio.sleep(COMMAND_SETTLE_SECONDS)
        except TimeoutError:
            pass


async def run(config: Settings) -> None:
    """Main run loop."""
    auth = SharkAuth(config)
    mqtt = MqttClient(config)

    # --auth-once: authenticate, save tokens, exit
    if config.auth_once:
        logger.info("Running in --auth-once mode")
        await auth.ensure_authenticated()
        if auth.id_token:
            api = SkegoxApi(config, auth)
            ayla_api = AylaApi(config, auth)
            if config.shark_household_id:
                api.set_household(config.shark_household_id)
            skegox_devices = await api.get_all_devices()

            all_devices: list[SharkVacuum] = []
            for d in skegox_devices:
                all_devices.append(SharkVacuum.from_skegox(d))

            # Fall back to Ayla only when skegox has no devices
            if not all_devices and REGIONS[config.shark_region].has_ayla:
                all_devices = await ayla_api.get_devices()

            logger.info(
                "Auth successful. Found %d device(s). Tokens saved.",
                len(all_devices),
            )
            for v in all_devices:
                logger.info(
                    "  %s (%s) [%s]: battery=%d%%",
                    v.product_name, v.dsn, v.api_backend, v.battery_level,
                )
            await api.close()
            await ayla_api.close()
        else:
            logger.error("Authentication failed — no id_token obtained")
        return

    api = SkegoxApi(config, auth)
    ayla_api = AylaApi(config, auth)
    if config.shark_household_id:
        api.set_household(config.shark_household_id)

    # Shared mutable device map for command handler
    devices_map: dict[str, SharkVacuum] = {}

    # Set up graceful shutdown
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    router = CommandRouter(api, ayla_api, devices_map)
    # Kept across MQTT reconnects so the Ayla prefetch runs once per process.
    prefetch = AylaPrefetch({}, {})

    try:
        await _run_connected(
            config, mqtt, api, ayla_api, auth, router, devices_map,
            prefetch, stop_event,
        )
    except (SystemExit, KeyboardInterrupt):
        logger.info("Shutting down gracefully")
    finally:
        await api.close()
        await ayla_api.close()


async def _run_connected(
    config: Settings,
    mqtt: MqttClient,
    api: SkegoxApi,
    ayla_api: AylaApi,
    auth: SharkAuth,
    router: CommandRouter,
    devices_map: dict[str, SharkVacuum],
    prefetch: AylaPrefetch,
    stop_event: asyncio.Event,
) -> None:
    """Connect to MQTT and run, reconnecting with backoff when it drops.

    MQTT comes first: Shark auth happens inside the poll loop, so an auth
    failure is published as auth_error and retried on the persisted
    circuit breaker, instead of crashing and restarting the container.
    """
    delay = MQTT_RECONNECT_MIN_SECONDS
    loop = asyncio.get_running_loop()
    while not stop_event.is_set():
        connected_at: float | None = None
        try:
            async with mqtt:
                connected_at = loop.time()
                await mqtt.publish_status({"state": "online"})
                command_event = asyncio.Event()

                async with asyncio.TaskGroup() as tg:
                    tg.create_task(poll_loop(
                        api, ayla_api, mqtt, auth, config, devices_map,
                        prefetch.room_data, prefetch.mard, command_event,
                        ayla_prefetch=prefetch,
                    ))
                    tg.create_task(mqtt.command_listener(router, devices_map, command_event))

                    async def _shutdown_watcher() -> None:
                        await stop_event.wait()
                        logger.info("Shutdown signal received")
                        raise _Shutdown

                    tg.create_task(_shutdown_watcher())
        except* _Shutdown:
            pass
        except* aiomqtt.MqttError as eg:
            if connected_at is not None and loop.time() - connected_at >= MQTT_STABLE_SECONDS:
                delay = MQTT_RECONNECT_MIN_SECONDS
            _log_mqtt_error(config, eg.exceptions[0], delay)

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except TimeoutError:
            pass
        delay = min(delay * 2, MQTT_RECONNECT_MAX_SECONDS)
    logger.info("Shutting down gracefully")


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="shark2mqtt — Shark vacuum to MQTT bridge"
    )
    parser.add_argument(
        "--auth-once",
        action="store_true",
        help="Authenticate once, save tokens, and exit",
    )
    args = parser.parse_args()

    config = Settings()  # type: ignore[call-arg]

    if args.auth_once:
        config.auth_once = True

    logging.basicConfig(
        level=getattr(logging, config.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    logger.info("shark2mqtt starting")
    asyncio.run(run(config))


if __name__ == "__main__":
    main()
