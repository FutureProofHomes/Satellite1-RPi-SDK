"""Linux Voice Assistant peripheral API version 2: wire values and message builders."""

from __future__ import annotations

from typing import TypeAlias
from urllib.parse import urlsplit, urlunsplit

LvaMessage: TypeAlias = dict[str, object]
API_PATH = "/v2"


def command(name: str) -> LvaMessage:
    return {"command": name}


def volume_set_command(volume: float) -> LvaMessage:
    """Set the LVA volume from a DAC volume of 0 to 1."""
    return {"command": "volume_set", "data": {"volume": volume_percent(volume)}}


def volume_percent(volume: float) -> int:
    return round(max(0.0, min(1.0, volume)) * 100)


def hardware_mute_type_event(mute_type: str) -> LvaMessage:
    return {"event": "hardware_mute_type", "data": {"type": mute_type}}


def hardware_mute_status_event(muted: bool) -> LvaMessage:
    status = "muted" if muted else "unmuted"
    return {"event": "hardware_mute_status", "data": {"status": status}}


def v2_url(url: str) -> str:
    """
    Point a configured peripheral API URL at version 2.

    A URL without a path or with ``/v1``, as written for the previous version of
    this adapter, is changed to ``/v2``. Any other path is kept.
    """
    parts = urlsplit(url)
    if parts.path.rstrip("/") not in {"", "/v1"}:
        return url
    return urlunsplit(parts._replace(path=API_PATH))
