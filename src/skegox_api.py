"""SharkNinja cloud API client (skegox).

The new SharkNinja backend replaces the legacy Ayla API for migrated devices.
Signature headers are required but not validated — only the Bearer token
and API key are checked server-side.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import aiohttp

from .commands import command_property, level_value
from .const import REGIONS
from .http_util import read_capped
from .exc import AylaApiError, SharkAuthError

if TYPE_CHECKING:
    from .config import Settings
    from .shark_auth import SharkAuth

logger = logging.getLogger(__name__)

# A "no household" answer is re-checked this often (it could be a glitch
# or a migration in progress).
NO_HOUSEHOLD_RECHECK_SECONDS = 3600
# How long the polled device roster is reused. A robot added in the Shark
# app can take up to this long to appear.
DEVICE_LIST_TTL_SECONDS = 3600

SKEGOX_CALLER = "ENDUSER_MOBILEAPP"


class SkegoxApi:
    """Async client for the SharkNinja cloud API."""

    def __init__(self, config: Settings, auth: SharkAuth) -> None:
        self._config = config
        self._auth = auth
        self._region = REGIONS[config.shark_region]
        self._session: aiohttp.ClientSession | None = None
        self._household_id: str | None = None
        self._user_id: str | None = None
        self._no_household = False
        self._no_household_at = 0.0
        self.last_failed: set[str] = set()
        self._device_list: list[dict[str, Any]] | None = None
        self._device_list_at = 0.0

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    def _headers(self) -> dict[str, str]:
        """Build request headers with fake signature (server doesn't validate)."""
        now = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        return {
            "Authorization": f"Bearer {self._auth.id_token}",
            "content-type": "application/json",
            "x-api-key": self._region.skegox_api_key,
            "x-iotn-request-signature": (
                f"SN-HMAC-SHA256 Credential=x/{now}/*/end-user-api/sn_request, "
                f"SignedHeaders=host;x-sn-date;x-sn-nonce, "
                f"Signature={secrets.token_hex(32)}"
            ),
            "x-iotn-caller": SKEGOX_CALLER,
            "x-sn-nonce": secrets.token_hex(16),
            "x-sn-date": now,
        }

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Make an authenticated request to the skegox API."""
        session = await self._get_session()
        url = f"{self._region.skegox_base}{path}"
        used_token = self._auth.id_token
        headers = self._headers()

        async with session.request(method, url, headers=headers, **kwargs) as resp:
            if resp.status == 401:
                # Token expired — refresh and retry
                logger.warning("Skegox 401 — refreshing auth")
                await self._auth.ensure_authenticated(
                    force_refresh=True, stale_token=used_token,
                )
                headers = self._headers()
                async with session.request(method, url, headers=headers, **kwargs) as retry:
                    if retry.status >= 300:
                        text = await retry.text()
                        raise AylaApiError(f"Skegox error ({retry.status}): {text}")
                    return await retry.json()
            if resp.status >= 300:
                text = await resp.text()
                raise AylaApiError(f"Skegox error ({resp.status}): {text}")
            return await resp.json()

    # --- Device discovery ---

    async def discover(self) -> None:
        """Discover user ID from JWT and household ID from skegox API."""
        logger.info("Using skegox endpoint: %s", self._region.skegox_base)
        import base64
        token = self._auth.id_token
        if not token:
            raise SharkAuthError("No id_token available")

        # Extract user ID from JWT sub claim
        parts = token.split(".")
        payload = parts[1] + "=" * (4 - len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        sub = claims.get("sub", "")
        self._user_id = sub.split("|", 1)[1] if "|" in sub else sub
        logger.info("User ID: %s", self._user_id)

        # Auto-discover household ID if not set
        if not self._household_id:
            data = await self._request(
                "GET", f"/householdsEndUser?userId={self._user_id}"
            )
            households = data.get("households", [])
            if households:
                self._household_id = households[0]
                logger.info("Discovered household ID: %s", self._household_id)
            else:
                # A pure-Ayla account has no skegox household. That isn't
                # an auth failure: report no robots so the Ayla fallback
                # runs (SHK-8).
                logger.info("No skegox household for this account; skegox has no robots")
                self._no_household = True
                self._no_household_at = time.monotonic()

    async def auto_discover_household(self) -> str | None:
        """Auto-discover household ID by querying Ayla for a device SND,
        then probing skegox with common household ID patterns.

        Returns the household ID if found, or None.
        """
        # Get a SND from Ayla
        session = await self._get_session()
        id_token = self._auth.id_token
        if not id_token:
            return None

        try:
            async with session.post(
                f"{self._region.ayla_login_url}/api/v1/token_sign_in",
                json={
                    "app_id": self._region.ayla_app_id,
                    "app_secret": self._region.ayla_app_secret,
                    "token": id_token,
                },
            ) as resp:
                if resp.status >= 300:
                    return None
                ayla_data = await resp.json()

            ayla_headers = {"Authorization": f"auth_token {ayla_data['access_token']}"}

            async with session.get(
                f"{self._region.ayla_device_url}/apiv1/devices.json",
                headers=ayla_headers,
            ) as resp:
                devices = await resp.json()

            # Get SND from first device
            for d in devices:
                dev = d.get("device", {})
                dsn = dev.get("dsn", "")
                async with session.get(
                    f"{self._region.ayla_device_url}/apiv1/dsns/{dsn}/properties.json",
                    headers=ayla_headers,
                ) as resp:
                    if resp.status >= 300:
                        continue
                    props = await resp.json()

                for p in props:
                    prop = p.get("property", {})
                    if prop.get("name") == "GET_Battery_Serial_Num":
                        bsn = prop.get("value", "")
                        if "-" in bsn:
                            snd = bsn.split("-")[-1]
                            # Now get the household from skegox
                            # The HAR showed householdsEndUser/{hh}/users/{uid}
                            # returns items with householdId. But we need hh.
                            # Try: the household ID format is a ULID.
                            # We can try to query the device directly on skegox
                            # using a wildcard... no, API doesn't support that.
                            #
                            # Actually: let's just log the SND and tell the user
                            # to check the Shark app or HAR capture.
                            logger.info(
                                "Found device SND: %s (DSN: %s). "
                                "Household ID must be obtained from the SharkClean app "
                                "or a network traffic capture.",
                                snd, dsn,
                            )
                            return None

        except Exception:
            logger.debug("Auto-discover failed", exc_info=True)
        return None

    async def list_devices(self, max_age: float = 0) -> list[dict[str, Any]]:
        """List all devices for the user.

        max_age: reuse the last list if it's younger than this many seconds.
        The roster barely changes, so polling uses DEVICE_LIST_TTL_SECONDS
        instead of asking every poll (SHK-10).
        """
        if (
            max_age > 0
            and self._device_list is not None
            and time.monotonic() - self._device_list_at < max_age
        ):
            return self._device_list
        if not self._user_id or not self._household_id:
            await self.discover()

        path = f"/devicesEndUserController/{self._household_id}/users/{self._user_id}"
        data = await self._request("GET", path)
        items = data.get("items", data) if isinstance(data, dict) else data
        items = items if isinstance(items, list) else [items]
        self._device_list = items
        self._device_list_at = time.monotonic()
        return items

    def set_household(self, household_id: str) -> None:
        """Set the household ID."""
        self._household_id = household_id
        self._device_list = None

    async def get_device(self, snd: str) -> dict[str, Any]:
        """Get full device state including shadow, telemetry, connectivity."""
        if not self._household_id:
            raise SharkAuthError("No household ID set")
        path = f"/devicesEndUserController/{self._household_id}/devices/{snd}"
        return await self._request("GET", path)

    async def get_all_devices(self) -> list[dict[str, Any]]:
        """Get full state for all devices.

        One robot's failed fetch no longer fails the lot: its id goes in
        `last_failed` and the rest are returned (SHK-8).
        """
        self.last_failed = set()
        if (
            not self._household_id
            and self._no_household
            and time.monotonic() - self._no_household_at < NO_HOUSEHOLD_RECHECK_SECONDS
        ):
            return []
        if not self._user_id or not self._household_id:
            await self.discover()
            if not self._household_id:
                return []
        device_list = await self.list_devices(max_age=DEVICE_LIST_TTL_SECONDS)
        devices = []
        for dev in device_list:
            snd = dev.get("deviceId", dev.get("snd"))
            if not snd:
                continue
            try:
                devices.append(await self.get_device(snd))
            except SharkAuthError:
                raise
            except Exception:
                logger.warning("Skegox fetch failed for device %s", snd, exc_info=True)
                self.last_failed.add(snd)
                # Maybe it was removed: re-read the roster next poll.
                self._device_list = None
        return devices

    async def fetch_property_file(
        self, snd: str, property_name: str,
    ) -> bytes | None:
        """Fetch a file-type property's content from skegox.

        Two requests: a wrapper GET that returns a presigned S3 URL,
        then a follow-up GET on the presigned URL for the actual bytes.
        Returns None if the wrapper has no files or any step fails.
        """
        if not self._household_id:
            raise SharkAuthError("No household ID set")
        path = (
            f"/devicesEndUserController/{self._household_id}"
            f"/devices/{snd}/property-files?properties={property_name}"
        )
        try:
            wrapper = await self._request("GET", path)
        except Exception:
            logger.debug(
                "Skegox property-files wrapper fetch failed for %s/%s",
                snd, property_name, exc_info=True,
            )
            return None
        files = wrapper.get("files") if isinstance(wrapper, dict) else None
        if not files:
            logger.debug(
                "Skegox property-files for %s/%s: no files (count=%s)",
                snd, property_name,
                wrapper.get("count") if isinstance(wrapper, dict) else "?",
            )
            return None
        presigned = files[0].get("presignedUrl")
        if not presigned:
            logger.debug(
                "Skegox property-files for %s/%s: no presignedUrl",
                snd, property_name,
            )
            return None
        try:
            session = await self._get_session()
            if not isinstance(presigned, str) or not presigned.startswith("https://"):
                return None
            async with session.get(presigned) as resp:
                if resp.status >= 300:
                    logger.debug(
                        "Presigned URL fetch for %s/%s returned %d",
                        snd, property_name, resp.status,
                    )
                    return None
                return await read_capped(resp)
        except Exception:
            logger.debug(
                "Presigned URL fetch failed for %s/%s",
                snd, property_name, exc_info=True,
            )
            return None

    # --- Commands ---

    async def set_desired_property(
        self, snd: str, property_name: str, value: Any
    ) -> None:
        """Set a device property via shadow desired state."""
        if not self._household_id:
            raise SharkAuthError("No household ID set")
        path = f"/devicesEndUserController/{self._household_id}/devices/{snd}"
        payload = {"shadow": {"properties": {"desired": {property_name: value}}}}
        await self._request("PATCH", path, json=payload)
        logger.info("Set %s=%s on %s", property_name, value, snd)

    async def send_command(self, snd: str, command: str) -> None:
        """Send a vacuum command (start, stop, pause, return, locate, mop)."""
        entry = command_property(command, self._config.pause_operating_mode)
        if entry is None:
            logger.warning("Unknown command: %s", command)
            return
        prop, val = entry
        await self.set_desired_property(snd, prop, val)

    async def set_fan_speed(self, snd: str, speed: str) -> None:
        """Set vacuum fan speed (eco, normal, max)."""
        val = level_value(speed)
        if val is None:
            logger.warning("Unknown fan speed: %s", speed)
            return
        await self.set_desired_property(snd, "Power_Mode", val)

    async def set_water_flow(self, snd: str, level: str) -> None:
        """Set mop water flow level (eco, normal, max).

        Same 0/1/2 scale as Power_Mode; confirmed against the SharkClean
        app's "Water Flow Level" slider on a vacuum+mop combo model
        (RV2820YEUS). Only applies to devices with a mop tank — devices
        without Flow_Mode in their shadow will just no-op the PATCH.
        """
        val = level_value(level)
        if val is None:
            logger.warning("Unknown water flow level: %s", level)
            return
        await self.set_desired_property(snd, "Flow_Mode", val)

    async def clean_rooms(
        self,
        snd: str,
        rooms: list[str],
        floor_id: str,
        clean_type: str = "dry",
        clean_count: int = 1,
        mode: str = "UserRoom",
        use_v3: bool = False,
    ) -> None:
        """Start cleaning specific rooms.

        Args:
            snd: Device SND identifier.
            rooms: List of room names (e.g., ["Kitchen", "Den"]).
            floor_id: Floor identifier (e.g., "2A38EFA6").
            clean_type: "dry" for vacuum, "wet" for mop.
            clean_count: Number of passes (1 = normal, 2 = matrix/ultra).
            mode: "UserRoom" for normal, "UltraClean" for matrix clean.
            use_v3: True for devices with AreasToClean_V3 (dict format),
                    False for devices using Areas_To_Clean (list format).
        """
        if use_v3:
            areas_payload = json.dumps({
                "areas_to_clean": {mode: rooms},
                "clean_count": clean_count,
                "floor_id": floor_id,
                "cleantype": clean_type,
            })
            await self.set_desired_property(snd, "AreasToClean_V3", areas_payload)
        else:
            areas_payload = json.dumps({
                "floor_id": floor_id,
                "areas_to_clean": [f"{mode}:{room}" for room in rooms],
                "clean_count": clean_count,
            })
            await self.set_desired_property(snd, "Areas_To_Clean", areas_payload)
            await self.set_desired_property(snd, "Operating_Mode", 2)
        logger.info(
            "Clean rooms %s on %s (mode=%s, count=%d, v3=%s)",
            rooms, snd, mode, clean_count, use_v3,
        )
