"""Configuration via environment variables, .env, and Docker secrets."""

from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Application settings loaded from environment variables and secret files."""

    # Shark account
    shark_username: str
    shark_password: str
    shark_region: str = Field(default="us", pattern=r"^(us|eu|apac)$")

    # MQTT broker
    mqtt_host: str
    mqtt_port: int = 1883
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    mqtt_prefix: str = "shark2mqtt"
    # TLS to the broker (SHK-21). Off by default, as before. Setting a CA
    # file turns it on too. MQTT_TLS_INSECURE skips certificate checks
    # (self-signed brokers); it means nothing without TLS.
    mqtt_tls: bool = False
    mqtt_ca_cert: str | None = None
    mqtt_tls_insecure: bool = False

    # SharkNinja cloud (skegox)
    shark_household_id: str | None = None

    # Polling
    poll_interval: int = 300
    poll_interval_active: int = 20

    # Operating_Mode value sent for HA's pause command. 1 (PAUSE) is what
    # most models expect. Some models ignore 1 and report 0 while paused
    # from the Shark app, so this lets those users try 0.
    pause_operating_mode: int = Field(default=1, ge=0, le=1)

    # When false, never launch the automated Chromium login. An expired or
    # missing token then fails with a clear "log in again" error instead,
    # for setups where tokens come from a manual login.
    browser_login: bool = True

    # Token persistence
    token_dir: str = "/data"

    # Logging
    log_level: str = "INFO"

    # Floor plan image entity (rendered from the robot's MARD room file)
    map_image: bool = True
    map_show_scan: bool = False

    # Also publish Ayla-only robots on accounts where skegox has others
    # (half-migrated accounts, issue #46). Off by default.
    ayla_merge: bool = False

    # Mop capability overrides, comma-separated robot names or DSNs
    # (case-insensitive). Auto-detection reads shadow fields that some
    # vacuum-only models report too, so these force it either way.
    mop_robots: str = ""
    no_mop_robots: str = ""

    # Operation modes
    auth_once: bool = False
    # Accepted but does nothing (kept so existing configs that set
    # OFFLINE keep starting).
    offline: bool = False

    @field_validator("mqtt_ca_cert")
    @classmethod
    def _ca_cert_exists(cls, v: str | None) -> str | None:
        if v and not Path(v).is_file():
            raise ValueError(f"MQTT_CA_CERT file not found: {v}")
        return v or None

    model_config = {
        "env_file": ".env",
        "env_prefix": "",
        "case_sensitive": False,
        "secrets_dir": "/run/secrets" if Path("/run/secrets").is_dir() else None,
    }
