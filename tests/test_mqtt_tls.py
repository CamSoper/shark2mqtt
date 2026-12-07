"""SHK-21: MQTT over TLS, off unless asked for."""

from __future__ import annotations

import ssl
from unittest.mock import patch

import pytest

from src.config import Settings
from src.mqtt_client import MqttClient, mqtt_tls_context


def settings(**kw) -> Settings:
    base = dict(shark_username="u", shark_password="p", mqtt_host="h")
    base.update(kw)
    return Settings(_env_file=None, **base)


def test_plain_mqtt_by_default():
    assert mqtt_tls_context(settings()) is None
    # MQTT_TLS_INSECURE alone doesn't turn TLS on.
    assert mqtt_tls_context(settings(mqtt_tls_insecure=True)) is None


def test_tls_verifies_by_default():
    ctx = mqtt_tls_context(settings(mqtt_tls=True))
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_insecure_skips_checks():
    ctx = mqtt_tls_context(settings(mqtt_tls=True, mqtt_tls_insecure=True))
    assert ctx.verify_mode == ssl.CERT_NONE and not ctx.check_hostname


def test_ca_cert_turns_tls_on(tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("x")
    with patch("ssl.create_default_context") as make:
        mqtt_tls_context(settings(mqtt_ca_cert=str(ca)))
    make.assert_called_once_with(cafile=str(ca))


def test_missing_ca_cert_is_a_clear_config_error(tmp_path):
    with pytest.raises(ValueError, match="MQTT_CA_CERT file not found"):
        settings(mqtt_ca_cert=str(tmp_path / "nope.pem"))


@pytest.mark.asyncio
@pytest.mark.parametrize("kw,tls,insecure", [
    ({}, False, None),
    ({"mqtt_tls": True}, True, None),
    ({"mqtt_tls": True, "mqtt_tls_insecure": True}, True, True),
])
async def test_client_gets_the_context(kw, tls, insecure):
    client = MqttClient(settings(**kw))
    with patch("src.mqtt_client.aiomqtt.Client") as cls:
        cls.return_value.__aenter__.side_effect = RuntimeError("stop")
        with pytest.raises(RuntimeError):
            await client.__aenter__()
    kwargs = cls.call_args.kwargs
    assert (kwargs["tls_context"] is not None) == tls
    assert kwargs["tls_insecure"] is insecure
