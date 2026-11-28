"""Tests for the status_light module."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from aiomqtt import Client, MqttError
from cattrs import BaseValidationError
from pytest_mock import MockerFixture

from souzu.config import SERIALIZER, Config, PrinterConfig, StatusLightConfig
from souzu.config_admin import ConfigUpdateError, prepare_update
from souzu.status_light import LightState, LightStatus, StatusLights


def test_from_config_maps_only_printers_with_light_ids() -> None:
    config = Config(
        printers={
            "SERIAL1": PrinterConfig(access_code="a", status_light_id=3),
            "SERIAL2": PrinterConfig(access_code="b"),
        },
        status_light=StatusLightConfig(host="192.168.1.50"),
    )
    lights = StatusLights.from_config(config)

    lights.update("SERIAL1", LightStatus.PRINTING)
    lights.update("SERIAL2", LightStatus.PRINTING)

    assert lights.state_for("SERIAL1") == LightState(LightStatus.PRINTING)
    assert lights.state_for("SERIAL2") is None


def test_update_changes_only_given_fields() -> None:
    lights = StatusLights(None, {"SERIAL1": 1})

    lights.update("SERIAL1", LightStatus.PRINTING)
    lights.update("SERIAL1", claimed=True)
    assert lights.state_for("SERIAL1") == LightState(LightStatus.PRINTING, claimed=True)

    lights.update("SERIAL1", LightStatus.PAUSED)
    assert lights.state_for("SERIAL1") == LightState(LightStatus.PAUSED, claimed=True)


@pytest.mark.parametrize("light_id", [0, 10, -1])
def test_config_rejects_light_id_out_of_range(light_id: int) -> None:
    with pytest.raises(BaseValidationError):
        SERIALIZER.structure(
            {
                "printers": {
                    "SERIAL1": {"access_code": "a", "status_light_id": light_id}
                }
            },
            Config,
        )


def test_config_admin_rejects_light_id_out_of_range() -> None:
    text = (
        '{"printers": {"SERIAL1": {"access_code": "a", "status_light_id": 12}}, '
        '"status_light": {"host": "192.168.1.50"}}'
    )
    with pytest.raises(ConfigUpdateError, match="status_light_id"):
        prepare_update(text, {})


def test_config_round_trip() -> None:
    config_dict = {
        "printers": {"SERIAL1": {"access_code": "a", "status_light_id": 9}},
        "status_light": {"host": "192.168.1.50", "port": 1884},
    }
    config = SERIALIZER.structure(config_dict, Config)

    assert config.printers["SERIAL1"].status_light_id == 9
    assert config.status_light == StatusLightConfig(host="192.168.1.50", port=1884)
    restored = SERIALIZER.structure(SERIALIZER.unstructure(config), Config)
    assert restored == config


@pytest.mark.asyncio
async def test_publish_loop_sends_status_before_claim_and_wakes_on_update() -> None:
    lights = StatusLights(None, {"SERIAL1": 2, "SERIAL2": 5})
    lights.update("SERIAL1", LightStatus.PRINTING, claimed=True)
    client = MagicMock(spec=Client)
    client.publish = AsyncMock()

    task = asyncio.create_task(lights._publish_loop(client))
    try:
        await asyncio.sleep(0)
        assert client.publish.call_args_list == [
            call("printer/2/print_status", "printing"),
            call("printer/2/claim_status", "claimed"),
        ]

        client.publish.reset_mock()
        lights.update("SERIAL2", LightStatus.DONE)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert client.publish.call_args_list == [
            call("printer/2/print_status", "printing"),
            call("printer/2/claim_status", "claimed"),
            call("printer/5/print_status", "done"),
            call("printer/5/claim_status", "unclaimed"),
        ]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_publish_loop_resends_after_interval(mocker: MockerFixture) -> None:
    mocker.patch("souzu.status_light.RESEND_INTERVAL", timedelta(seconds=0.01))
    lights = StatusLights(None, {"SERIAL1": 2})
    lights.update("SERIAL1", LightStatus.PRINTING)
    client = MagicMock(spec=Client)
    client.publish = AsyncMock()

    task = asyncio.create_task(lights._publish_loop(client))
    try:
        await asyncio.sleep(0.05)
        assert client.publish.call_count >= 4
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_run_does_nothing_without_config(mocker: MockerFixture) -> None:
    mock_client_cls = mocker.patch("souzu.status_light.Client")

    await StatusLights(None, {"SERIAL1": 2}).run()

    mock_client_cls.assert_not_called()


@pytest.mark.asyncio
async def test_run_reconnects_after_mqtt_error(mocker: MockerFixture) -> None:
    mock_client_cls = mocker.patch("souzu.status_light.Client")
    mock_client_cls.return_value.__aenter__.side_effect = MqttError("refused")
    mock_sleep = mocker.patch(
        "souzu.status_light.sleep",
        AsyncMock(side_effect=[None, asyncio.CancelledError()]),
    )
    lights = StatusLights(StatusLightConfig(host="192.168.1.50"), {})

    with pytest.raises(asyncio.CancelledError):
        await lights.run()

    assert mock_client_cls.call_count == 2
    mock_client_cls.assert_called_with(hostname="192.168.1.50", port=1883)
    assert mock_sleep.await_count == 2
