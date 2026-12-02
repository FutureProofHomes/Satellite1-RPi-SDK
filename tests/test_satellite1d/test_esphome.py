import asyncio

import pytest
from aioesphomeapi import APIClient, LightState

from satellite1d.adapters.esphome import EsphomeAdapter
from satellite1d.adapters.esphome.identity import resolve_mac_address
from satellite1d.config import EsphomeConfig
from satellite1d.contracts.environment import EnvironmentReadings
from satellite1d.contracts.events import (
    ButtonPressed,
    LedBackgroundFrameChanged,
    MicMuteChanged,
)
from satellite1d.contracts.leds import LedColor, LedFrame
from satellite1d.contracts.power import PowerContract
from satellite1d.events import EventHub
from satellite1d.services.device_info import DeviceInfo


class Hardware:
    async def get_readings(self):
        return EnvironmentReadings(21.5, 40.0, None)

    async def get_power_contract(self):
        return PowerContract(9.0, 3.0)

    async def get_xmos_firmware(self):
        return "1.2.3"

    async def get_microphone_mute(self):
        return False

    async def is_jack_plugged_in(self):
        return True


class LedRing:
    def __init__(self, events) -> None:
        self.events = events
        self.system_color = LedColor((0, 0, 255))
        self.background_frame = LedFrame.clear()
        self.background_frame_is_set = False

    async def set_system_color(self, color) -> None:
        self.system_color = color

    async def set_background_frame(self, frame) -> None:
        self.background_frame = frame
        self.background_frame_is_set = True
        self.events.publish(LedBackgroundFrameChanged())

    async def clear(self) -> None:
        self.background_frame = LedFrame.clear()
        self.background_frame_is_set = False
        self.events.publish(LedBackgroundFrameChanged())


CONFIG = EsphomeConfig(
    enabled=True,
    host="127.0.0.1",
    port=0,
    mac_address="02:00:00:00:00:01",
    zeroconf=False,
    publish_interval=60.0,
)


def make_adapter(events, led_ring, config=CONFIG) -> EsphomeAdapter:
    hardware = Hardware()
    return EsphomeAdapter(
        hardware,
        hardware,
        hardware,
        hardware,
        hardware,
        led_ring,
        events,
        config,
        device_info=DeviceInfo("1.0", None),
    )


async def wait_for(condition) -> None:
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_client_sees_the_entities_and_controls_the_light(tmp_path, encrypted):
    async def run() -> None:
        events = EventHub()
        led_ring = LedRing(events)
        key_file = tmp_path / "key"
        adapter = make_adapter(
            events,
            led_ring,
            CONFIG.model_copy(
                update={"encryption": encrypted, "encryption_key_file": key_file}
            ),
        )
        await adapter.start()
        assert adapter.port is not None
        key = key_file.read_text().strip() if encrypted else None
        client = APIClient("127.0.0.1", adapter.port, "", noise_psk=key)
        await client.connect(login=True)
        try:
            info = await client.device_info()
            assert info.name == "satellite1-020000000001"
            entities, _ = await client.list_entities_services()
            keys = {entity.object_id: entity.key for entity in entities}
            assert list(keys) == [
                "temperature",
                "humidity",
                "illuminance",
                "power_contract",
                "xmos_firmware",
                "line_out_connected",
                "microphone_muted",
                "volume_up_button",
                "action_button",
                "volume_down_button",
                "led_ring",
            ]
            states: dict = {}
            client.subscribe_states(lambda state: states.__setitem__(state.key, state))

            def value(name, attribute="state"):
                return getattr(states.get(keys[name]), attribute, None)

            await wait_for(lambda: value("temperature") == 21.5)
            assert value("power_contract") == "9V @ 3A"
            assert value("illuminance", "missing_state")
            assert value("line_out_connected") is True

            events.publish(MicMuteChanged(True))
            events.publish(ButtonPressed("action"))
            await wait_for(lambda: value("microphone_muted") is True)
            await wait_for(lambda: value("action_button", "event_type") == "press")

            client.light_command(keys["led_ring"], state=True, rgb=(1.0, 0.0, 0.0))
            await wait_for(lambda: value("led_ring") is True)
            assert isinstance(states[keys["led_ring"]], LightState)
            assert set(led_ring.background_frame.pixels) == {(255, 0, 0)}

            client.light_command(keys["led_ring"], brightness=0.5)
            await wait_for(lambda: led_ring.background_frame.pixels[0] == (128, 0, 0))

            client.light_command(keys["led_ring"], state=False)
            await wait_for(lambda: value("led_ring") is False)
        finally:
            await client.disconnect()
            await adapter.close()
        assert not events.has_subscribers

    asyncio.run(run())


def test_an_unusable_key_does_not_start_a_plaintext_server(tmp_path):
    async def run() -> None:
        key_file = tmp_path / "key"
        key_file.write_text("not a key")
        adapter = make_adapter(
            EventHub(),
            None,
            CONFIG.model_copy(
                update={"encryption": True, "encryption_key_file": key_file}
            ),
        )
        await adapter.start()
        assert adapter.port is None
        await adapter.close()

    asyncio.run(run())


def test_resolve_mac_address():
    assert resolve_mac_address("02:00:00:00:00:0A") == "02:00:00:00:00:0a"
    with pytest.raises(ValueError):
        resolve_mac_address("nonsense")
