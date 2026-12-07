"""SHK-17: the HTTP layers against a loopback server.

What actually goes over the wire: headers, paths and payloads, the 401
refresh-and-retry, the Ayla sign-in cascade, and Auth0 code exchange plus
token persistence. A fake cloud on 127.0.0.1 plays every Shark endpoint.
"""

from __future__ import annotations

import dataclasses
import json
import stat
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src.ayla_api import AylaApi
from src.config import Settings
from src.const import REGIONS, OperatingMode
from src.exc import AylaApiError, SharkAuthError, SkegoxApiError
from src.shark_auth import SharkAuth
from src.skegox_api import SkegoxApi


def settings(tmp_path, **kw) -> Settings:
    base = dict(shark_username="u", shark_password="p", mqtt_host="h",
                token_dir=str(tmp_path))
    base.update(kw)
    return Settings(_env_file=None, **base)


class FakeCloud:
    """Answers each request from a script of (status, body) per route and
    records what it got."""

    def __init__(self):
        self.routes: dict[tuple[str, str], list] = {}
        self.calls: list[dict] = []
        self.server: TestServer | None = None

    def on(self, method: str, path: str, *responses):
        self.routes.setdefault((method, path), []).extend(responses)

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.read()
        try:
            parsed = json.loads(body) if body else None
        except ValueError:
            parsed = body.decode()
        self.calls.append({"method": request.method, "path": request.path,
                           "headers": dict(request.headers), "json": parsed})
        queue = self.routes.get((request.method, request.path))
        if not queue:
            return web.json_response({"error": "unscripted"}, status=599)
        status, data = queue.pop(0) if len(queue) > 1 else queue[0]
        return web.json_response(data, status=status)

    async def __aenter__(self):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        return self

    async def __aexit__(self, *a):
        await self.server.close()

    @property
    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    def region(self):
        u = self.url
        return dataclasses.replace(
            REGIONS["us"], auth0_url=u, auth0_token_url=f"{u}/oauth/token",
            ayla_login_url=f"{u}/ayla-login", ayla_device_url=f"{u}/ayla",
            skegox_base=f"{u}/skegox",
        )


def fake_auth(id_token="tok1"):
    auth = MagicMock()
    auth.id_token = id_token
    auth.ayla_access_token = None
    auth.ayla_refresh_token = None
    auth.ayla_token_expiry = None
    auth.ensure_authenticated = AsyncMock(return_value=id_token)
    return auth


# --- skegox ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skegox_headers_and_command_payload(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        path = "/skegox/devicesEndUserController/HH/devices/SND1"
        cloud.on("PATCH", path, (200, {}))
        api = SkegoxApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region())
        api.set_household("HH")
        await api.send_command("SND1", "return_to_base")
        call = cloud.calls[0]
        assert call["headers"]["Authorization"] == "Bearer tok1"
        assert call["headers"]["x-api-key"] == REGIONS["us"].skegox_api_key
        assert call["headers"]["x-iotn-request-signature"].startswith("SN-HMAC-SHA256 Credential=")
        assert call["json"] == {"shadow": {"properties": {"desired": {
            "Operating_Mode": int(OperatingMode.RETURN)}}}}


@pytest.mark.asyncio
async def test_skegox_401_refreshes_once_and_retries(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        path = "/skegox/devicesEndUserController/HH/devices/SND1"
        cloud.on("GET", path, (401, {}), (200, {"deviceId": "SND1"}))
        auth = fake_auth("old")

        async def refresh(**kw):
            auth.id_token = "new"
            return "new"

        auth.ensure_authenticated = AsyncMock(side_effect=refresh)
        api = SkegoxApi(settings(tmp_path), auth, session=session, region=cloud.region())
        api.set_household("HH")
        assert await api.get_device("SND1") == {"deviceId": "SND1"}
        auth.ensure_authenticated.assert_awaited_once_with(force_refresh=True, stale_token="old")
        assert [c["headers"]["Authorization"] for c in cloud.calls] == ["Bearer old", "Bearer new"]


@pytest.mark.asyncio
async def test_skegox_errors_are_skegox_errors(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", "/skegox/devicesEndUserController/HH/devices/X", (500, {"msg": "boom"}))
        api = SkegoxApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region())
        api.set_household("HH")
        with pytest.raises(SkegoxApiError) as err:
            await api.get_device("X")
        assert isinstance(err.value, AylaApiError)  # old callers still catch it


@pytest.mark.asyncio
@pytest.mark.parametrize("use_v3", [True, False])
async def test_skegox_room_clean_payloads(tmp_path, use_v3):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("PATCH", "/skegox/devicesEndUserController/HH/devices/S", (200, {}))
        api = SkegoxApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region())
        api.set_household("HH")
        await api.clean_rooms("S", ["AZ_1", "AZ_2"], "F1", "dry", 2, "UltraClean", use_v3)
        desired = [c["json"]["shadow"]["properties"]["desired"] for c in cloud.calls]
        if use_v3:
            assert len(desired) == 1
            assert json.loads(desired[0]["AreasToClean_V3"]) == {
                "areas_to_clean": {"UltraClean": ["AZ_1", "AZ_2"]},
                "clean_count": 2, "floor_id": "F1", "cleantype": "dry",
            }
        else:
            assert json.loads(desired[0]["Areas_To_Clean"]) == {
                "floor_id": "F1", "areas_to_clean": ["UltraClean:AZ_1", "UltraClean:AZ_2"],
                "clean_count": 2,
            }
            assert desired[1] == {"Operating_Mode": 2}


@pytest.mark.asyncio
async def test_skegox_presigned_url_must_be_https(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", "/skegox/devicesEndUserController/HH/devices/S/property-files",
                 (200, {"files": [{"presignedUrl": f"{cloud.url}/s3/file"}], "count": 1}))
        cloud.on("GET", "/s3/file", (200, {"leak": True}))
        api = SkegoxApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region())
        api.set_household("HH")
        assert await api.fetch_property_file("S", "MARD") is None
        assert [c["path"] for c in cloud.calls] == [
            "/skegox/devicesEndUserController/HH/devices/S/property-files",
        ]  # the wrapper was read, the plain-http file never fetched


# --- Ayla -------------------------------------------------------------------------


def ayla_tokens(n):
    return {"access_token": f"a{n}", "refresh_token": f"r{n}", "expires_in": 3600}


@pytest.mark.asyncio
async def test_ayla_sign_in_and_property_write(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("POST", "/ayla-login/api/v1/token_sign_in", (200, ayla_tokens(1)))
        cloud.on("POST", "/ayla/apiv1/dsns/D1/properties/SET_Operating_Mode/datapoints.json",
                 (201, {}))
        auth = fake_auth("idtok")
        api = AylaApi(settings(tmp_path), auth, session=session, region=cloud.region())
        await api.sign_in("idtok")
        await api.send_command("D1", "start")
        sign_in, write = cloud.calls
        assert sign_in["json"]["token"] == "idtok"
        assert sign_in["json"]["app_id"] == REGIONS["us"].ayla_app_id
        assert write["headers"]["Authorization"] == "auth_token a1"
        assert write["json"] == {"datapoint": {"value": 2}}
        auth.update_ayla_tokens.assert_called_once()


@pytest.mark.asyncio
async def test_ayla_401_refreshes_and_retries(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("GET", "/ayla/apiv1/devices.json", (401, {}), (200, []))
        cloud.on("POST", "/ayla-login/users/refresh_token.json", (200, ayla_tokens(2)))
        api = AylaApi(settings(tmp_path), fake_auth(), session=session, region=cloud.region())
        api._access_token, api._refresh_token = "a1", "r1"
        api._token_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
        assert await api.list_devices() == []
        assert cloud.calls[1]["json"] == {"user": {"refresh_token": "r1"}}
        assert cloud.calls[2]["headers"]["Authorization"] == "auth_token a2"


@pytest.mark.asyncio
async def test_ayla_cascade_refresh_fails_then_signs_in_with_fresh_auth0(tmp_path):
    async with FakeCloud() as cloud, aiohttp.ClientSession() as session:
        cloud.on("POST", "/ayla-login/users/refresh_token.json", (401, {}))
        # The first sign-in uses a stale Auth0 token and is refused.
        cloud.on("POST", "/ayla-login/api/v1/token_sign_in", (401, {}), (200, ayla_tokens(3)))
        cloud.on("GET", "/ayla/apiv1/devices.json", (200, []))
        auth = fake_auth()
        auth.ensure_authenticated = AsyncMock(side_effect=["stale", "fresh"])
        api = AylaApi(settings(tmp_path), auth, session=session, region=cloud.region())
        api._access_token, api._refresh_token = "a1", "r1"
        api._token_expiry = datetime.now(timezone.utc) - timedelta(minutes=1)
        assert await api.list_devices() == []
        sign_ins = [c["json"]["token"] for c in cloud.calls if c["path"].endswith("token_sign_in")]
        assert sign_ins == ["stale", "fresh"]
        assert auth.ensure_authenticated.await_args_list[1].kwargs == {
            "force_refresh": True, "stale_token": "stale",
        }
        assert cloud.calls[-1]["headers"]["Authorization"] == "auth_token a3"


@pytest.mark.asyncio
async def test_ayla_network_errors_retry_then_raise_the_real_error(tmp_path, monkeypatch):
    from tenacity import wait_none

    api = AylaApi(settings(tmp_path), fake_auth(), region=dataclasses.replace(
        REGIONS["us"], ayla_device_url="http://127.0.0.1:9"))
    api._access_token = "a1"
    api._token_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    monkeypatch.setattr(api._request.retry, "wait", wait_none())
    with pytest.raises(aiohttp.ClientError):  # not tenacity.RetryError
        await api.list_devices()
    assert api._request.statistics["attempt_number"] == 3
    await api.close()


# --- Auth0 code exchange and token files ------------------------------------------


@pytest.mark.asyncio
async def test_code_exchange_saves_private_tokens(tmp_path):
    async with FakeCloud() as cloud:
        cloud.on("POST", "/oauth/token", (200, {
            "id_token": "ID", "access_token": "AT", "refresh_token": "RT",
        }))
        auth = SharkAuth(settings(tmp_path))
        auth._region = cloud.region()
        await auth.exchange_code_for_tokens("CODE", "VERIFIER")
        body = cloud.calls[0]["json"]
        assert body["grant_type"] == "authorization_code"
        assert (body["code"], body["code_verifier"]) == ("CODE", "VERIFIER")
        token_file = tmp_path / "shark2mqtt_tokens.json"
        assert json.loads(token_file.read_text())["auth0_refresh_token"] == "RT"
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        # A new process picks the same tokens up.
        again = SharkAuth(settings(tmp_path))
        assert again._load_tokens().auth0_id_token == "ID"


@pytest.mark.asyncio
async def test_code_exchange_error_is_auth_error(tmp_path):
    async with FakeCloud() as cloud:
        cloud.on("POST", "/oauth/token", (403, {"error": "invalid_grant"}))
        auth = SharkAuth(settings(tmp_path))
        auth._region = cloud.region()
        with pytest.raises(SharkAuthError, match="invalid_grant"):
            await auth.exchange_code_for_tokens("CODE", "V")
        assert not (tmp_path / "shark2mqtt_tokens.json").exists()


def test_auth_redirect_parser():
    from src.const import AUTH0_CUSTOM_SCHEME
    from src.shark_auth import parse_auth_redirect

    base = f"{AUTH0_CUSTOM_SCHEME}login.sharkninja.com/ios/callback"
    assert parse_auth_redirect(f"{base}?code=C1&state=S", "S") == "C1"
    assert parse_auth_redirect(f"{base}?code=C1&state=EVIL", "S") is None
    assert parse_auth_redirect(f"{base}?code=C1", "S") == "C1"
    assert parse_auth_redirect(f"{base}?error=denied&state=S", "S") is None
    assert parse_auth_redirect("https://login.sharkninja.com/?code=C1", "S") is None
