"""MQTT failure handling: bad messages, reconnects, honest error messages."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiomqtt
import pytest
from aiomqtt.exceptions import MqttCodeError, MqttConnectError

from src import main as main_mod
from src.main import AylaPrefetch, _is_mqtt_auth_failure, _run_connected, poll_loop
from src.mqtt_client import MqttClient


class FakeMessages:
    def __init__(self, messages, then_raise=None):
        self._messages = list(messages)
        self._then_raise = then_raise

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._messages:
            return self._messages.pop(0)
        if self._then_raise:
            raise self._then_raise
        raise StopAsyncIteration


def msg(topic: str, payload):
    return SimpleNamespace(topic=SimpleNamespace(value=topic), payload=payload)


# --- SHK-5 ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_bad_payloads_do_not_stop_the_listener(mock_config, caplog):
    client = MqttClient(mock_config)
    handler = AsyncMock()
    fake = AsyncMock()
    fake.messages = FakeMessages([
        msg("shark2mqtt/DSN1/command", b"\xff\xfe\x00start"),      # not UTF-8
        msg("shark2mqtt/DSN1/clean_room", b"{not json"),            # bad JSON
        msg("shark2mqtt/DSN1/send_command", b"\x80\x81"),
        msg("shark2mqtt/DSN1/command", b"start"),                   # still handled
    ])
    client._client = fake
    with caplog.at_level(logging.ERROR):
        await client.command_listener(handler, {"DSN1": object()})
    # The last, good command got through.
    assert handler.send_command.await_args_list[-1].args == ("DSN1", "start")


@pytest.mark.asyncio
async def test_broker_drop_ends_listener_with_mqtt_error(mock_config):
    client = MqttClient(mock_config)
    fake = AsyncMock()
    fake.messages = FakeMessages([], then_raise=aiomqtt.MqttError("Disconnected"))
    client._client = fake
    with pytest.raises(aiomqtt.MqttError):
        await client.command_listener(AsyncMock(), {})


# --- SHK-6: credentials hint only for a refused CONNECT -------------------


def test_not_connected_is_not_an_auth_failure():
    # paho MQTT_ERR_NO_CONN == 4, same number as CONNACK "bad credentials"
    assert not _is_mqtt_auth_failure(MqttCodeError(4, "Could not publish message"))
    assert not _is_mqtt_auth_failure(aiomqtt.MqttError("Disconnected"))


def test_refused_connect_is_an_auth_failure():
    assert _is_mqtt_auth_failure(MqttConnectError(5))
    assert _is_mqtt_auth_failure(MqttConnectError(4))
    assert not _is_mqtt_auth_failure(MqttConnectError(3))  # server unavailable


@pytest.mark.asyncio
async def test_poll_loop_lets_mqtt_errors_through(
    mock_api, mock_ayla_api, mock_mqtt, mock_auth, mock_config, command_event,
):
    mock_api.get_all_devices.return_value = []
    mock_mqtt.publish_status.side_effect = aiomqtt.MqttError("gone")
    from src.exc import SharkAuthError
    mock_auth.ensure_authenticated.side_effect = SharkAuthError("nope")
    with pytest.raises(aiomqtt.MqttError):
        await asyncio.wait_for(poll_loop(
            mock_api, mock_ayla_api, mock_mqtt, mock_auth, mock_config,
            {}, {}, {}, command_event,
        ), timeout=2)


class FakeMqtt:
    """Stands in for MqttClient: fails to connect `fail` times, then works."""

    def __init__(self, fail: int, drop_after_connect: bool = False):
        self.fail = fail
        self.connects = 0
        self.drop = drop_after_connect
        self.publish_status = AsyncMock()

    async def __aenter__(self):
        self.connects += 1
        if self.connects <= self.fail:
            raise aiomqtt.MqttError("[Errno 111] Connection refused")
        return self

    async def __aexit__(self, *a):
        return None

    async def command_listener(self, router, devices, event):
        if self.drop and self.connects == self.fail + 1:
            raise aiomqtt.MqttError("Disconnected during message iteration")
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_reconnects_until_broker_is_back(monkeypatch, mock_config):
    monkeypatch.setattr(main_mod, "MQTT_RECONNECT_MIN_SECONDS", 0.01)
    stop = asyncio.Event()
    polled = []

    async def fake_poll(*args, **kwargs):
        polled.append(kwargs.get("ayla_prefetch"))
        stop.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(main_mod, "poll_loop", fake_poll)
    mqtt = FakeMqtt(fail=3)
    await asyncio.wait_for(_run_connected(
        mock_config, mqtt, AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock(),
        {}, AylaPrefetch({}, {}), stop,
    ), timeout=5)
    assert mqtt.connects == 4
    assert len(polled) == 1


@pytest.mark.asyncio
async def test_reconnects_after_a_drop_and_keeps_prefetch(monkeypatch, mock_config):
    monkeypatch.setattr(main_mod, "MQTT_RECONNECT_MIN_SECONDS", 0.01)
    stop = asyncio.Event()
    prefetches = []

    async def fake_poll(*args, **kwargs):
        prefetches.append(kwargs["ayla_prefetch"])
        if len(prefetches) == 2:
            stop.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(main_mod, "poll_loop", fake_poll)
    mqtt = FakeMqtt(fail=0, drop_after_connect=True)
    prefetch = AylaPrefetch({}, {})
    await asyncio.wait_for(_run_connected(
        mock_config, mqtt, AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock(),
        {}, prefetch, stop,
    ), timeout=5)
    assert mqtt.connects == 2
    assert prefetches == [prefetch, prefetch]


@pytest.mark.asyncio
async def test_auth_failure_at_startup_does_not_exit(
    mock_api, mock_ayla_api, mock_mqtt, mock_auth, mock_config, command_event,
):
    """SHK-1: an auth failure is published and retried, not a crash."""
    from src.exc import SharkAuthError

    mock_auth.ensure_authenticated.side_effect = SharkAuthError("Auth0 down")
    prefetch = AylaPrefetch({}, {})
    task = asyncio.create_task(poll_loop(
        mock_api, mock_ayla_api, mock_mqtt, mock_auth, mock_config,
        {}, prefetch.room_data, prefetch.mard, command_event, ayla_prefetch=prefetch,
    ))
    await asyncio.sleep(0.1)
    assert not task.done()
    task.cancel()
    states = [c.args[0]["state"] for c in mock_mqtt.publish_status.await_args_list]
    assert "auth_error" in states
    # No Ayla calls while Shark auth is failing.
    mock_ayla_api.get_devices.assert_not_awaited()
    assert not prefetch.done


@pytest.mark.asyncio
async def test_ayla_prefetch_runs_once(mock_ayla_api):
    prefetch = AylaPrefetch({}, {})
    await prefetch.ensure(mock_ayla_api)
    await prefetch.ensure(mock_ayla_api)
    assert mock_ayla_api.get_devices.await_count == 1


@pytest.mark.asyncio
async def test_backoff_grows_when_broker_drops_right_after_connect(monkeypatch, mock_config):
    """Review finding: accept-then-drop must not reconnect every 2 s forever."""
    monkeypatch.setattr(main_mod, "MQTT_RECONNECT_MIN_SECONDS", 0.01)
    delays = []
    monkeypatch.setattr(main_mod, "_log_mqtt_error", lambda c, e, d: delays.append(d))
    stop = asyncio.Event()

    class Flappy(FakeMqtt):
        async def command_listener(self, router, devices, event):
            if self.connects >= 5:
                stop.set()
                await asyncio.Event().wait()
            raise aiomqtt.MqttError("Disconnected")

    async def fake_poll(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(main_mod, "poll_loop", fake_poll)
    await asyncio.wait_for(_run_connected(
        mock_config, Flappy(fail=0), AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock(),
        {}, AylaPrefetch({}, {}), stop,
    ), timeout=5)
    assert delays == sorted(delays) and delays[-1] > delays[0]


@pytest.mark.asyncio
async def test_failed_prefetch_is_retried_a_few_times(mock_ayla_api):
    mock_ayla_api.get_devices.side_effect = RuntimeError("Ayla blip")
    prefetch = AylaPrefetch({}, {})
    for _ in range(5):
        await prefetch.ensure(mock_ayla_api)
    assert mock_ayla_api.get_devices.await_count == main_mod.AYLA_PREFETCH_ATTEMPTS
