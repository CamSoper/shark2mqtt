"""Shark vacuum device model — maps Ayla properties to HA-friendly state."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from .const import (
    ERROR_CODES,
    OPERATING_MODE_TO_HA_STATE,
    POWER_MODE_NAMES,
    OperatingMode,
    PowerMode,
    PROP_GET_BATTERY_CAPACITY,
    PROP_GET_CHARGING_STATUS,
    PROP_GET_CLEANING_PARAMETERS,
    PROP_GET_DEVICE_MODEL_NUMBER,
    PROP_GET_DOCK_ERROR_CODE,
    PROP_GET_DOCK_SENSOR_DATA,
    PROP_GET_DOCK_KNOB_STATUS,
    PROP_GET_DOCKED_STATUS,
    PROP_GET_ERROR_CODE,
    PROP_GET_EVACUATE,
    PROP_GET_EVACUATE_RESUME_STATUS,
    PROP_GET_EVACUATING,
    PROP_GET_AREAS_TO_CLEAN_V3,
    PROP_GET_EXTENDED_ERROR_CODE,
    PROP_GET_FLOW_MODE,
    PROP_GET_MISSION_COMPLETE,
    PROP_GET_MOP_PLATE_ATTACHED,
    PROP_GET_OPERATING_MODE,
    PROP_GET_OPERATING_MODE_EX,
    PROP_GET_POWER_MODE,
    PROP_GET_RECHARGING_TO_RESUME,
    PROP_GET_RECOMMEND_RANDR,
    PROP_GET_REPLACE_BATTERY,
    PROP_GET_ROBOT_FIRMWARE_VERSION,
    PROP_GET_RSSI,
    PROP_GET_RUN_TIME_CUMULATIVE,
    PROP_GET_SCHEDULE,
    PROP_GET_WARNING_CODE,
)

logger = logging.getLogger(__name__)

# Operating_Mode_Ex sys_st values used for state (observed on UR2850ZEUS).
SYS_ST_PAUSED = 4
SYS_ST_RETURNING = 7
SYS_ST_DOCKED = 13
SYS_ST_DOCK_ACTIVITY = 32

# The cloud's connectivity flag alone is too twitchy to hang availability on.
# An Ayla robot that reported a property this recently is treated as
# reachable even when Ayla's connection_status says Offline (issue #74).
# Records left behind by a migration to skegox are months old, so this
# still filters those.
AYLA_REPORT_FRESH = timedelta(hours=24)
# ...but "busy right now" (fast polling) needs a much fresher report: a
# robot that is really cleaning reports constantly.
AYLA_REPORT_LIVE = timedelta(minutes=15)
# Skegox robots drop and re-open their cloud connection many times a day
# while sitting on the dock. Only a disconnect that has lasted this long
# counts as offline.
SKEGOX_DISCONNECT_GRACE = timedelta(minutes=15)


def _parse_cloud_time(value: Any) -> datetime | None:
    """A cloud timestamp ("2026-12-09T10:04:11Z") as aware UTC, or None."""
    if not isinstance(value, str) or not value or value == "null":
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class SharkVacuum:
    """Represents a Shark robot vacuum with its current state."""

    def __init__(self, device_data: dict[str, Any]) -> None:
        self.dsn: str = device_data["dsn"]
        self.product_name: str = device_data.get("product_name", "Shark Robot")
        self.model: str = device_data.get("model", "Unknown")
        self.oem_model: str = device_data.get("oem_model", "")
        self.lan_ip: str = device_data.get("lan_ip", "")
        self.connection_status: str = device_data.get("connection_status", "Offline")
        self._properties: dict[str, Any] = {}
        self.floor_id: str = ""
        self.rooms: list[str] = []
        self.has_areas_v3: bool = False
        self.api_backend: str = "ayla"
        # Newest time the robot itself reported a property to Ayla (None on
        # skegox, or when Ayla sent no usable timestamps).
        self.last_reported_at: datetime | None = None
        # When skegox last saw the robot's connection drop (None on Ayla,
        # or when skegox didn't say).
        self.last_disconnected_at: datetime | None = None
        self.room_name_map: dict[str, str] = {}
        # MOP_ROBOTS / NO_MOP_ROBOTS: True/False forces the mop capability
        # gates below; None leaves them to auto-detection.
        self.mop_override: bool | None = None
        # Set by the poll loop once this robot has reported a real
        # CleaningParameters value this session (see has_wet_dry).
        self.wet_dry_seen: bool = False

    def to_robot_room_names(self, rooms: list[str]) -> list[str]:
        """Reverse-map display names to robot_room_name values for the API.

        Clean commands must send the `robot_room_name` (e.g. `AZ_1`) that
        the device understands, not the human-readable display name we
        publish to HA. For accounts where MARD has identity mapping
        (robot_room_name == display name) this is a no-op. Unknown
        rooms pass through unchanged.

        See issue #4.
        """
        if not self.room_name_map:
            return list(rooms)
        reverse = {display: robot for robot, display in self.room_name_map.items()}
        return [reverse.get(r, r) for r in rooms]

    @classmethod
    def from_skegox(cls, device_data: dict[str, Any]) -> SharkVacuum:
        """Create a SharkVacuum from skegox API response."""
        metadata = device_data.get("metadata", {})
        registry = device_data.get("registry", {})
        telemetry = device_data.get("telemetry", {})
        connectivity = device_data.get("connectivityStatus", {})
        shadow = device_data.get("shadow", {})
        props = shadow.get("properties", {})
        reported = props.get("reported", {})

        # Extract SND from registry Battery_Serial_Num (format: DSN-SND)
        bsn = registry.get("Battery_Serial_Num", "")
        snd = bsn.split("-")[-1] if "-" in bsn else bsn

        # Build a device_data dict compatible with the constructor
        compat = {
            "dsn": snd or device_data.get("deviceId", ""),
            "product_name": metadata.get("deviceName", "Shark Robot"),
            "model": registry.get("Device_Model_Number", "Unknown"),
            "oem_model": registry.get("Device_Serial_Num", ""),
            # Only an explicit connected=false counts as offline: if skegox
            # ever omits the flag, robots must not all go unavailable.
            "connection_status": (
                "Offline"
                if isinstance(connectivity, dict) and connectivity.get("connected", True) is False
                else "Online"
            ),
        }
        vac = cls(compat)
        if isinstance(connectivity, dict):
            vac.last_disconnected_at = _parse_cloud_time(connectivity.get("lastDisconnectedAt"))

        # Populate properties from telemetry (real-time) and shadow (reported)
        # Telemetry has live battery/RSSI; shadow has operating mode, etc.
        for key, value in telemetry.items():
            vac._properties[f"GET_{key}"] = value

        for key, val_obj in reported.items():
            value = val_obj.get("value", val_obj) if isinstance(val_obj, dict) else val_obj
            vac._properties[f"GET_{key}"] = value

        # Also set firmware from registry
        fw = registry.get("FW_VERSION", "")
        if fw:
            vac._properties[PROP_GET_ROBOT_FIRMWARE_VERSION] = fw

        # Detect clean command capability from shadow properties
        vac.has_areas_v3 = "AreasToClean_V3" in reported

        # Parse room list from Robot_Room_List (format: "FloorID:Room1:Room2:...")
        room_list_raw = reported.get("Robot_Room_List", {})
        room_list_val = room_list_raw.get("value", room_list_raw) if isinstance(room_list_raw, dict) else room_list_raw
        if room_list_val and isinstance(room_list_val, str) and ":" in room_list_val:
            parts = room_list_val.split(":")
            vac.floor_id = parts[0]
            vac.rooms = parts[1:]

        # Also try to get floor_id from AreasToClean_V3 if not set
        if not vac.floor_id:
            atc = reported.get("AreasToClean_V3", {})
            atc_val = atc.get("value", atc) if isinstance(atc, dict) else atc
            if atc_val and isinstance(atc_val, str) and "floor_id" in atc_val:
                try:
                    import json as _json
                    atc_data = _json.loads(atc_val)
                    vac.floor_id = atc_data.get("floor_id", "")
                except (ValueError, TypeError):
                    pass

        vac.api_backend = "skegox"

        if logger.isEnabledFor(logging.DEBUG):
            name = metadata.get("deviceName", vac.dsn)
            raw_room_list = reported.get("Robot_Room_List", {})
            raw_v3 = reported.get("AreasToClean_V3", {})
            raw_v2 = reported.get("AreasToClean_V2", {})
            raw_atc = reported.get("Areas_To_Clean", {})
            def _val(x: Any) -> Any:
                return x.get("value", x) if isinstance(x, dict) else x

            def _short(x: Any) -> Any:
                # A few properties carry map URLs, error logs, or whole JSON
                # blobs. Truncate them so one device's dump stays one
                # readable line instead of scrolling a terminal off-screen.
                text = repr(x)
                if len(text) <= 240:
                    return x
                return f"{text[:240]}...<truncated, {len(text)} chars>"

            prop_names = sorted(reported.keys())
            hint_keywords = ("room", "area", "zone", "map", "floor")
            hint_props = {
                k: _val(reported[k])
                for k in prop_names
                if any(kw in k.lower() for kw in hint_keywords)
            }
            logger.debug(
                "Shadow dump for %s (%s): "
                "Robot_Room_List=%r, AreasToClean_V3=%r, AreasToClean_V2=%r, "
                "Areas_To_Clean=%r, parsed_floor_id=%r, parsed_rooms=%r",
                name, vac.dsn,
                _val(raw_room_list), _val(raw_v3), _val(raw_v2),
                _val(raw_atc), vac.floor_id, vac.rooms,
            )
            # Every reported property with its value. Logging only the names
            # (as this did originally) meant anyone reporting model-specific
            # behaviour could confirm a property existed but never say what
            # it was set to, which stalled issue #27. Values are what make a
            # bug report actionable, so dump them.
            logger.debug(
                "Shadow values for %s: %s",
                name,
                {k: _short(_val(reported[k])) for k in prop_names},
            )
            logger.debug(
                "Room/area/zone/map/floor properties for %s: %s",
                name, hint_props,
            )

        return vac

    def update_properties(self, properties: list[dict[str, Any]]) -> None:
        """Update device properties from Ayla API response.

        The Ayla properties response is a list of dicts, each with a
        "property" key containing {name, value, ...}.
        """
        for prop_wrapper in properties:
            prop = prop_wrapper.get("property", {})
            name = prop.get("name")
            value = prop.get("value")
            if name is not None:
                self._properties[name] = value
            # Only what the robot sent: SET_ properties are stamped by our
            # own commands, which a dead robot accepts just as happily.
            if isinstance(name, str) and name.startswith("GET_"):
                stamp = _parse_cloud_time(prop.get("data_updated_at"))
                if stamp and (self.last_reported_at is None or stamp > self.last_reported_at):
                    self.last_reported_at = stamp

    def _get_prop(self, name: str, default: Any = None) -> Any:
        return self._properties.get(name, default)

    def _get_int_prop(self, name: str, default: int = 0) -> int:
        val = self._properties.get(name, default)
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    # --- State properties ---

    @property
    def operating_mode(self) -> OperatingMode | None:
        val = self._get_int_prop(PROP_GET_OPERATING_MODE, -1)
        try:
            return OperatingMode(val)
        except ValueError:
            # -1 means the property was ABSENT; anything else means it
            # was present but out-of-enum. Silently returning None here
            # makes ha_state report `idle`, which is indistinguishable
            # from a genuinely idle robot.
            logger.warning(
                "UNMAPPED_OPERATING_MODE coerced=%r present=%s raw=%r | Operating_Mode_Ex=%r robot_status=%r DockedStatus=%r Charging_Status=%r CleanComplete=%r MissionComplete=%r RunTimeCycle=%r Error_Code=%r",
                val,
                PROP_GET_OPERATING_MODE in self._properties,
                self._properties.get(PROP_GET_OPERATING_MODE, "<ABSENT>"),
                self._properties.get("GET_Operating_Mode_Ex", "<ABSENT>"),
                self._properties.get("GET_robot_status", "<ABSENT>"),
                self._properties.get("GET_DockedStatus", "<ABSENT>"),
                self._properties.get("GET_Charging_Status", "<ABSENT>"),
                self._properties.get("GET_CleanComplete", "<ABSENT>"),
                self._properties.get("GET_MissionComplete", "<ABSENT>"),
                self._properties.get("GET_RunTimeCycle", "<ABSENT>"),
                self._properties.get("GET_Error_Code", "<ABSENT>"),
            )
            return None

    @property
    def is_docked(self) -> bool:
        # Charging implies docked: the robot can't charge off the dock,
        # but skegox can report a stale DockedStatus=0 for days after a
        # completed return (issue #29).
        return (
            self._get_int_prop(PROP_GET_DOCKED_STATUS) == 1
            or self.is_charging
        )

    @property
    def error_code(self) -> int:
        return self._get_int_prop(PROP_GET_ERROR_CODE)

    @property
    def error_text(self) -> str:
        return ERROR_CODES.get(self.error_code, f"Unknown error ({self.error_code})")

    @property
    def ha_state(self) -> str:
        """Map device state to HA vacuum state string."""
        if self.error_code != 0:
            return "error"

        if self.uses_job_state:
            job_state = self._job_aware_state()
            if job_state is not None:
                return job_state

        mode = self.operating_mode
        if mode is None:
            return "idle"

        # Docked + charging/idle takes priority over operating mode
        if self.is_docked and mode in (OperatingMode.STOP, OperatingMode.RETURN):
            return "docked"

        return OPERATING_MODE_TO_HA_STATE.get(mode, "idle")

    def _job_aware_state(self) -> str | None:
        """State from sys_st + the job, for models that report both.

        Ignores DockedStatus, Charging_Status and Operating_Mode, which go
        stale on these models (e.g. "docked" for a whole scheduled run, or
        not docked while sitting on the dock). Returns None to fall back to
        the Operating_Mode mapping for combinations not covered here.
        """
        sys_st = self.sys_st
        if self.job_active:
            if sys_st == SYS_ST_PAUSED:
                return "paused"
            if sys_st == SYS_ST_RETURNING:
                return "returning"
            # Back on the dock mid-job (e.g. recharging to resume). The job
            # still counts as active for polling.
            if sys_st == SYS_ST_DOCKED or self._get_prop(PROP_GET_RECHARGING_TO_RESUME) is True:
                return "docked"
            # Back on the dock to empty the bin mid-job: dock activity while
            # Evacuating. Without Evacuating, 32 has also been seen while the
            # robot was out cleaning (stale scheduled run), so that stays
            # "cleaning".
            if sys_st == SYS_ST_DOCK_ACTIVITY and self.is_evacuating:
                return "docked"
            # Cleaning, and other dock activity (filling, washing) during a
            # job, which HA has no state for.
            return "cleaning"
        if sys_st == SYS_ST_RETURNING:
            return "returning"
        if sys_st in (SYS_ST_DOCKED, SYS_ST_DOCK_ACTIVITY):
            return "docked"
        return None

    @property
    def battery_level(self) -> int:
        return self._get_int_prop(PROP_GET_BATTERY_CAPACITY)

    @property
    def is_charging(self) -> bool:
        return self._get_int_prop(PROP_GET_CHARGING_STATUS) == 1

    @property
    def power_mode(self) -> PowerMode | None:
        val = self._get_int_prop(PROP_GET_POWER_MODE, -1)
        try:
            return PowerMode(val)
        except ValueError:
            return None

    @property
    def fan_speed(self) -> str:
        mode = self.power_mode
        if mode is None:
            return "normal"
        return POWER_MODE_NAMES.get(mode, "normal")

    @property
    def flow_mode(self) -> PowerMode | None:
        """Mop water flow level (vac+mop combo models). Same 0/1/2 scale
        as power_mode (eco/normal/max); confirmed against the SharkClean
        app's "Water Flow Level" slider."""
        val = self._get_int_prop(PROP_GET_FLOW_MODE, -1)
        try:
            return PowerMode(val)
        except ValueError:
            return None

    @property
    def water_flow(self) -> str:
        mode = self.flow_mode
        if mode is None:
            return "normal"
        return POWER_MODE_NAMES.get(mode, "normal")

    @property
    def has_flow_mode(self) -> bool:
        """Whether this model has a mop plate with a water flow setting.

        Flow_Mode alone is NOT a reliable signal — dry-only models
        (e.g. AV251WAXUS) and wet/dry models (UR2850ZEUS) also report it.
        MopPlateAttached is the auto-detection gate, but it isn't perfect
        either: some vacuum-only models (UR2360EEUS) carry it in their
        shadow too, which is what MOP_ROBOTS / NO_MOP_ROBOTS are for.
        """
        if self.mop_override is not None:
            return self.mop_override
        return PROP_GET_MOP_PLATE_ATTACHED in self._properties

    @property
    def cleaning_parameters(self) -> dict[str, Any]:
        """CleaningParameters parsed to a dict; {} when empty or unparseable."""
        raw = self._get_prop(PROP_GET_CLEANING_PARAMETERS)
        if isinstance(raw, dict):
            return raw
        if not isinstance(raw, str) or not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @property
    def has_wet_dry(self) -> bool:
        """Whether this model supports wet/dry/deep clean modes.

        Wet/dry models (UR2850ZEUS, RV2820YEUS) report CleaningParameters as
        a JSON object like '{"Dry":1,"Wet":0,"Deep":0,"CleanStage":2}'.
        Mere presence is NOT enough: a vacuum-only UR2360EEUS carries the
        property as an empty string. So it takes a real value, and once
        seen it sticks for the session (wet_dry_seen) in case the value is
        cleared between runs. MOP_ROBOTS / NO_MOP_ROBOTS override it.
        """
        if self.mop_override is not None:
            return self.mop_override
        if self.wet_dry_seen:
            return True
        params = self.cleaning_parameters
        return any(k in params for k in ("Wet", "Dry", "Deep"))

    @property
    def dock_sensor_data(self) -> dict[str, Any]:
        """The base's water tank sensors, parsed from DockSensorData.

        The property is a JSON string on the models seen so far; a dict is
        accepted too. Anything unparseable reads as no data.
        """
        raw = self._get_prop(PROP_GET_DOCK_SENSOR_DATA)
        if isinstance(raw, dict):
            return raw
        if not isinstance(raw, str) or not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @property
    def has_dock_tanks(self) -> bool:
        """Whether this robot's base reports clean/dirty water tanks."""
        data = self.dock_sensor_data
        return isinstance(data.get("CleanTank"), dict) or isinstance(data.get("GreyTank"), dict)

    def _tank_flag(self, tank: str, flag: str) -> bool | None:
        value = self.dock_sensor_data.get(tank)
        if not isinstance(value, dict) or flag not in value:
            return None
        try:
            return int(value[flag]) != 0
        except (TypeError, ValueError):
            return None

    @property
    def clean_tank_empty(self) -> bool | None:
        """Clean water tank empty (or removed); None if not reported."""
        return self._tank_flag("CleanTank", "Empty")

    @property
    def dirty_tank_full(self) -> bool | None:
        """Dirty (grey) water tank full (or removed); None if not reported."""
        return self._tank_flag("GreyTank", "Full")

    @property
    def rssi(self) -> int:
        # Some models report RSSI as positive, others as negative dBm.
        # Real WiFi RSSI is always ≤ 0 dBm, so normalize to negative.
        return -abs(self._get_int_prop(PROP_GET_RSSI))

    @property
    def firmware_version(self) -> str:
        return str(self._get_prop(PROP_GET_ROBOT_FIRMWARE_VERSION, ""))

    @property
    def model_number(self) -> str:
        return str(self._get_prop(PROP_GET_DEVICE_MODEL_NUMBER, self.model))

    @property
    def is_online(self) -> bool:
        """The cloud's own connectivity flag, as reported."""
        return self.connection_status == "Online"

    def reachable(self, ayla_window: timedelta = AYLA_REPORT_FRESH) -> bool:
        """Whether to treat the robot as there, which takes more than the
        cloud's flag. Ayla lists some working robots as Offline while still
        serving their live data (issue #74), so a recent report counts.
        Skegox robots reconnect many times a day, so a disconnect only
        counts once it has lasted SKEGOX_DISCONNECT_GRACE.

        A timestamp in the future (clock skew, bad data) is not evidence.
        """
        if self.is_online:
            return True
        now = datetime.now(timezone.utc)
        if self.api_backend == "ayla":
            seen = self.last_reported_at
            return seen is not None and timedelta(0) <= now - seen < ayla_window
        dropped = self.last_disconnected_at
        return dropped is not None and timedelta(0) <= now - dropped < SKEGOX_DISCONNECT_GRACE

    @property
    def is_reachable(self) -> bool:
        return self.reachable()

    @property
    def is_live(self) -> bool:
        """Reachable on fresh enough evidence to justify fast polling."""
        return self.reachable(ayla_window=AYLA_REPORT_LIVE)

    @property
    def is_evacuating(self) -> bool:
        """Self-empty dock is actively emptying the bin."""
        return self._get_int_prop(PROP_GET_EVACUATING) == 1

    @property
    def evacuate_state(self) -> int:
        return self._get_int_prop(PROP_GET_EVACUATE)

    @property
    def evacuate_resume_status(self) -> bool:
        return self._get_int_prop(PROP_GET_EVACUATE_RESUME_STATUS) == 1

    @property
    def dock_error_code(self) -> int:
        return self._get_int_prop(PROP_GET_DOCK_ERROR_CODE)

    @property
    def dock_knob_status(self) -> int:
        return self._get_int_prop(PROP_GET_DOCK_KNOB_STATUS)

    @property
    def warning_code(self) -> int:
        """Separate warning channel from error_code — non-fatal conditions."""
        return self._get_int_prop(PROP_GET_WARNING_CODE)

    @property
    def extended_error_code(self) -> str:
        return str(self._get_prop(PROP_GET_EXTENDED_ERROR_CODE, "") or "")

    @property
    def run_time_cumulative(self) -> int:
        return self._get_int_prop(PROP_GET_RUN_TIME_CUMULATIVE)

    @property
    def replace_battery(self) -> bool:
        return self._get_int_prop(PROP_GET_REPLACE_BATTERY) == 1

    @property
    def recommend_rest_and_recharge(self) -> bool:
        return self._get_int_prop(PROP_GET_RECOMMEND_RANDR) == 1

    # --- Job state (models reporting Operating_Mode_Ex / AreasToClean_V3) ---

    def _get_json_dict_prop(self, name: str) -> dict[str, Any] | None:
        """Return a property holding a JSON object as a dict, else None."""
        val = self._get_prop(name)
        if isinstance(val, dict):
            return val
        if isinstance(val, str):
            try:
                parsed = json.loads(val)
            except ValueError:
                return None
            if isinstance(parsed, dict):
                return parsed
        return None

    @property
    def sys_st(self) -> int | None:
        """The robot's system state code from Operating_Mode_Ex, if reported.

        Observed on UR2850ZEUS: 4 paused, 5 stopped by error, 6 cleaning,
        7 returning, 13 docked, 32 dock activity (filling, washing).
        """
        ex = self._get_json_dict_prop(PROP_GET_OPERATING_MODE_EX)
        if ex is None:
            return None
        val = ex.get("sys_st")
        if isinstance(val, bool) or not isinstance(val, int):
            return None
        return val

    @property
    def _job(self) -> dict[str, Any] | None:
        val = self._get_prop(PROP_GET_AREAS_TO_CLEAN_V3)
        if val == "*":
            return {}
        return self._get_json_dict_prop(PROP_GET_AREAS_TO_CLEAN_V3)

    @property
    def job_active(self) -> bool | None:
        """Whether a clean job is assigned, from AreasToClean_V3.

        The job stays set while paused and resets to "*" when it ends,
        which makes it the most reliable "running" signal on models that
        report it. None when the field is absent or unreadable.
        """
        job = self._job
        if job is None:
            return None
        return bool(job)

    @property
    def job_clean_type(self) -> str | None:
        job = self._job
        val = job.get("cleantype") if job else None
        return val if isinstance(val, str) else None

    @property
    def job_trigger(self) -> str | None:
        job = self._job
        val = job.get("trigger") if job else None
        return val if isinstance(val, str) else None

    @property
    def mission_complete(self) -> bool | None:
        """The robot's raw MissionComplete flag; None when not reported.

        On RV3020XEUS and RV2820ZEUS it stays false through a whole-floor
        run, including the dock visit between the vacuum and mop passes
        (issue #64). Not used for state: on UR2850ZEUS it reads true in the
        middle of a mop run.
        """
        val = self._get_prop(PROP_GET_MISSION_COMPLETE)
        if isinstance(val, bool):
            return val
        if isinstance(val, int) and val in (0, 1):
            return bool(val)
        return None

    @property
    def uses_job_state(self) -> bool:
        """True when both job fields are readable, enabling job-aware state."""
        return self.sys_st is not None and self.job_active is not None

    @property
    def schedule(self) -> dict[str, Any] | None:
        val = self._get_prop(PROP_GET_SCHEDULE)
        return val if isinstance(val, dict) and val else None

    # --- MQTT payloads ---

    def to_state_payload(self) -> dict[str, Any]:
        """Payload for the state topic."""
        return {
            "state": self.ha_state,
            "fan_speed": self.fan_speed,
        }

    def to_attributes_payload(self) -> dict[str, Any]:
        """Payload for the attributes topic."""
        attrs: dict[str, Any] = {
            "battery_level": self.battery_level,
            "is_charging": self.is_charging,
            "error_code": self.error_code,
            "error_text": self.error_text,
            "rssi": self.rssi,
            # STOP is 0, which is falsy, so compare against None explicitly.
            "operating_mode": self.operating_mode.name if self.operating_mode is not None else "unknown",
            "is_docked": self.is_docked,
            # The cloud's connectivity flag. Two unreachable polls in a row
            # make the entities unavailable (see is_reachable).
            "cloud_online": self.is_online,
            "firmware_version": self.firmware_version,
            "model_number": self.model_number,
            "is_evacuating": self.is_evacuating,
            "evacuate_state": self.evacuate_state,
            "evacuate_resume_status": self.evacuate_resume_status,
            "dock_error_code": self.dock_error_code,
            "dock_knob_status": self.dock_knob_status,
            "warning_code": self.warning_code,
            "extended_error_code": self.extended_error_code,
            "run_time_cumulative": self.run_time_cumulative,
            "replace_battery": self.replace_battery,
            "recommend_rest_and_recharge": self.recommend_rest_and_recharge,
        }
        # Models without a mop plate (vac-only or wet/dry models whose
        # Flow_Mode is unused) would get an invented water flow setting.
        if self.has_flow_mode:
            attrs["water_flow"] = self.water_flow
        # Only bases with water tanks report these, so vac-only and
        # self-empty-only models don't get sensors their hardware can't fill.
        if self.has_dock_tanks:
            attrs["clean_tank_empty"] = self.clean_tank_empty
            attrs["dirty_tank_full"] = self.dirty_tank_full
        if self.rooms:
            attrs["rooms"] = self.rooms
            attrs["floor_id"] = self.floor_id
        if self.schedule:
            attrs["schedule"] = self.schedule
        # Only on models that report these fields, so other models' attribute
        # sets stay exactly as they were.
        sys_st = self.sys_st
        if sys_st is not None:
            attrs["sys_st"] = sys_st
        job_active = self.job_active
        if job_active is not None:
            attrs["job_active"] = job_active
            attrs["job_clean_type"] = self.job_clean_type
            attrs["job_trigger"] = self.job_trigger
        mission_complete = self.mission_complete
        if mission_complete is not None:
            attrs["mission_complete"] = mission_complete
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        """HA MQTT device info block."""
        return {
            "identifiers": [f"shark2mqtt_{self.dsn}"],
            "name": self.product_name,
            "manufacturer": "SharkNinja",
            "model": self.model_number,
            "sw_version": self.firmware_version,
        }
