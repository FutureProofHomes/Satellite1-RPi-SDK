"""The entities of the ESPHome device.

Every entity knows how it is listed and what its state is; sending is the business
of the server. The key of an entity is its place in the list.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from aioesphomeapi.api_pb2 import (  # type: ignore[attr-defined]
    BinarySensorStateResponse,
    EventResponse,
    LightCommandRequest,
    LightStateResponse,
    ListEntitiesBinarySensorResponse,
    ListEntitiesEventResponse,
    ListEntitiesLightResponse,
    ListEntitiesSensorResponse,
    ListEntitiesTextSensorResponse,
    SensorStateResponse,
    TextSensorStateResponse,
)
from aioesphomeapi.model import ColorMode, EntityCategory, SensorStateClass
from google.protobuf import message

from satellite1d.contracts.leds import LedColor


class Entity:
    def __init__(self, key: int, object_id: str, name: str) -> None:
        self.key = key
        self.object_id = object_id
        self.name = name

    def list_response(self) -> Any:
        raise NotImplementedError

    def state_responses(self) -> list[message.Message]:
        """The current state, empty if there is none to tell."""
        return []


class SensorEntity(Entity):
    """A measured number, unknown while ``value`` is None."""

    def __init__(
        self, key: int, object_id: str, name: str, unit: str, device_class: str
    ) -> None:
        super().__init__(key, object_id, name)
        self.value: float | None = None
        self._unit = unit
        self._device_class = device_class

    def list_response(self) -> Any:
        return ListEntitiesSensorResponse(
            object_id=self.object_id,
            key=self.key,
            name=self.name,
            unit_of_measurement=self._unit,
            device_class=self._device_class,
            accuracy_decimals=1,
            state_class=SensorStateClass.MEASUREMENT,
        )

    def state_responses(self) -> list[message.Message]:
        if self.value is None:
            return [SensorStateResponse(key=self.key, missing_state=True)]
        return [SensorStateResponse(key=self.key, state=self.value)]


class TextSensorEntity(Entity):
    """A diagnostic text, unknown while ``value`` is None."""

    def __init__(self, key: int, object_id: str, name: str) -> None:
        super().__init__(key, object_id, name)
        self.value: str | None = None

    def list_response(self) -> Any:
        return ListEntitiesTextSensorResponse(
            object_id=self.object_id,
            key=self.key,
            name=self.name,
            entity_category=EntityCategory.DIAGNOSTIC,
        )

    def state_responses(self) -> list[message.Message]:
        if self.value is None:
            return [TextSensorStateResponse(key=self.key, missing_state=True)]
        return [TextSensorStateResponse(key=self.key, state=self.value)]


class BinarySensorEntity(Entity):
    """An on/off value, unknown while ``value`` is None."""

    def __init__(
        self, key: int, object_id: str, name: str, device_class: str = ""
    ) -> None:
        super().__init__(key, object_id, name)
        self.value: bool | None = None
        self._device_class = device_class

    def list_response(self) -> Any:
        return ListEntitiesBinarySensorResponse(
            object_id=self.object_id,
            key=self.key,
            name=self.name,
            device_class=self._device_class,
        )

    def state_responses(self) -> list[message.Message]:
        if self.value is None:
            return [BinarySensorStateResponse(key=self.key, missing_state=True)]
        return [BinarySensorStateResponse(key=self.key, state=self.value)]


class ButtonEventEntity(Entity):
    """
    An event entity for a button.

    It has no state to tell on subscription: a repeated event would run the
    automations again, and an empty event type makes Home Assistant fail.
    """

    def list_response(self) -> Any:
        return ListEntitiesEventResponse(
            object_id=self.object_id,
            key=self.key,
            name=self.name,
            device_class="button",
            event_types=["press"],
        )

    def press(self) -> Any:
        return EventResponse(key=self.key, event_type="press")


class LightEntity(Entity):
    """
    The background of the LED ring as an RGB light with brightness.
    :param on_command: Called with each command of Home Assistant.
    """

    def __init__(
        self,
        key: int,
        object_id: str,
        name: str,
        on_command: Callable[[LightCommandRequest], None],
    ) -> None:
        super().__init__(key, object_id, name)
        self.on = False
        self.color = LedColor((255, 255, 255))
        self.on_command = on_command

    def list_response(self) -> Any:
        return ListEntitiesLightResponse(
            object_id=self.object_id,
            key=self.key,
            name=self.name,
            supported_color_modes=[int(ColorMode.RGB)],
            icon="mdi:led-strip-variant",
        )

    def state_responses(self) -> list[message.Message]:
        red, green, blue = (channel / 255 for channel in self.color.rgb)
        return [
            LightStateResponse(
                key=self.key,
                state=self.on,
                brightness=self.color.brightness,
                color_mode=int(ColorMode.RGB),
                color_brightness=1.0,
                red=red,
                green=green,
                blue=blue,
            )
        ]


def apply_light_command(color: LedColor, msg: LightCommandRequest) -> LedColor:
    """
    The color after a command of Home Assistant.
    :param color: The color before, kept where the command says nothing.
    """
    rgb = (
        (msg.red, msg.green, msg.blue)
        if msg.has_rgb
        else tuple(channel / 255 for channel in color.rgb)
    )
    red, green, blue = (round(max(0.0, min(1.0, value)) * 255) for value in rgb)
    brightness = msg.brightness if msg.has_brightness else color.brightness
    hue = LedColor((red, green, blue))
    return LedColor(
        (round(hue.rgb[0]), round(hue.rgb[1]), round(hue.rgb[2])),
        float(max(0.0, min(1.0, brightness))),
    )
