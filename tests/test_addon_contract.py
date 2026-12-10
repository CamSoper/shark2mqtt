"""The HA add-on contract (AGENTS.md), pinned so a change can't break it quietly.

400HPMustang/shark2mqtt-addon builds FROM our published image, maps its
options to env vars, sets TOKEN_DIR=/data and runs `python -m src.main`.
Users' dashboards and automations hang on our MQTT topics and unique_ids.
If one of these tests fails, read AGENTS.md before "fixing" the test.

Regenerate the discovery snapshot ONLY for a deliberate, additive change:
    UPDATE_GOLDEN=1 python -m pytest tests/test_addon_contract.py
then review the diff: existing topics and unique_ids must not change.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.config import Settings
from src.mqtt_client import MqttClient
from src.shark_auth import TOKEN_FILENAME, SharkAuth
from src.shark_device import SharkVacuum

from .conftest import make_skegox_device
from .ur2850_fixtures import make_ur2850

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = Path(__file__).resolve().parent / "golden" / "discovery.json"

# Every env var the app reads, with its default. Never rename or remove one,
# and never change a default (AGENTS.md: "Config is env vars only").
# None = required. Additions are fine: add them here with a default that
# keeps today's behavior.
ENV_DEFAULTS = {
    "shark_username": None,
    "shark_password": None,
    "shark_region": "us",
    "mqtt_host": None,
    "mqtt_port": 1883,
    "mqtt_username": None,
    "mqtt_password": None,
    "mqtt_prefix": "shark2mqtt",
    "shark_household_id": None,
    "poll_interval": 300,
    "poll_interval_active": 20,
    "pause_operating_mode": 1,
    "browser_login": True,
    "token_dir": "/data",
    "log_level": "INFO",
    "map_image": True,
    "map_show_scan": False,
    "ayla_merge": False,
    "mop_robots": "",
    "no_mop_robots": "",
    "auth_once": False,
    "offline": False,
}
REQUIRED = {k for k, v in ENV_DEFAULTS.items() if v is None and k in (
    "shark_username", "shark_password", "mqtt_host",
)}

# The env vars the add-on maps today. Each must stay a Settings field.
ADDON_ENV_VARS = {
    "SHARK_USERNAME", "SHARK_PASSWORD", "SHARK_REGION", "SHARK_HOUSEHOLD_ID",
    "MQTT_HOST", "MQTT_PORT", "MQTT_USERNAME", "MQTT_PASSWORD",
    "POLL_INTERVAL", "POLL_INTERVAL_ACTIVE", "LOG_LEVEL", "AYLA_MERGE",
    "MAP_IMAGE", "MAP_SHOW_SCAN", "TOKEN_DIR",
}


def _settings(**env) -> Settings:
    base = {"shark_username": "u@example.com", "shark_password": "pw", "mqtt_host": "broker"}
    base.update(env)
    return Settings(_env_file=None, **base)


class TestEnvVars:
    def test_every_contract_field_exists_with_its_default(self, monkeypatch):
        for name in ENV_DEFAULTS:
            monkeypatch.delenv(name.upper(), raising=False)
        s = _settings()
        fields = Settings.model_fields
        for name, default in ENV_DEFAULTS.items():
            assert name in fields, f"env var {name.upper()} was removed or renamed"
            if name in REQUIRED:
                assert fields[name].is_required(), f"{name.upper()} must stay required"
            else:
                assert getattr(s, name) == default, f"default of {name.upper()} changed"

    def test_new_settings_are_optional(self):
        """A setting added after the contract was pinned needs a default."""
        for name, field in Settings.model_fields.items():
            if name not in ENV_DEFAULTS:
                assert not field.is_required(), (
                    f"new setting {name.upper()} has no default; add-on users can't set it"
                )

    def test_addon_env_vars_are_read(self, monkeypatch):
        for var in ADDON_ENV_VARS:
            assert var.lower() in Settings.model_fields, f"{var} is mapped by the add-on"
        monkeypatch.setenv("TOKEN_DIR", "/data")
        monkeypatch.setenv("POLL_INTERVAL", "123")
        monkeypatch.setenv("AYLA_MERGE", "true")
        s = Settings(_env_file=None, shark_username="u", shark_password="p", mqtt_host="h")
        assert (s.token_dir, s.poll_interval, s.ayla_merge) == ("/data", 123, True)


class TestTokenFile:
    def test_token_file_name_and_location(self, tmp_path):
        assert TOKEN_FILENAME == "shark2mqtt_tokens.json"
        auth = SharkAuth(_settings(token_dir=str(tmp_path)))
        assert auth._token_path == tmp_path / "shark2mqtt_tokens.json"

    def test_existing_token_file_still_loads(self, tmp_path):
        (tmp_path / "shark2mqtt_tokens.json").write_text(json.dumps({
            "auth0_refresh_token": "r", "auth0_id_token": "i",
            "ayla_access_token": "a", "ayla_refresh_token": "ar",
            "ayla_token_expiry": "2030-01-01T00:00:00+00:00",
            "saved_at": "2026-01-01T00:00:00+00:00",
        }))
        auth = SharkAuth(_settings(token_dir=str(tmp_path)))
        tokens = auth._load_tokens()
        assert tokens is not None and tokens.auth0_refresh_token == "r"


class TestImageLayout:
    """The add-on replaces our ENTRYPOINT and relies on the image layout."""

    def test_dockerfile(self):
        df = (ROOT / "Dockerfile").read_text()
        base = re.search(r"^FROM\s+(\S+)", df, re.M).group(1)
        assert re.search(r"(bookworm|bullseye|trixie|debian)", base), "Debian base with apt-get"
        assert re.search(r"^WORKDIR /app\s*$", df, re.M)
        assert re.search(r"\bxvfb\b", df), "Xvfb must be on PATH"
        assert (ROOT / "src" / "main.py").exists() and (ROOT / "src" / "__init__.py").exists()

    def test_chromium_runs_as_root(self):
        """The add-on runs as root, where Chromium needs --no-sandbox."""
        from src.shark_auth import chromium_launch_kwargs

        root = chromium_launch_kwargs(False, "/x/chrome", sandbox=False)
        assert "--no-sandbox" in root["args"] and root["chromium_sandbox"] is False
        # tests/test_sandbox.py checks that root never tries the sandbox.

    def test_publish_workflow_tags_and_platforms(self):
        wf = (ROOT / ".github" / "workflows" / "docker-publish.yml").read_text()
        assert "v*.*.*" in wf, "releases are vX.Y.Z tags"
        assert "type=semver,pattern={{version}}" in wf, "image tag X.Y.Z (no v)"
        assert "type=semver,pattern={{major}}.{{minor}}" in wf
        assert "type=semver,pattern={{major}}" in wf
        assert "value=latest" in wf
        assert "linux/amd64,linux/arm64" in wf, "release images stay multi-arch"


# --- MQTT topics and discovery (golden snapshot) ---------------------------


def _all_devices() -> list[SharkVacuum]:
    """A vacuum-only robot with rooms, and a UR2850 (vacuum + mop)."""
    raw = make_skegox_device(dsn="DSN_BASIC", name="Rodimus")
    raw["shadow"]["properties"]["reported"]["Robot_Room_List"] = {
        "value": "FLOOR1:Kitchen:Living Room:Den",
    }
    return [SharkVacuum.from_skegox(raw), make_ur2850("docked_idle")]


async def _snapshot() -> dict:
    client = MqttClient(_settings())
    calls: list[tuple[str, object, bool]] = []

    async def capture(topic, payload, retain=False):
        calls.append((topic, payload, retain))

    client._publish = AsyncMock(side_effect=capture)
    for device in _all_devices():
        await client.publish_discovery(device)
        await client.publish_state(device, prev_error={})
        await client.publish_map(device, "<svg/>")
    await client.publish_status({"state": "online"})
    await client.publish_unavailable(_all_devices())

    discovery = {}
    topics = set()
    for topic, payload, retain in calls:
        if topic.startswith("homeassistant/"):
            discovery[topic] = {"payload": payload, "retain": retain}
        else:
            topics.add((topic, retain))
    return {
        "discovery": discovery,
        "state_topics": sorted([t, r] for t, r in topics),
    }


def _norm(obj):
    return json.loads(json.dumps(obj, sort_keys=True))


@pytest.mark.asyncio
async def test_discovery_snapshot():
    snap = _norm(await _snapshot())
    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN.parent.mkdir(exist_ok=True)
        GOLDEN.write_text(json.dumps(snap, indent=2, sort_keys=True) + "\n")
    golden = json.loads(GOLDEN.read_text())
    assert snap == golden, "discovery/topics changed; see this file's docstring"


@pytest.mark.asyncio
async def test_existing_topics_and_unique_ids_never_disappear():
    """Stricter than the snapshot: even a regenerated golden must keep these."""
    snap = await _snapshot()
    golden = json.loads(GOLDEN.read_text())
    have_ids = {v["payload"].get("unique_id") for v in snap["discovery"].values()
                if isinstance(v["payload"], dict)}
    want_ids = {v["payload"].get("unique_id") for v in golden["discovery"].values()
                if isinstance(v["payload"], dict)}
    assert want_ids <= have_ids, f"unique_ids removed: {want_ids - have_ids}"
    have_topics = {t for t, _ in snap["state_topics"]}
    assert {t for t, _ in golden["state_topics"]} <= have_topics
    for key in ("command_topic", "state_topic", "availability_topic", "json_attributes_topic"):
        want = _topic_values(golden, key)
        have = _topic_values(snap, key)
        assert want <= have, f"{key} values removed: {want - have}"


def _topic_values(snap: dict, key: str) -> set[str]:
    """Topic values for key; availability_topic also counts the list form."""
    out = set()
    for v in snap["discovery"].values():
        p = v["payload"]
        if not isinstance(p, dict):
            continue
        if p.get(key):
            out.add(p[key])
        if key == "availability_topic":
            out.update(a["topic"] for a in p.get("availability", []) if "topic" in a)
    return out


# --- Entry point: the add-on runs `python -m src.main` with env vars only -------


class TestEntryPoint:
    def _run_main(self, monkeypatch, argv, env):
        from unittest.mock import MagicMock

        from src import main as main_mod

        seen = {}

        def fake_run(config):
            seen["config"] = config
            return "coro"

        for k in list(os.environ):
            if k.lower() in Settings.model_fields:
                monkeypatch.delenv(k)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(main_mod, "run", fake_run)
        ran = MagicMock()
        monkeypatch.setattr(main_mod.asyncio, "run", ran)
        monkeypatch.setattr(main_mod.logging, "basicConfig", MagicMock())
        monkeypatch.setattr("sys.argv", ["src.main", *argv])
        main_mod.main()
        ran.assert_called_once_with("coro")
        return seen["config"], main_mod.logging.basicConfig

    ADDON_ENV = {
        "SHARK_USERNAME": "u@example.com", "SHARK_PASSWORD": "pw",
        "MQTT_HOST": "core-mosquitto", "MQTT_PORT": "1884", "TOKEN_DIR": "/data",
        "POLL_INTERVAL": "120", "LOG_LEVEL": "debug", "AYLA_MERGE": "true",
    }

    def test_main_reads_the_addon_env(self, monkeypatch):
        config, basic = self._run_main(monkeypatch, [], self.ADDON_ENV)
        assert (config.mqtt_host, config.mqtt_port, config.token_dir) == (
            "core-mosquitto", 1884, "/data")
        assert (config.poll_interval, config.ayla_merge, config.auth_once) == (120, True, False)
        import logging

        assert basic.call_args.kwargs["level"] == logging.DEBUG

    def test_auth_once_flag(self, monkeypatch):
        config, _ = self._run_main(monkeypatch, ["--auth-once"], self.ADDON_ENV)
        assert config.auth_once is True

    def test_unknown_log_level_falls_back_to_info(self, monkeypatch):
        import logging

        _, basic = self._run_main(monkeypatch, [], {**self.ADDON_ENV, "LOG_LEVEL": "chatty"})
        assert basic.call_args.kwargs["level"] == logging.INFO


class TestTokenFileFormat:
    """Manual-login users and the add-on's /data hold this file across
    versions: what we write must stay readable by older releases."""

    KEYS = {
        "auth0_refresh_token", "auth0_id_token", "auth0_access_token",
        "ayla_access_token", "ayla_refresh_token", "ayla_token_expiry", "saved_at",
    }

    def test_written_token_file_keeps_its_keys(self, tmp_path):
        from datetime import datetime, timezone

        auth = SharkAuth(_settings(token_dir=str(tmp_path)))
        auth.update_ayla_tokens("a", "r", datetime(2030, 1, 1, tzinfo=timezone.utc))
        data = json.loads((tmp_path / TOKEN_FILENAME).read_text())
        assert set(data) == self.KEYS
        # Circuit-breaker state lives in its own file, never in this one.
        assert not any("backoff" in k or "launch" in k for k in data)
