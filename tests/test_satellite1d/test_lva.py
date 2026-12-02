import asyncio
import json

from websockets.asyncio.server import ServerConnection, serve

from satellite1d.adapters.lva import LvaAdapter
from satellite1d.contracts.events import (
    ButtonPressed,
    LvaConnectionChanged,
    LvaMicSoftwareMuteChanged,
    LvaTimerChanged,
    MicMuteChanged,
    OutputMuteChanged,
    VoicePipelineStateChanged,
    VolumeChanged,
)
from satellite1d.events import EventHub


class Jack:
    def __init__(self, plugged_in: bool) -> None:
        self.plugged_in = plugged_in

    async def is_jack_plugged_in(self) -> bool:
        return self.plugged_in


class Audio:
    def __init__(self) -> None:
        self.volumes: list[float] = []
        self.volume_sources: list[str] = []
        self.mutes: list[bool] = []
        self.mute_sources: list[str] = []
        self.muted = False

    async def get_volume(self) -> float:
        return self.volumes[-1] if self.volumes else 0.5

    async def set_volume(self, volume: float, *, source: str = "local") -> float:
        self.volumes.append(volume)
        self.volume_sources.append(source)
        return volume

    async def is_muted(self) -> bool:
        return self.muted

    async def mute(self, *, source: str = "local") -> None:
        self.muted = True
        self.mutes.append(True)
        self.mute_sources.append(source)

    async def unmute(self, *, source: str = "local") -> None:
        self.muted = False
        self.mutes.append(False)
        self.mute_sources.append(source)


class Microphone:
    def __init__(self, muted: bool = False) -> None:
        self.muted = muted

    async def get_microphone_mute(self) -> bool:
        return self.muted


def make_adapter(events=None, speaker=None, **kwargs) -> LvaAdapter:
    return LvaAdapter(
        events or EventHub(),
        Microphone(),
        Jack(plugged_in=False),
        Audio(),
        speaker or Audio(),
        **kwargs,
    )


def handle(adapter: LvaAdapter, event: str, **data) -> None:
    asyncio.run(adapter._handle_event(event, data))


def drain(queue: asyncio.Queue) -> list:
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


def timer(**changes) -> dict:
    return {
        "id": "tea",
        "name": "Tea",
        "status": "active",
        "total_seconds": 300,
        "seconds_left": 120,
        **changes,
    }


def test_lva_adapter_reports_hardware_mute_and_sends_commands_on_version_2():
    async def run() -> None:
        connected: asyncio.Queue[ServerConnection] = asyncio.Queue()
        received: asyncio.Queue[dict] = asyncio.Queue()
        paths = []

        async def handler(websocket: ServerConnection) -> None:
            paths.append(websocket.request.path)
            connected.put_nowait(websocket)
            async for message in websocket:
                received.put_nowait(json.loads(message))

        async def next_message() -> dict:
            return await asyncio.wait_for(received.get(), timeout=1)

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            events = EventHub()
            adapter = make_adapter(
                events, url=f"ws://127.0.0.1:{port}", reconnect_delay=0.01
            )
            await adapter.start()
            connection = await asyncio.wait_for(connected.get(), timeout=1)
            assert await next_message() == {
                "event": "hardware_mute_type",
                "data": {"type": "read_only"},
            }
            assert await next_message() == {
                "event": "hardware_mute_status",
                "data": {"status": "unmuted"},
            }
            assert paths == ["/v2"]

            events.publish(MicMuteChanged(True))
            assert [await next_message(), await next_message()] == [
                {"event": "hardware_mute_status", "data": {"status": "muted"}},
                {"command": "muted_on"},
            ]
            events.publish(VolumeChanged("speaker", 0.7))
            assert await next_message() == {
                "command": "volume_set",
                "data": {"volume": 70},
            }
            events.publish(ButtonPressed("volume_up"))
            events.publish(ButtonPressed("action"))
            assert await next_message() == {"command": "listening_start"}

            # A new connection reports the hardware mute again.
            await connection.close()
            await asyncio.wait_for(connected.get(), timeout=1)
            assert (await next_message())["event"] == "hardware_mute_type"
            await adapter.close()
            assert not events.has_subscribers

    asyncio.run(run())


def test_lva_adapter_chooses_the_action_command_from_the_status():
    adapter = make_adapter()
    assert adapter._action_command() == {"command": "listening_start"}
    for state in ("wake_word", "listening", "thinking", "tts", "announce"):
        handle(adapter, "state", state=state)
        assert adapter._action_command() == {"command": "listening_stop"}
    handle(adapter, "state", state="pipeline_error")
    assert adapter._action_command() == {"command": "listening_start"}
    handle(adapter, "timer_status", status="ringing", auto_stopped=False)
    assert adapter._action_command() == {"command": "timer_stop"}


def test_lva_adapter_publishes_pipeline_mute_and_connection_facts():
    events = EventHub()
    facts = events.subscribe()
    adapter = make_adapter(events)

    handle(adapter, "lva_status", status="connected")
    handle(adapter, "mute_status", status="muted")
    for state in ("wake_word", "listening", "speech_detected", "announce", "idle"):
        handle(adapter, "state", state=state)
    handle(adapter, "state", state="pipeline_error")

    assert drain(facts) == [
        LvaConnectionChanged(True),
        LvaMicSoftwareMuteChanged(True),
        VoicePipelineStateChanged("wake_word_detected"),
        VoicePipelineStateChanged("listening"),
        VoicePipelineStateChanged("tts_speaking"),
        VoicePipelineStateChanged("idle"),
        VoicePipelineStateChanged("error"),
    ]


def test_lva_adapter_publishes_the_shown_timer_and_clears_it():
    events = EventHub()
    facts = events.subscribe()
    adapter = make_adapter(events)

    handle(adapter, "timer_full_data_set", timers=[timer(), timer(id="egg")])
    ringing = timer(status="ringing", seconds_left=0)
    handle(adapter, "timer_full_data_set", timers=[ringing])
    handle(adapter, "timer_full_data_set", timers=[])
    handle(adapter, "timer_full_data_set", timers=[timer()])
    adapter._reset_disconnected_state()

    assert drain(facts) == [
        LvaTimerChanged("tea", "Tea", 300, 120),
        LvaTimerChanged("tea", "Tea", 300, 0, True),
        LvaTimerChanged("tea", "Tea", 300, 0),
        LvaTimerChanged("tea", "Tea", 300, 120),
        LvaTimerChanged("tea", "Tea", 300, 0),
        LvaConnectionChanged(False),
    ]


def test_lva_adapter_applies_only_changes_of_the_lva_volume():
    speaker = Audio()
    adapter = make_adapter(speaker=speaker)

    handle(adapter, "volume_status", volume=30)
    handle(adapter, "volume_status", volume=30)
    assert not speaker.volumes

    handle(adapter, "volume_status", volume=80)
    assert speaker.volumes == [0.8]
    assert speaker.volume_sources == ["lva"]

    handle(adapter, "volume_status", volume=0)
    assert speaker.muted
    handle(adapter, "volume_status", volume=2)
    assert speaker.muted
    handle(adapter, "volume_status", volume=50)
    assert not speaker.muted
    assert speaker.volumes == [0.8, 0.5]


def test_lva_adapter_ignores_the_echo_of_its_own_volume():
    speaker = Audio()
    adapter = make_adapter(speaker=speaker)
    handle(adapter, "volume_status", volume=30)

    adapter._expect_volume_ack({"command": "volume_set", "data": {"volume": 70}})
    handle(adapter, "volume_status", volume=70)
    adapter._expect_volume_ack({"command": "volume_silent"})
    handle(adapter, "volume_status", volume=0)

    assert not speaker.volumes
    assert not speaker.muted


def test_lva_adapter_translates_local_output_mute():
    adapter = make_adapter()

    assert adapter._messages_for_daemon_event(
        OutputMuteChanged("speaker", True, 0.8)
    ) == [{"command": "volume_silent"}]
    assert adapter._messages_for_daemon_event(
        OutputMuteChanged("speaker", False, 0.8, "unix_socket")
    ) == [{"command": "volume_set", "data": {"volume": 80}}]
    assert not adapter._messages_for_daemon_event(
        OutputMuteChanged("speaker", False, 0.8, "lva")
    )


def test_lva_adapter_drops_actions_and_coalesces_state_while_disconnected():
    adapter = make_adapter()

    adapter._submit_command({"command": "listening_start"})
    assert adapter._actions.empty()

    adapter._submit_command({"command": "volume_set", "data": {"volume": 20}})
    adapter._submit_command({"command": "volume_silent"})
    adapter._submit_command({"command": "muted_on"})
    adapter._submit_command({"command": "muted_off"})

    assert adapter._take_pending_state_command() == {"command": "muted_off"}
    assert adapter._take_pending_state_command() == {"command": "volume_silent"}
    assert adapter._take_pending_state_command() is None
