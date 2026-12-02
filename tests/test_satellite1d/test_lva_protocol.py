import pytest

from satellite1d.adapters.lva.protocol import (
    hardware_mute_status_event,
    v2_url,
    volume_set_command,
)


@pytest.mark.parametrize(
    "url, expected",
    [
        ("ws://127.0.0.1:6055", "ws://127.0.0.1:6055/v2"),
        ("ws://127.0.0.1:6055/", "ws://127.0.0.1:6055/v2"),
        ("ws://127.0.0.1:6055/v1", "ws://127.0.0.1:6055/v2"),
        ("ws://127.0.0.1:6055/v2", "ws://127.0.0.1:6055/v2"),
        ("wss://host/proxy/lva", "wss://host/proxy/lva"),
    ],
)
def test_configured_urls_point_at_version_2(url, expected):
    assert v2_url(url) == expected


def test_volume_is_sent_in_percent_and_clamped():
    assert volume_set_command(0.704) == {
        "command": "volume_set",
        "data": {"volume": 70},
    }
    assert volume_set_command(1.5)["data"] == {"volume": 100}


def test_hardware_mute_status_event():
    assert hardware_mute_status_event(True) == {
        "event": "hardware_mute_status",
        "data": {"status": "muted"},
    }
