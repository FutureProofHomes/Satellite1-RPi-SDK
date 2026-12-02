"""How Home Assistant and mDNS know the ESPHome device: MAC address and key."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from getmac import get_mac_address

from .api_server import create_encryption_key_file, load_encryption_key_file

log = logging.getLogger(__name__)

_MAC_ADDRESS = re.compile(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}")


def resolve_mac_address(given: str | None) -> str:
    """
    The configured MAC address, or the one of the default route interface.
    :raises ValueError: If there is no usable MAC address.
    """
    mac_address = (given or get_mac_address() or "").lower()
    if not _MAC_ADDRESS.fullmatch(mac_address):
        raise ValueError(
            "no valid MAC address, set [esphome].mac_address "
            f"(found: {mac_address or 'none'})"
        )
    return mac_address


def load_encryption_key(path: Path) -> bytes:
    """
    Read the API encryption key, creating the file with a new key if missing.
    :raises OSError: If the file cannot be created or read.
    :raises ValueError: If the file holds no valid key.
    """
    if not path.exists():
        create_encryption_key_file(path)
        log.warning(
            "created a new ESPHome encryption key in %s: enter it in Home Assistant",
            path,
        )
    return load_encryption_key_file(path)
