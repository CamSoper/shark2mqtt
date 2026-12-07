"""MQTT client with Home Assistant autodiscovery and command handling."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import ssl
from typing import TYPE_CHECKING, Any

import aiomqtt

from .commands import COMMAND_NAMES, level_value

if TYPE_CHECKING:
    from .config import Settings
    from .shark_device import SharkVacuum

logger = logging.getLogger(__name__)

# HA discovery prefix (standard)
HA_DISCOVERY_PREFIX = "homeassistant"

VALID_CLEAN_MODES = ("Normal", "Matrix", "Wet", "Dry")

# send_command input limits (SHK-11). Anything outside them is refused
# with a warning instead of being passed to the cloud as-is.
MAX_ROOMS_PER_CLEAN = 32
MAX_ROOM_NAME_LEN = 64
VALID_API_MODES = ("UserRoom", "UltraClean")
VALID_CLEAN_TYPES = ("dry", "wet")


def mqtt_tls_context(config: Any) -> ssl.SSLContext | None:
    """The TLS context for the broker, or None for plain MQTT (the default)."""
    ca = getattr(config, "mqtt_ca_cert", None) or None
    if not (getattr(config, "mqtt_tls", False) or ca):
        return None
    ctx = ssl.create_default_context(cafile=ca)
    if getattr(config, "mqtt_tls_insecure", False):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _room_list(value: Any) -> list[str] | None:
    """The room names, unchanged, or None if `value` isn't a sane list.

    Names are checked stripped but passed on as given: the robot's own
    name may carry spaces, and to_robot_room_names() matches exactly."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_ROOMS_PER_CLEAN:
        return None
    rooms = []
    for room in value:
        if not isinstance(room, str):
            return None
        if not room.strip() or len(room.strip()) > MAX_ROOM_NAME_LEN:
            return None
        rooms.append(room)
    return rooms


def _clean_count(value: Any) -> int | None:
    """1..3 passes, or None. Accepts "2" as well as 2 (HA templates)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, int) and 1 <= value <= 3:
        return value
    return None
OFFLINE_POLLS_TO_UNAVAILABLE = 2


def room_id_slug(room: str, taken: set[str]) -> str:
    """The unique_id/object_id part for a room's Clean button.

    The first room to claim a slug keeps exactly the ID it always had
    (dashboards depend on them), including the empty slug the first
    non-Latin room used to get. Any later room whose name slugs to nothing
    (Cyrillic, Chinese, ...) or to a slug already taken gets a short stable
    hash instead, so every room gets its own button (SHK-14).
    """
    slug = re.sub(r"[^a-z0-9]+", "_", room.lower()).strip("_")
    if slug not in taken:
        return slug
    digest = hashlib.sha256(room.encode("utf-8")).hexdigest()[:8]
    return f"{slug}_{digest}" if slug else f"room_{digest}"


class MqttClient:
    """Async MQTT client for shark2mqtt."""

    def __init__(self, config: Settings) -> None:
        self._config = config
        self._prefix = config.mqtt_prefix
        self._client: aiomqtt.Client | None = None
        # device_id -> clean mode: "Normal"/"Matrix" for dry-only models,
        # "Wet"/"Dry" for wet/dry-capable models (CleaningParameters present)
        self._clean_modes: dict[str, str] = {}
        self._fan_speed_overrides: dict[str, str] = {}  # device_id -> user-set speed
        self._water_flow_overrides: dict[str, str] = {}  # device_id -> user-set flow level
        self._published_rooms: dict[str, set[str]] = {}  # device_id -> room slugs
        self._discovery_sigs: dict[str, str] = {}  # device_id -> last published signature
        self._map_sigs: dict[str, str] = {}  # device_id -> hash of last published floor plan
        # Set ~1 s after the command listener subscribes, by which time the
        # broker has replayed retained clean_mode/state values. Discovery
        # waits for it so a restart restores the user's Clean Mode instead
        # of overwriting it with the default (SHK-24).
        self._listening = False
        self._retained_ready = asyncio.Event()
        # Consecutive polls each robot has been cloud-offline or unfetchable.
        self._offline_polls: dict[str, int] = {}
        # True once connected for real (not in unit tests that never connect).
        self._expect_listener = False

    async def __aenter__(self) -> MqttClient:
        will = aiomqtt.Will(
            topic=f"{self._prefix}/status",
            payload=json.dumps({"state": "offline"}),
            qos=1,
            retain=True,
        )
        tls = mqtt_tls_context(self._config)
        self._client = aiomqtt.Client(
            hostname=self._config.mqtt_host,
            port=self._config.mqtt_port,
            username=self._config.mqtt_username,
            password=self._config.mqtt_password,
            will=will,
            tls_context=tls,
            tls_insecure=bool(tls) and self._config.mqtt_tls_insecure or None,
        )
        # A reconnect gets a fresh broker session, which may have lost the
        # retained configs (no persistence), so publish everything again.
        self._discovery_sigs.clear()
        self._map_sigs.clear()
        self._listening = False
        self._retained_ready = asyncio.Event()
        self._expect_listener = True
        await self._client.__aenter__()
        # Announce online
        await self._publish(f"{self._prefix}/status", {"state": "online"}, retain=True)
        logger.info("MQTT connected to %s:%d", self._config.mqtt_host, self._config.mqtt_port)
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._client:
            client = self._client
            # The connection may already be gone (that's often why we're
            # leaving); the broker then sends the LWT instead.
            with contextlib.suppress(aiomqtt.MqttError):
                await self._publish(f"{self._prefix}/status", {"state": "offline"}, retain=True)
            self._client = None
            with contextlib.suppress(aiomqtt.MqttError):
                await client.__aexit__(*args)

    def _availability(self, dsn: str) -> dict[str, Any]:
        """Availability for every entity: the robot AND the bridge itself.

        With only the per-robot topic, a crashed or stopped bridge left
        entities "available" with stale state forever, because the LWT goes
        to <prefix>/status, which no entity watched (SHK-4). Both must be
        online now. The status payload is JSON; anything but "offline"
        (e.g. auth_error) counts as the bridge being up, since auth trouble
        already marks the robots themselves offline.
        """
        return {
            "availability": [
                {
                    "topic": f"{self._prefix}/{dsn}/available",
                    "payload_available": "online",
                    "payload_not_available": "offline",
                },
                {
                    "topic": f"{self._prefix}/status",
                    "value_template": (
                        "{{ 'offline' if value_json.state == 'offline' else 'online' }}"
                    ),
                    "payload_available": "online",
                    "payload_not_available": "offline",
                },
            ],
            "availability_mode": "all",
        }

    async def _publish(self, topic: str, payload: Any, retain: bool = False) -> None:
        assert self._client is not None
        msg = json.dumps(payload) if isinstance(payload, dict) else str(payload)
        await self._client.publish(topic, msg, qos=1, retain=retain)

    # --- HA Autodiscovery ---

    async def publish_map(self, device: SharkVacuum, svg: str) -> None:
        """Publish the floor plan as an HA MQTT image entity (retained SVG).

        The image is only re-sent when the plan actually changes: MARD is
        fetched once per session and only changes when rooms are edited in
        the Shark app.
        """
        dsn = device.dsn
        digest = hashlib.sha256(svg.encode("utf-8")).hexdigest()
        if self._map_sigs.get(dsn) == digest:
            return
        uid = f"shark2mqtt_{dsn}"
        slug = re.sub(r"[^a-z0-9]+", "_", device.product_name.lower()).strip("_")
        topic = f"{self._prefix}/{dsn}/map"
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/image/{uid}_map/config",
            {
                "name": "Floor plan",
                "unique_id": f"{uid}_map",
                "object_id": f"{slug}_floor_plan",
                "image_topic": topic,
                "content_type": "image/svg+xml",
                "icon": "mdi:floor-plan",
                "device": device.device_info,
            },
            retain=True,
        )
        await self._publish(topic, svg, retain=True)
        self._map_sigs[dsn] = digest
        logger.info("Published floor plan for %s (%s), %d bytes", device.product_name, dsn, len(svg))

    async def publish_discovery(self, device: SharkVacuum) -> None:
        """Publish HA MQTT autodiscovery configs for a vacuum and its sensors."""
        dsn = device.dsn
        uid = f"shark2mqtt_{dsn}"
        slug = re.sub(r"[^a-z0-9]+", "_", device.product_name.lower()).strip("_")

        # Discovery configs are retained, so republishing every poll cycle
        # is pure noise (issue #29). Skip unless something that feeds the
        # configs (device info or room list) actually changed.
        sig = json.dumps(
            {
                "device": device.device_info,
                "rooms": device.rooms,
                "has_flow_mode": device.has_flow_mode,
                "has_dock_tanks": device.has_dock_tanks,
                "has_wet_dry": device.has_wet_dry,
                "has_sys_st": device.sys_st is not None,
                "has_job": device.job_active is not None,
            },
            sort_keys=True,
        )
        if self._discovery_sigs.get(dsn) == sig:
            logger.debug("Discovery unchanged for %s (%s), skipping", device.product_name, dsn)
            return

        # Vacuum entity
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/vacuum/{uid}/config",
            {
                "name": None,
                "unique_id": uid,
                "object_id": slug,
                "state_topic": f"{self._prefix}/{dsn}/state",
                "json_attributes_topic": f"{self._prefix}/{dsn}/attributes",
                "command_topic": f"{self._prefix}/{dsn}/command",
                "send_command_topic": f"{self._prefix}/{dsn}/send_command",
                "set_fan_speed_topic": f"{self._prefix}/{dsn}/set_fan_speed",
                "fan_speed_list": ["eco", "normal", "max"],
                "supported_features": [
                    "start", "stop", "pause", "return_home",
                    "locate", "fan_speed", "status", "send_command",
                ],
                **self._availability(dsn),
                "value_template": "{{ value_json.state }}",
                "device": device.device_info,
            },
            retain=True,
        )

        # Water flow level select — only for models that actually have a mop
        # tank. Publishing it unconditionally gave vac-only owners a control
        # that looked real but wrote a property their hardware ignores.
        if device.has_flow_mode:
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/select/{uid}_water_flow/config",
                {
                    "name": "Water Flow Level",
                    "unique_id": f"{uid}_water_flow",
                    "object_id": f"{slug}_water_flow",
                    "command_topic": f"{self._prefix}/{dsn}/set_water_flow",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": "{{ value_json.water_flow }}",
                    "options": ["eco", "normal", "max"],
                    "icon": "mdi:water-percent",
                    **self._availability(dsn),
                    "device": device.device_info,
                },
                retain=True,
            )
        else:
            # Discovery configs are retained, so simply not publishing one
            # leaves any previously-published entity sitting in HA forever.
            # An empty retained payload is autodiscovery's delete.
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/select/{uid}_water_flow/config",
                "",
                retain=True,
            )

        # Battery sensor
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_battery/config",
            {
                "name": "Battery",
                "unique_id": f"{uid}_battery",
                "object_id": f"{slug}_battery",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.battery_level }}",
                "unit_of_measurement": "%",
                "device_class": "battery",
                "state_class": "measurement",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # RSSI sensor
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_rssi/config",
            {
                "name": "WiFi Signal",
                "unique_id": f"{uid}_rssi",
                "object_id": f"{slug}_rssi",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.rssi }}",
                "unit_of_measurement": "dBm",
                "device_class": "signal_strength",
                "state_class": "measurement",
                "entity_category": "diagnostic",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # Charging binary sensor
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_charging/config",
            {
                "name": "Charging",
                "unique_id": f"{uid}_charging",
                "object_id": f"{slug}_charging",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.is_charging }}",
                "payload_on": True,
                "payload_off": False,
                "device_class": "battery_charging",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # Error binary sensor (ON when error_code != 0)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_error/config",
            {
                "name": "Error",
                "unique_id": f"{uid}_error",
                "object_id": f"{slug}_error",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.error_code != 0 }}",
                "payload_on": True,
                "payload_off": False,
                "device_class": "problem",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # Error text sensor (shows error description)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_error_text/config",
            {
                "name": "Error Status",
                "unique_id": f"{uid}_error_text",
                "object_id": f"{slug}_error_text",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.error_text }}",
                "entity_category": "diagnostic",
                "icon": "mdi:alert-circle-outline",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # Emptying bin binary sensor (self-empty dock actively evacuating)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_evacuating/config",
            {
                "name": "Emptying Bin",
                "unique_id": f"{uid}_evacuating",
                "object_id": f"{slug}_evacuating",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.is_evacuating }}",
                "payload_on": True,
                "payload_off": False,
                "device_class": "running",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # Warning binary sensor (separate channel from Error_Code)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_warning/config",
            {
                "name": "Warning",
                "unique_id": f"{uid}_warning",
                "object_id": f"{slug}_warning",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.warning_code != 0 }}",
                "payload_on": True,
                "payload_off": False,
                "device_class": "problem",
                "entity_category": "diagnostic",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # Dock error code sensor
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_dock_error/config",
            {
                "name": "Dock Error Code",
                "unique_id": f"{uid}_dock_error",
                "object_id": f"{slug}_dock_error",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.dock_error_code }}",
                "entity_category": "diagnostic",
                "icon": "mdi:home-alert-outline",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # Base water tanks (mop-washing docks only). Like the water flow
        # select, retract the configs on models without them so an entity
        # published by mistake never lingers in HA.
        for key, name, field, icon in (
            ("clean_tank_empty", "Clean Water Tank Empty", "clean_tank_empty", "mdi:water-off"),
            ("dirty_tank_full", "Dirty Water Tank Full", "dirty_tank_full", "mdi:water-alert"),
        ):
            topic = f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_{key}/config"
            if device.has_dock_tanks:
                await self._publish(
                    topic,
                    {
                        "name": name,
                        "unique_id": f"{uid}_{key}",
                        "object_id": f"{slug}_{key}",
                        "state_topic": f"{self._prefix}/{dsn}/attributes",
                        "value_template": f"{{{{ value_json.{field} }}}}",
                        "payload_on": True,
                        "payload_off": False,
                        "device_class": "problem",
                        "icon": icon,
                        **self._availability(dsn),
                        "device": device.device_info,
                    },
                    retain=True,
                )
            else:
                await self._publish(topic, "", retain=True)

        # Lifetime runtime sensor (unit unconfirmed upstream, exposed raw)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_runtime/config",
            {
                "name": "Total Runtime",
                "unique_id": f"{uid}_runtime",
                "object_id": f"{slug}_runtime",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.run_time_cumulative }}",
                "entity_category": "diagnostic",
                "icon": "mdi:history",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # Maintenance binary sensors
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_replace_battery/config",
            {
                "name": "Replace Battery",
                "unique_id": f"{uid}_replace_battery",
                "object_id": f"{slug}_replace_battery",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.replace_battery }}",
                "payload_on": True,
                "payload_off": False,
                "device_class": "problem",
                "entity_category": "diagnostic",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_recommend_randr/config",
            {
                "name": "Recommend Rest And Recharge",
                "unique_id": f"{uid}_recommend_randr",
                "object_id": f"{slug}_recommend_randr",
                "state_topic": f"{self._prefix}/{dsn}/attributes",
                "value_template": "{{ value_json.recommend_rest_and_recharge }}",
                "payload_on": True,
                "payload_off": False,
                "device_class": "problem",
                "entity_category": "diagnostic",
                **self._availability(dsn),
                "device": device.device_info,
            },
            retain=True,
        )

        # System state code sensor — only for models whose shadow carries
        # Operating_Mode_Ex, so other models don't get an always-empty entity.
        if device.sys_st is not None:
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/sensor/{uid}_sys_st/config",
                {
                    "name": "System Status Code",
                    "unique_id": f"{uid}_sys_st",
                    "object_id": f"{slug}_sys_st",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": "{{ value_json.sys_st }}",
                    "entity_category": "diagnostic",
                    "icon": "mdi:state-machine",
                    **self._availability(dsn),
                    "device": device.device_info,
                },
                retain=True,
            )

        # Clean job assigned binary sensor — only for models reporting
        # AreasToClean_V3 in a readable form.
        if device.job_active is not None:
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/binary_sensor/{uid}_job_active/config",
                {
                    "name": "Job Active",
                    "unique_id": f"{uid}_job_active",
                    "object_id": f"{slug}_job_active",
                    "state_topic": f"{self._prefix}/{dsn}/attributes",
                    "value_template": "{{ value_json.job_active }}",
                    "payload_on": True,
                    "payload_off": False,
                    "device_class": "running",
                    "entity_category": "diagnostic",
                    **self._availability(dsn),
                    "device": device.device_info,
                },
                retain=True,
            )

        # Device trigger for error events (fires in HA automation UI)
        await self._publish(
            f"{HA_DISCOVERY_PREFIX}/device_automation/{uid}_error_trigger/config",
            {
                "automation_type": "trigger",
                "type": "action",
                "subtype": "error",
                "topic": f"{self._prefix}/{dsn}/error_event",
                "device": device.device_info,
            },
            retain=True,
        )

        # Per-room clean buttons (only when room data is available)
        current_room_slugs: set[str] = set()
        if device.rooms:
            for room in device.rooms:
                room_slug = room_id_slug(room, current_room_slugs)
                current_room_slugs.add(room_slug)
                await self._publish(
                    f"{HA_DISCOVERY_PREFIX}/button/{uid}_clean_{room_slug}/config",
                    {
                        "name": f"Clean {room}",
                        "unique_id": f"{uid}_clean_{room_slug}",
                        "object_id": f"{slug}_clean_{room_slug}",
                        "command_topic": f"{self._prefix}/{dsn}/clean_room",
                        "payload_press": json.dumps({"room": room}),
                        "icon": "mdi:robot-vacuum",
                        **self._availability(dsn),
                        "device": device.device_info,
                    },
                    retain=True,
                )

            # Clean mode select. Wet/dry-capable models (CleaningParameters
            # present) clean the same rooms in wet (hard floors) or dry
            # (whole room incl. carpet) mode, with a separate Deep button
            # for the two-stage dry-then-mop run. Other models use the
            # legacy Normal vs Matrix single-stage modes.
            if device.has_wet_dry:
                options = ["Wet", "Dry"]
                default_mode = "Dry"
            else:
                options = ["Normal", "Matrix"]
                default_mode = "Normal"
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/select/{uid}_clean_mode/config",
                {
                    "name": "Clean Mode",
                    "unique_id": f"{uid}_clean_mode",
                    "object_id": f"{slug}_clean_mode",
                    "command_topic": f"{self._prefix}/{dsn}/clean_mode",
                    "state_topic": f"{self._prefix}/{dsn}/clean_mode/state",
                    "options": options,
                    "icon": "mdi:broom",
                    **self._availability(dsn),
                    "device": device.device_info,
                },
                retain=True,
            )

            # Deep clean button (wet/dry models only): dry pass on carpet
            # areas, then wet pass on hard floors.
            if device.has_wet_dry:
                await self._publish(
                    f"{HA_DISCOVERY_PREFIX}/button/{uid}_deep/config",
                    {
                        "name": "Deep",
                        "unique_id": f"{uid}_deep",
                        "object_id": f"{slug}_deep",
                        "command_topic": f"{self._prefix}/{dsn}/send_command",
                        "payload_press": "vacuum_and_mop",
                        "icon": "mdi:water-pump",
                        **self._availability(dsn),
                        "device": device.device_info,
                    },
                    retain=True,
                )
            else:
                await self._publish(
                    f"{HA_DISCOVERY_PREFIX}/button/{uid}_deep/config",
                    "", retain=True,
                )

            # Publish current clean mode state, restored from the retained
            # value if there is one.
            if dsn not in self._clean_modes and self._expect_listener:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._retained_ready.wait(), timeout=3)
            mode = self._clean_modes.get(dsn, default_mode)
            if mode not in options:
                mode = default_mode
            await self._publish(
                f"{self._prefix}/{dsn}/clean_mode/state", mode, retain=True,
            )

        # Remove stale room buttons that no longer exist
        prev_rooms = self._published_rooms.get(dsn, set())
        stale_rooms = prev_rooms - current_room_slugs
        for room_slug in stale_rooms:
            await self._publish(
                f"{HA_DISCOVERY_PREFIX}/button/{uid}_clean_{room_slug}/config",
                "", retain=True,
            )
            logger.info("Removed stale room button %s for %s", room_slug, dsn)
        self._published_rooms[dsn] = current_room_slugs
        self._discovery_sigs[dsn] = sig

        logger.info("Published HA discovery for %s (%s)", device.product_name, dsn)

    # --- State publishing ---

    async def publish_state(
        self, device: SharkVacuum, prev_error: dict[str, int] | None = None,
    ) -> None:
        """Publish device state, attributes, and availability.

        If prev_error is provided, fire a device trigger event when a NEW
        error is detected (error_code transitions from 0 to non-zero).
        """
        dsn = device.dsn
        # The cloud's own connectivity flag (SHK-9). Two polls in a row,
        # so a single blip doesn't flap every entity to unavailable.
        if device.is_online:
            self._offline_polls.pop(dsn, None)
        else:
            self._offline_polls[dsn] = self._offline_polls.get(dsn, 0) + 1
        available = (
            "offline" if self._offline_polls.get(dsn, 0) >= OFFLINE_POLLS_TO_UNAVAILABLE
            else "online"
        )

        state_payload = device.to_state_payload()
        # When docked, the device reports eco — use the user's last-set speed instead
        if device.is_docked and dsn in self._fan_speed_overrides:
            state_payload["fan_speed"] = self._fan_speed_overrides[dsn]

        attributes_payload = device.to_attributes_payload()
        # Same dock-reports-eco quirk applies to water_flow (mop flow level),
        # but only reinstate the override on models that report the property
        # at all — otherwise it reintroduces water_flow on vac-only models.
        if device.has_flow_mode and device.is_docked and dsn in self._water_flow_overrides:
            attributes_payload["water_flow"] = self._water_flow_overrides[dsn]

        await self._publish(f"{self._prefix}/{dsn}/state", state_payload, retain=True)
        await self._publish(f"{self._prefix}/{dsn}/attributes", attributes_payload, retain=True)
        await self._publish(f"{self._prefix}/{dsn}/available", available, retain=True)

        # Fire error event if error_code changed to non-zero
        if prev_error is not None and device.error_code != 0:
            old_code = prev_error.get(dsn, 0)
            if old_code != device.error_code:
                await self._publish(
                    f"{self._prefix}/{dsn}/error_event",
                    {
                        "error_code": device.error_code,
                        "error_text": device.error_text,
                        "device_name": device.product_name,
                    },
                )
                logger.warning(
                    "Error on %s: %s (code %d)",
                    device.product_name, device.error_text, device.error_code,
                )

    async def publish_unreachable(self, devices: list[SharkVacuum]) -> None:
        """A robot couldn't be fetched this poll: unavailable only on the
        second miss in a row, like a cloud-offline robot, so one timeout
        doesn't flap every entity."""
        down = []
        for device in devices:
            n = self._offline_polls.get(device.dsn, 0) + 1
            self._offline_polls[device.dsn] = n
            if n >= OFFLINE_POLLS_TO_UNAVAILABLE:
                down.append(device)
        await self.publish_unavailable(down)

    async def publish_unavailable(self, devices: list[SharkVacuum]) -> None:
        """Mark all devices as unavailable."""
        for device in devices:
            await self._publish(f"{self._prefix}/{device.dsn}/available", "offline", retain=True)

    async def publish_status(self, status: dict[str, Any]) -> None:
        """Publish auth/system status."""
        await self._publish(f"{self._prefix}/status", status, retain=True)

    # --- Command handling ---

    async def command_listener(
        self,
        command_handler: Any,
        devices: dict[str, SharkVacuum],
        command_event: asyncio.Event | None = None,
    ) -> None:
        """Subscribe to command topics and dispatch via handler.

        command_handler must implement:
          send_command(device_id, command) -> None
          set_fan_speed(device_id, speed) -> None
        """
        assert self._client is not None

        await self._client.subscribe(f"{self._prefix}/+/command")
        await self._client.subscribe(f"{self._prefix}/+/set_fan_speed")
        await self._client.subscribe(f"{self._prefix}/+/set_water_flow")
        await self._client.subscribe(f"{self._prefix}/+/send_command")
        await self._client.subscribe(f"{self._prefix}/+/clean_room")
        await self._client.subscribe(f"{self._prefix}/+/clean_mode")
        # Our own retained Clean Mode state, to restore it after a restart.
        await self._client.subscribe(f"{self._prefix}/+/clean_mode/state")
        self._listening = True
        asyncio.get_running_loop().call_later(1.0, self._retained_ready.set)

        async for message in self._client.messages:
            # Everything per message is inside the try: one malformed or
            # non-UTF-8 payload must never end the listener (and with it the
            # whole service, crash-looping if the message is retained).
            wake_poll = True
            try:
                topic = message.topic.value
                raw = message.payload
                if isinstance(raw, (bytes, bytearray)):
                    payload = bytes(raw).decode("utf-8", errors="replace")
                else:
                    payload = str(raw)
                device_id = self._extract_dsn(topic)

                if not device_id:
                    continue

                if topic.endswith("/clean_mode/state"):
                    wake_poll = False
                    # Restore only; a value set this session wins.
                    mode = payload.strip()
                    if device_id not in self._clean_modes and mode in VALID_CLEAN_MODES:
                        self._clean_modes[device_id] = mode
                        logger.debug("Restored clean mode %s for %s", mode, device_id)
                    continue

                if device_id not in devices:
                    logger.warning("Command for unknown device: %s", device_id)
                    continue

                if topic.endswith("/command"):
                    command = payload.strip().lower()
                    if command not in COMMAND_NAMES:
                        logger.warning("Ignoring unknown command %.32r for %s", command, device_id)
                        continue
                    logger.info("Command received: %s for %s", command, device_id)
                    sent = await command_handler.send_command(device_id, command)
                    wake_poll = sent is not False
                elif topic.endswith("/set_fan_speed"):
                    speed = payload.strip().lower()
                    if level_value(speed) is None:
                        logger.warning("Ignoring unknown fan speed %.32r for %s", speed, device_id)
                        continue
                    logger.info("Fan speed received: %s for %s", speed, device_id)
                    # Remember it only once it was really sent (not rate-limited).
                    sent = await command_handler.set_fan_speed(device_id, speed)
                    wake_poll = sent is not False
                    if wake_poll:
                        self._fan_speed_overrides[device_id] = speed
                elif topic.endswith("/set_water_flow"):
                    level = payload.strip().lower()
                    if level_value(level) is None:
                        logger.warning("Ignoring unknown water flow %.32r for %s", level, device_id)
                        continue
                    logger.info("Water flow level received: %s for %s", level, device_id)
                    sent = await command_handler.set_water_flow(device_id, level)
                    wake_poll = sent is not False
                    if wake_poll:
                        self._water_flow_overrides[device_id] = level
                elif topic.endswith("/send_command"):
                    logger.info("send_command received for %s", device_id)
                    await self._handle_send_command(
                        command_handler, device_id, payload, devices,
                    )
                elif topic.endswith("/clean_room"):
                    logger.info("clean_room button pressed for %s", device_id)
                    await self._handle_clean_room(
                        command_handler, device_id, payload, devices,
                    )
                elif topic.endswith("/clean_mode"):
                    # Local setting only: nothing to re-poll the cloud for.
                    wake_poll = False
                    mode = payload.strip()
                    if mode in VALID_CLEAN_MODES:
                        self._clean_modes[device_id] = mode
                        await self._publish(
                            f"{self._prefix}/{device_id}/clean_mode/state",
                            mode, retain=True,
                        )
                        logger.info("Clean mode set to %s for %s", mode, device_id)
                    else:
                        logger.warning("Unknown clean mode: %s", mode)
                if wake_poll and command_event is not None:
                    command_event.set()
            except aiomqtt.MqttError:
                raise
            except Exception:
                logger.exception("Failed to handle command on %s", getattr(message.topic, "value", "?"))

    async def _handle_clean_room(
        self, handler: Any, device_id: str, payload: str,
        devices: dict[str, Any],
    ) -> None:
        """Handle room button press — dispatches clean_rooms with current mode."""
        data = json.loads(payload)
        # Our own discovery payload: the name came from the robot's map, so
        # only its type is checked (no length cap).
        room = data.get("room") if isinstance(data, dict) else None
        rooms = [room] if isinstance(room, str) and room.strip() else None
        if not rooms:
            logger.warning("clean_room button: no valid room in payload: %.100r", payload)
            return
        room = rooms[0]

        device = devices.get(device_id)
        floor_id = ""
        if device and hasattr(device, "floor_id"):
            floor_id = device.floor_id
        if not floor_id:
            logger.warning("clean_room button: no floor_id for %s", device_id)
            return

        wet_dry = bool(device and getattr(device, "has_wet_dry", False))
        if wet_dry:
            # Wet/dry models: the select drives clean_type, and room runs
            # are always single-stage UserRoom (Deep is its own button).
            mode = self._clean_modes.get(device_id)
            if mode not in ("Wet", "Dry"):
                mode = "Dry"
            clean_type = "wet" if mode == "Wet" else "dry"
            api_mode, clean_count = "UserRoom", 1
        else:
            mode = self._clean_modes.get(device_id, "Normal")
            if mode not in ("Normal", "Matrix"):
                mode = "Normal"
            clean_type = "dry"
            if mode == "Matrix":
                api_mode, clean_count = "UltraClean", 2
            else:
                api_mode, clean_count = "UserRoom", 1

        use_v3 = getattr(device, "has_areas_v3", False)
        api_rooms = (
            device.to_robot_room_names([room])
            if device and hasattr(device, "to_robot_room_names")
            else [room]
        )
        await handler.clean_rooms(
            device_id, rooms=api_rooms, floor_id=floor_id,
            clean_type=clean_type, clean_count=clean_count, mode=api_mode,
            use_v3=use_v3,
        )
        logger.info(
            "Room clean started: %s (api=%s) on %s (mode=%s)",
            room, api_rooms, device_id, mode,
        )

    @staticmethod
    async def _handle_send_command(
        handler: Any, device_id: str, payload: str,
        devices: dict[str, Any],
    ) -> None:
        """Handle vacuum.send_command from HA.

        HA publishes JSON: {"command": "...", "params": {...}}

        Supported commands:
          clean_room:    {room: "Kitchen"}
          matrix_clean:  {room: "Kitchen"}
          clean_rooms:   {rooms: ["Kitchen", "Den"], mode: "UserRoom",
                          clean_count: 1, clean_type: "dry"}
        """
        import json as _json
        # HA may publish the command as raw JSON ({"command": "..."}) or as a
        # plain command string (e.g. "vacuum_and_mop"). Accept both.
        try:
            data = _json.loads(payload)
        except (_json.JSONDecodeError, TypeError):
            data = {"command": payload.strip(), "params": {}}
        if not isinstance(data, dict):
            data = {"command": str(data).strip(), "params": {}}
        logger.debug("send_command raw data: %r", data)
        command = data.get("command", "")
        params = data.get("params", data.get("param", {}))
        # HA may send params as a JSON string — unwrap it
        if isinstance(params, str):
            try:
                params = _json.loads(params)
            except (ValueError, TypeError):
                logger.warning("send_command params not valid JSON: %r", params)
                params = {}
        if not isinstance(params, dict):
            params = {}
        # HA puts service data keys at top level (not nested under "params")
        # so merge any top-level keys (except "command") as fallback
        for key, val in data.items():
            if key not in ("command", "params", "param") and key not in params:
                params[key] = val

        # Get device attributes
        device = devices.get(device_id)
        use_v3 = getattr(device, "has_areas_v3", False)

        def get_floor_id() -> str:
            fid = params.get("floor_id", "")
            if not isinstance(fid, str) or len(fid) > MAX_ROOM_NAME_LEN:
                fid = ""
            if not fid and device and hasattr(device, "floor_id"):
                fid = device.floor_id
            return fid

        clean_type = params.get("clean_type", "dry")
        if isinstance(clean_type, str):
            clean_type = clean_type.strip().lower()
        if command in ("clean_room", "matrix_clean", "clean_rooms") and (
            clean_type not in VALID_CLEAN_TYPES
        ):
            logger.warning("%s: clean_type must be dry or wet, got %.32r", command, clean_type)
            return

        def to_api_rooms(display_rooms: list[str]) -> list[str]:
            if device and hasattr(device, "to_robot_room_names"):
                return device.to_robot_room_names(display_rooms)
            return list(display_rooms)

        if command in ("clean_room", "matrix_clean"):
            room = params.get("room", "")
            rooms = _room_list(room) if isinstance(room, str) else None
            if not rooms:
                logger.warning("%s requires one valid 'room' in params", command)
                return
            floor_id = get_floor_id()
            if not floor_id:
                logger.warning("%s: no floor_id available", command)
                return
            matrix = command == "matrix_clean"
            await handler.clean_rooms(
                device_id, rooms=to_api_rooms(rooms), floor_id=floor_id,
                clean_type=clean_type,
                clean_count=2 if matrix else 1,
                mode="UltraClean" if matrix else "UserRoom", use_v3=use_v3,
            )

        elif command == "clean_rooms":
            rooms = _room_list(params.get("rooms", []))
            if not rooms:
                logger.warning(
                    "clean_rooms requires 'rooms': 1-%d room names", MAX_ROOMS_PER_CLEAN,
                )
                return
            clean_count = _clean_count(params.get("clean_count", 1))
            if clean_count is None:
                logger.warning("clean_rooms: clean_count must be 1, 2 or 3")
                return
            mode = params.get("mode", "UserRoom")
            mode = next(
                (m for m in VALID_API_MODES
                 if isinstance(mode, str) and m.lower() == mode.strip().lower()),
                mode,
            )
            if mode not in VALID_API_MODES:
                logger.warning("clean_rooms: mode must be UserRoom or UltraClean, got %.32r", mode)
                return
            floor_id = get_floor_id()
            if not floor_id:
                logger.warning("clean_rooms: no floor_id available")
                return
            await handler.clean_rooms(
                device_id, rooms=to_api_rooms(rooms), floor_id=floor_id,
                clean_type=clean_type, clean_count=clean_count,
                mode=mode, use_v3=use_v3,
            )

        elif isinstance(command, str) and command.strip().lower() in COMMAND_NAMES:
            command = command.strip().lower()
            logger.info("Forwarding send_command '%s' as generic command", command)
            await handler.send_command(device_id, command)

        else:
            logger.warning("Ignoring unknown send_command %.32r for %s", command, device_id)

    def _extract_dsn(self, topic: str) -> str | None:
        """Extract DSN from topic like '<prefix>/{dsn}/command'.

        Matches on the whole prefix string, so a prefix with '/' in it
        (e.g. 'home/shark') works too (SHK-13).
        """
        head = f"{self._prefix}/"
        if not topic.startswith(head):
            return None
        parts = topic[len(head):].split("/")
        if len(parts) >= 2 and parts[0]:
            return parts[0]
        return None
