"""Tests for region configuration (us / eu / apac)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from pydantic import ValidationError

from src.ayla_api import AylaApi
from src.config import Settings
from src.const import REGIONS
from src.exc import SharkAuthError
from src.shark_auth import SharkAuth


def make_config(region: str, tmp_path) -> MagicMock:
    config = MagicMock()
    config.shark_region = region
    config.shark_username = "test@example.com"
    config.shark_password = "hunter2"
    config.token_dir = str(tmp_path)
    config.log_level = "INFO"
    return config


class TestRegionSetting:
    @pytest.mark.parametrize("region", ["us", "eu", "apac"])
    def test_known_regions_are_accepted(self, region):
        settings = Settings(
            shark_username="u@example.com",
            shark_password="x",
            shark_region=region,
            mqtt_host="localhost",
        )
        assert settings.shark_region == region

    def test_unknown_region_is_rejected(self):
        with pytest.raises(ValidationError):
            Settings(
                shark_username="u@example.com",
                shark_password="x",
                shark_region="xx",
                mqtt_host="localhost",
            )

    def test_every_accepted_region_has_a_config(self):
        assert set(REGIONS) == {"us", "eu", "apac"}


class TestApacRegion:
    def test_auth0_tenant_is_loginaus(self):
        region = REGIONS["apac"]
        assert region.auth0_url == "https://loginaus.sharkninja.com"
        assert region.auth0_token_url == "https://loginaus.sharkninja.com/oauth/token"
        assert "loginaus.sharkninja.com" in region.auth0_redirect_uri

    def test_authorize_url_targets_au_tenant_and_client(self, tmp_path):
        auth = SharkAuth(make_config("apac", tmp_path))
        url = auth.build_authorize_url("state123", "challenge123")
        parsed = urlparse(url)
        query = parse_qs(parsed.query)

        assert parsed.netloc == "loginaus.sharkninja.com"
        assert query["client_id"] == [REGIONS["apac"].auth0_client_id]
        assert query["redirect_uri"] == [REGIONS["apac"].auth0_redirect_uri]

    def test_au_uses_its_own_skegox_host(self):
        hosts = {name: region.skegox_base for name, region in REGIONS.items()}
        assert hosts["apac"] == "https://stakra.fimm.thor.skegox.com"
        assert len(set(hosts.values())) == len(hosts)

    def test_au_uses_its_own_skegox_api_key(self):
        keys = {name: region.skegox_api_key for name, region in REGIONS.items()}
        assert keys["apac"] == "hsB8npwNlw12FkV1bqp0s2Ced7WkK9AQwzbZcEW9"
        assert len(set(keys.values())) == len(keys)

    def test_au_has_no_ayla_backend(self):
        assert REGIONS["apac"].has_ayla is False
        assert REGIONS["us"].has_ayla is True
        assert REGIONS["eu"].has_ayla is True

    @pytest.mark.asyncio
    async def test_ayla_sign_in_refuses_without_contacting_anything(self, tmp_path):
        api = AylaApi(make_config("apac", tmp_path), MagicMock())
        api._get_session = AsyncMock(side_effect=AssertionError("no network call expected"))

        with pytest.raises(SharkAuthError, match="not available"):
            await api.sign_in("some-id-token")


class TestApacPollLoop:
    """A skegox-only region never touches Ayla, whatever else is set."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ayla_merge", [False, True])
    async def test_poll_never_calls_ayla(self, ayla_merge, caplog):
        import asyncio

        from src.main import AylaPrefetch, poll_loop

        config = Settings(
            _env_file=None, shark_username="u", shark_password="p", mqtt_host="h",
            shark_region="apac", ayla_merge=ayla_merge, poll_interval=60,
        )
        api, ayla_api, mqtt = AsyncMock(), AsyncMock(), AsyncMock()
        api.get_all_devices.return_value = []  # would trigger the fallback
        prefetch = AylaPrefetch({}, {})
        task = asyncio.create_task(poll_loop(
            api, ayla_api, mqtt, AsyncMock(), config, {}, {}, {}, asyncio.Event(),
            ayla_prefetch=prefetch,
        ))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        api.get_all_devices.assert_awaited()
        ayla_api.get_devices.assert_not_awaited()
        assert prefetch.attempts == 0
        warned = "AYLA_MERGE is set" in caplog.text
        assert warned is ayla_merge
