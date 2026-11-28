"""Publish printer status to a Kwartzlab 3D printer status light controller.

The controller runs its own MQTT broker. It accepts plain-text messages on
``printer/<id>/print_status`` and ``printer/<id>/claim_status``. It keeps no
state across reboots, so we send the full state again at an interval and after
each reconnect.
"""

import logging
from asyncio import Event, sleep, timeout
from contextlib import suppress
from datetime import timedelta
from enum import Enum

from aiomqtt import Client, MqttError
from attrs import evolve, frozen

from souzu.config import Config, StatusLightConfig

RECONNECT_DELAY = timedelta(seconds=30)
RESEND_INTERVAL = timedelta(seconds=60)


class LightStatus(Enum):
    PRINTING = "printing"
    PAUSED = "paused"
    ERROR = "error"
    DONE = "done"
    CANCELLED = "cancelled"


@frozen
class LightState:
    status: LightStatus = LightStatus.DONE
    claimed: bool = False


class StatusLights:
    """Desired light state for each printer, and the task that publishes it."""

    def __init__(
        self,
        config: StatusLightConfig | None,
        light_ids: dict[str, int],
    ) -> None:
        self._config = config
        self._light_ids = light_ids
        self._states: dict[int, LightState] = {}
        self._changed = Event()

    @classmethod
    def from_config(cls, config: Config) -> "StatusLights":
        return cls(
            config.status_light,
            {
                device_id: printer.status_light_id
                for device_id, printer in config.printers.items()
                if printer.status_light_id is not None
            },
        )

    def update(
        self,
        device_id: str,
        status: LightStatus | None = None,
        *,
        claimed: bool | None = None,
    ) -> None:
        """Change the desired state of a printer's light.

        Does nothing for printers that have no light ID.
        """
        light_id = self._light_ids.get(device_id)
        if light_id is None:
            return
        state = self._states.get(light_id, LightState())
        if status is not None:
            state = evolve(state, status=status)
        if claimed is not None:
            state = evolve(state, claimed=claimed)
        self._states[light_id] = state
        self._changed.set()

    def state_for(self, device_id: str) -> LightState | None:
        light_id = self._light_ids.get(device_id)
        if light_id is None:
            return None
        return self._states.get(light_id)

    async def run(self) -> None:
        """Connect to the controller and publish until cancelled."""
        if self._config is None:
            return
        while True:
            try:
                async with Client(
                    hostname=self._config.host,
                    port=self._config.port,
                ) as client:
                    logging.info(
                        f"Connected to status light controller at {self._config.host}"
                    )
                    await self._publish_loop(client)
            except MqttError as e:
                logging.warning(f"Status light controller connection failed: {e}")
            except Exception:
                logging.exception("Unexpected error in status light publisher")
            await sleep(RECONNECT_DELAY.total_seconds())

    async def _publish_loop(self, client: Client) -> None:
        while True:
            # Clear before we publish, so that an update made while we publish
            # causes one more pass.
            self._changed.clear()
            for light_id, state in list(self._states.items()):
                # The controller clears the claim when it gets a terminal
                # status, so the status must go first.
                await client.publish(
                    f"printer/{light_id}/print_status", state.status.value
                )
                await client.publish(
                    f"printer/{light_id}/claim_status",
                    "claimed" if state.claimed else "unclaimed",
                )
            with suppress(TimeoutError):
                async with timeout(RESEND_INTERVAL.total_seconds()):
                    await self._changed.wait()
