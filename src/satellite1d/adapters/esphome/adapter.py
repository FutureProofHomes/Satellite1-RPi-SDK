"""Offer the Satellite1 hardware to Home Assistant as an ESPHome device.

It has the same entities as the MQTT adapter and needs no broker.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from importlib.metadata import version
from typing import TypeVar

from aioesphomeapi.api_pb2 import LightCommandRequest  # type: ignore[attr-defined]

from satellite1d.config import EsphomeConfig
from satellite1d.contracts.audio import LineOutJackReader
from satellite1d.contracts.environment import EnvironmentReader, EnvironmentReadings
from satellite1d.contracts.events import (
    ButtonPressed,
    DaemonEvent,
    EventSubscriber,
    LedBackgroundFrameChanged,
    LineOutJackChanged,
    MicMuteChanged,
)
from satellite1d.contracts.leds import LedBackgroundController, LedColor, LedFrame
from satellite1d.contracts.microphones import MicrophoneController
from satellite1d.contracts.power import PowerContractReader
from satellite1d.contracts.xmos import XmosFirmwareReader
from satellite1d.services.device_info import DeviceInfo

from .discovery import Discovery, local_ip_address
from .entities import (
    BinarySensorEntity,
    ButtonEventEntity,
    Entity,
    LightEntity,
    SensorEntity,
    TextSensorEntity,
    apply_light_command,
)
from .identity import load_encryption_key, resolve_mac_address
from .server import EsphomeDeviceInfo, EsphomeServer

log = logging.getLogger(__name__)

_T = TypeVar("_T")


class EsphomeAdapter:
    """Run the ESPHome server and keep its entities up to date."""

    def __init__(
        self,
        environment: EnvironmentReader,
        power: PowerContractReader,
        xmos_firmware: XmosFirmwareReader,
        microphone: MicrophoneController,
        line_out: LineOutJackReader,
        led_ring: LedBackgroundController | None,
        events: EventSubscriber,
        config: EsphomeConfig,
        *,
        device_info: DeviceInfo,
        update_system_color: bool = True,
    ) -> None:
        self._environment = environment
        self._power = power
        self._xmos_firmware = xmos_firmware
        self._microphone = microphone
        self._line_out = line_out
        self._led_ring = led_ring
        self._events = events
        self._config = config
        self._device_info = device_info
        self._update_system_color = update_system_color

        self._temperature = SensorEntity(
            0, "temperature", "Temperature", "°C", "temperature"
        )
        self._humidity = SensorEntity(1, "humidity", "Humidity", "%", "humidity")
        self._illuminance = SensorEntity(
            2, "illuminance", "Illuminance", "lx", "illuminance"
        )
        self._power_contract = TextSensorEntity(
            3, "power_contract", "Power Delivery Contract"
        )
        self._firmware = TextSensorEntity(4, "xmos_firmware", "XMOS Firmware")
        self._jack = BinarySensorEntity(
            5, "line_out_connected", "Line-Out Connected", "connectivity"
        )
        self._mic_muted = BinarySensorEntity(6, "microphone_muted", "Microphone Muted")
        self._buttons = {
            name: ButtonEventEntity(key, f"{name}_button", label)
            for key, name, label in (
                (7, "volume_up", "Volume Up Button"),
                (8, "action", "Action Button"),
                (9, "volume_down", "Volume Down Button"),
            )
        }
        self._light = (
            LightEntity(10, "led_ring", "LED Ring", self._queue_light_command)
            if led_ring is not None
            else None
        )

        self._server: EsphomeServer | None = None
        self._discovery: Discovery | None = None
        self._subscriber: asyncio.Queue[DaemonEvent | None] | None = None
        self._light_commands: asyncio.Queue[LightCommandRequest] = asyncio.Queue(32)
        self._tasks: list[asyncio.Task[None]] = []
        self.port: int | None = None

    async def start(self) -> None:
        """
        Start the server and announce it.

        A problem with the identity, the key or the port is logged and leaves the
        rest of the daemon running; it never falls back to plaintext.
        """
        if self._server is not None:
            return
        try:
            mac_address = resolve_mac_address(self._config.mac_address)
            noise_psk = (
                load_encryption_key(self._config.encryption_key_file)
                if self._config.encryption
                else None
            )
            mac = mac_address.replace(":", "")
            name = self._config.name or f"satellite1-{mac}"
            server = EsphomeServer(
                EsphomeDeviceInfo(
                    name,
                    f"Satellite1 - {mac}",
                    mac_address,
                    self._device_info.software_version or "unknown",
                    version("aioesphomeapi"),
                ),
                self._entities(),
                noise_psk,
            )
            self.port = await server.start(self._config.host, self._config.port)
        except (OSError, ValueError):
            log.error("cannot start the ESPHome API", exc_info=True)
            return
        self._server = server
        self._subscriber = self._events.subscribe()
        self._tasks = [
            asyncio.create_task(self._forward_events(), name="satellite1d-esphome"),
            asyncio.create_task(
                self._refresh_periodically(), name="satellite1d-esphome-readings"
            ),
            asyncio.create_task(
                self._apply_light_commands(), name="satellite1d-esphome-light"
            ),
        ]
        if self._config.zeroconf:
            await self._announce(name, mac_address, noise_psk is not None)

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        if self._subscriber is not None:
            self._events.unsubscribe(self._subscriber)
            self._subscriber = None
        if self._discovery is not None:
            await self._discovery.stop()
            self._discovery = None
        if self._server is not None:
            await self._server.stop()
            self._server = None

    def _entities(self) -> list[Entity]:
        entities: list[Entity] = [
            self._temperature,
            self._humidity,
            self._illuminance,
            self._power_contract,
            self._firmware,
            self._jack,
            self._mic_muted,
            *self._buttons.values(),
        ]
        if self._light is not None:
            entities.append(self._light)
        return entities

    async def _announce(self, name: str, mac_address: str, encrypted: bool) -> None:
        assert self.port is not None
        address = (
            local_ip_address() if self._config.host == "0.0.0.0" else self._config.host
        )
        try:
            discovery = Discovery(name, self.port, mac_address, address, encrypted)
            await discovery.start()
        except Exception:
            log.warning("announcing the ESPHome API over mDNS failed", exc_info=True)
            return
        self._discovery = discovery

    def _send(self, entity: Entity) -> None:
        assert self._server is not None
        self._server.broadcast(entity.state_responses())

    async def _forward_events(self) -> None:
        assert self._subscriber is not None and self._server is not None
        while event := await self._subscriber.get():
            if isinstance(event, ButtonPressed):
                self._server.broadcast([self._buttons[event.name].press()])
            elif isinstance(event, MicMuteChanged):
                self._mic_muted.value = event.muted
                self._send(self._mic_muted)
            elif isinstance(event, LineOutJackChanged):
                self._jack.value = event.plugged_in
                self._send(self._jack)
            elif isinstance(event, LedBackgroundFrameChanged):
                self._refresh_light()

    async def _refresh_periodically(self) -> None:
        while True:
            await self._refresh_readings()
            await asyncio.sleep(self._config.publish_interval)

    async def _refresh_readings(self) -> None:
        readings = await _read(self._environment.get_readings, "environment sensors")
        if readings is None:
            readings = EnvironmentReadings(None, None, None)
        self._temperature.value = _finite(readings.temperature_c)
        self._humidity.value = _finite(readings.humidity_percent)
        self._illuminance.value = _finite(readings.illuminance_lux)
        contract = await _read(self._power.get_power_contract, "power contract")
        self._power_contract.value = (
            f"{contract.voltage:g}V @ {contract.current:g}A" if contract else None
        )
        self._firmware.value = await _read(
            self._xmos_firmware.get_xmos_firmware, "XMOS firmware"
        )
        self._jack.value = await _read(
            self._line_out.is_jack_plugged_in, "line-out connection"
        )
        self._mic_muted.value = await _read(
            self._microphone.get_microphone_mute, "microphone mute"
        )
        for entity in (
            self._temperature,
            self._humidity,
            self._illuminance,
            self._power_contract,
            self._firmware,
            self._jack,
            self._mic_muted,
        ):
            self._send(entity)
        self._refresh_light()

    def _refresh_light(self) -> None:
        light, led_ring = self._light, self._led_ring
        if light is None or led_ring is None:
            return
        light.on = led_ring.background_frame_is_set
        pixels = set(led_ring.background_frame.pixels)
        light.color = (
            LedColor(pixels.pop())
            if light.on and len(pixels) == 1
            else led_ring.system_color
        )
        self._send(light)

    def _queue_light_command(self, msg: LightCommandRequest) -> None:
        try:
            self._light_commands.put_nowait(msg)
        except asyncio.QueueFull:
            log.warning("dropping an LED ring command because the queue is full")

    async def _apply_light_commands(self) -> None:
        while True:
            msg = await self._light_commands.get()
            try:
                await self._apply_light_command(msg)
            except Exception:
                log.warning("applying the LED ring command failed", exc_info=True)
            self._refresh_light()

    async def _apply_light_command(self, msg: LightCommandRequest) -> None:
        light, led_ring = self._light, self._led_ring
        assert light is not None and led_ring is not None
        if msg.has_state and not msg.state:
            await led_ring.clear()
            return
        # A color or brightness alone does not switch a light on.
        if not msg.has_state and not led_ring.background_frame_is_set:
            return
        color = apply_light_command(light.color, msg)
        if self._update_system_color:
            await led_ring.set_system_color(color)
        await led_ring.set_background_frame(LedFrame.solid(color))


async def _read(reader: Callable[[], Awaitable[_T]], what: str) -> _T | None:
    try:
        return await reader()
    except Exception:
        log.warning("failed to read %s for ESPHome", what, exc_info=True)
        return None


def _finite(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None
