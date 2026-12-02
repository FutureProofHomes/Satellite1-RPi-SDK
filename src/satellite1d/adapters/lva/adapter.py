"""Linux Voice Assistant peripheral WebSocket adapter."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import AsyncIterator
from typing import Protocol

from websockets.asyncio.client import ClientConnection, connect

from satellite1d.contracts.audio import LineOutJackReader, VolumeController
from satellite1d.contracts.events import (
    ButtonPressed,
    DaemonEvent,
    EventPublisher,
    EventSubscriber,
    LvaConnectionChanged,
    LvaMicSoftwareMuteChanged,
    LvaTimerChanged,
    MicMuteChanged,
    OutputMuteChanged,
    VoicePipelineState,
    VoicePipelineStateChanged,
    VolumeChanged,
)
from satellite1d.contracts.microphones import MicrophoneController

from .protocol import (
    LvaMessage,
    hardware_mute_status_event,
    hardware_mute_type_event,
    v2_url,
    volume_set_command,
)
from .protocol import (
    command as _command,
)

log = logging.getLogger(__name__)

DEFAULT_URL = "ws://127.0.0.1:6055/v2"
DEFAULT_RECONNECT_DELAY = 3.0
VOLUME_UNMUTE_THRESHOLD_PERCENT = 2
VOLUME_UNMUTE_THRESHOLD = VOLUME_UNMUTE_THRESHOLD_PERCENT / 100
VOLUME_ACK_TIMEOUT = 3.0

_PIPELINE_STATES: dict[str, VoicePipelineState] = {
    "idle": "idle",
    "wake_word": "wake_word_detected",
    "listening": "listening",
    "speech_detected": "listening",
    "thinking": "thinking",
    "tts": "tts_speaking",
    "announce": "tts_speaking",
    "pipeline_error": "error",
}
_MIC_COMMANDS = frozenset({"muted_on", "muted_off"})
_VOLUME_COMMANDS = frozenset({"volume_set", "volume_silent"})


class LvaWebSocket(Protocol):
    """Subset of a WebSocket connection used by the adapter."""

    def __aiter__(self) -> AsyncIterator[str | bytes]: ...

    async def send(self, message: str) -> None: ...


class LvaEventHub(EventPublisher, EventSubscriber, Protocol):
    """Bidirectional daemon event boundary used by the LVA adapter."""


class LvaAdapter:
    """Bridge Satellite1 hardware events to LVA's peripheral API, version 2."""

    def __init__(
        self,
        events: LvaEventHub,
        microphone: MicrophoneController,
        line_out_jack: LineOutJackReader,
        line_out: VolumeController,
        speaker: VolumeController,
        *,
        url: str = DEFAULT_URL,
        reconnect_delay: float = DEFAULT_RECONNECT_DELAY,
    ) -> None:
        self._events = events
        self._microphone = microphone
        self._line_out_jack = line_out_jack
        self._line_out = line_out
        self._speaker = speaker
        self._url = v2_url(url)
        if self._url != url:
            log.info("using LVA peripheral API version 2 at %s", self._url)
        self._reconnect_delay = reconnect_delay
        self._actions: asyncio.Queue[LvaMessage] = asyncio.Queue(maxsize=32)
        self._pending_mic_command: LvaMessage | None = None
        self._pending_volume_command: LvaMessage | None = None
        self._pending_state_ready = asyncio.Event()
        self._transport_active = False
        self._lva_connected: bool | None = None
        self._subscriber: asyncio.Queue[DaemonEvent | None] | None = None
        self._event_task: asyncio.Task[None] | None = None
        self._connection_task: asyncio.Task[None] | None = None
        self._state = "idle"
        self._timer_status = "idle"
        self._timer: LvaTimerChanged | None = None
        self._lva_volume: int | None = None
        self._voice_pipeline_state: VoicePipelineState | None = None
        self._expected_volume_acks: deque[tuple[int, float]] = deque()

    async def start(self) -> None:
        """Subscribe to hardware events and connect to LVA in the background."""
        if self._connection_task is not None:
            return
        self._publish_lva_connection(False)
        self._subscriber = self._events.subscribe()
        self._event_task = asyncio.create_task(
            self._forward_events(), name="satellite1d-lva-events"
        )
        self._connection_task = asyncio.create_task(
            self._connect_forever(), name="satellite1d-lva-connection"
        )

    async def close(self) -> None:
        """Stop the WebSocket client and release the EventHub subscription."""
        for task in (self._event_task, self._connection_task):
            if task is not None:
                task.cancel()
        tasks = tuple(
            task
            for task in (self._event_task, self._connection_task)
            if task is not None
        )
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._event_task = None
        self._connection_task = None
        if self._subscriber is not None:
            self._events.unsubscribe(self._subscriber)
            self._subscriber = None

    async def _forward_events(self) -> None:
        assert self._subscriber is not None
        while daemon_event := await self._subscriber.get():
            for message in self._messages_for_daemon_event(daemon_event):
                self._submit_command(message)

    def _submit_command(self, message: LvaMessage) -> None:
        name = message.get("command")
        if name in _MIC_COMMANDS:
            self._pending_mic_command = message
            self._pending_state_ready.set()
        elif name in _VOLUME_COMMANDS:
            self._pending_volume_command = message
            self._pending_state_ready.set()
        elif self._transport_active:
            try:
                self._actions.put_nowait(message)
            except asyncio.QueueFull:
                log.warning("dropping LVA action because the action queue is full")

    def _messages_for_daemon_event(self, daemon_event: DaemonEvent) -> list[LvaMessage]:
        if isinstance(daemon_event, ButtonPressed):
            return [self._action_command()] if daemon_event.name == "action" else []
        if isinstance(daemon_event, MicMuteChanged):
            return [
                hardware_mute_status_event(daemon_event.muted),
                _command("muted_on" if daemon_event.muted else "muted_off"),
            ]
        if isinstance(daemon_event, VolumeChanged) and daemon_event.source != "lva":
            return [volume_set_command(daemon_event.volume)]
        if (
            isinstance(daemon_event, OutputMuteChanged)
            and daemon_event.source != "lva"
            and daemon_event.volume > VOLUME_UNMUTE_THRESHOLD
        ):
            if daemon_event.muted:
                return [_command("volume_silent")]
            return [volume_set_command(daemon_event.volume)]
        return []

    def _action_command(self) -> LvaMessage:
        if self._timer_status == "ringing":
            return _command("timer_stop")
        if self._state not in {"idle", "pipeline_error"}:
            return _command("listening_stop")
        return _command("listening_start")

    async def _connect_forever(self) -> None:
        while True:
            try:
                async with connect(self._url) as websocket:
                    log.info("connected to LVA peripheral API at %s", self._url)
                    await self._run_connection(websocket)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("LVA connection failed; retrying", exc_info=True)
            self._reset_disconnected_state()
            await asyncio.sleep(self._reconnect_delay)

    async def _run_connection(self, websocket: ClientConnection) -> None:
        await self._report_hardware_mute(websocket)
        self._transport_active = True
        try:
            receive_task = asyncio.create_task(self._receive_messages(websocket))
            send_task = asyncio.create_task(self._send_messages(websocket))
            done, pending = await asyncio.wait(
                {receive_task, send_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                task.result()
        finally:
            self._transport_active = False
            self._discard_actions()
            self._reset_disconnected_state()

    async def _report_hardware_mute(self, websocket: LvaWebSocket) -> None:
        """Tell LVA about the hardware mute switch, which software can only read."""
        try:
            muted = await self._microphone.get_microphone_mute()
        except Exception:
            log.warning("reading the hardware microphone mute failed", exc_info=True)
            return
        await websocket.send(json.dumps(hardware_mute_type_event("read_only")))
        await websocket.send(json.dumps(hardware_mute_status_event(muted)))

    async def _receive_messages(self, websocket: LvaWebSocket) -> None:
        async for raw_message in websocket:
            try:
                payload = json.loads(raw_message)
            except (TypeError, json.JSONDecodeError):
                log.warning("ignoring invalid LVA peripheral message")
                continue
            if not isinstance(payload, dict):
                log.warning("ignoring invalid LVA peripheral payload")
                continue
            if "command" in payload:
                log.debug("ignoring LVA command %s", payload["command"])
                continue
            event = payload.get("event")
            if not isinstance(event, str):
                log.warning("ignoring LVA peripheral payload without an event")
                continue
            data = payload.get("data")
            if not isinstance(data, dict):
                log.warning("ignoring LVA %s event without data", event)
                continue
            await self._handle_event(event, data)

    async def _handle_event(self, event: str, data: dict[str, object]) -> None:
        if event == "state":
            self._apply_state(data.get("state"))
        elif event == "lva_status":
            self._apply_lva_status(data.get("status"))
        elif event == "mute_status":
            self._apply_mute_status(data.get("status"))
        elif event == "timer_status":
            status = data.get("status")
            if isinstance(status, str):
                self._timer_status = status
        elif event == "timer_full_data_set":
            self._apply_timers(data.get("timers"))
        elif event == "volume_status":
            await self._apply_volume_status(data.get("volume"))

    def _apply_state(self, state: object) -> None:
        if not isinstance(state, str) or state not in _PIPELINE_STATES:
            log.warning("ignoring unknown LVA state: %s", state)
            return
        self._state = state
        self._publish_voice_pipeline_state(_PIPELINE_STATES[state])

    def _apply_lva_status(self, status: object) -> None:
        if status not in {"connected", "disconnected"}:
            log.warning("ignoring invalid LVA connection status: %s", status)
            return
        self._publish_lva_connection(status == "connected")

    def _apply_mute_status(self, status: object) -> None:
        if status not in {"muted", "unmuted"}:
            log.warning("ignoring invalid LVA mute status: %s", status)
            return
        self._events.publish(LvaMicSoftwareMuteChanged(status == "muted"))

    def _apply_timers(self, timers: object) -> None:
        """Publish the timer LVA shows, which is the first one of the list."""
        if not isinstance(timers, list):
            log.warning("ignoring invalid LVA timer list")
            return
        if not timers:
            self._clear_timer()
            return
        timer = _parse_timer(timers[0])
        if timer is None:
            log.warning("ignoring LVA timer with invalid data")
            return
        if timer != self._timer:
            self._timer = timer
            self._events.publish(timer)

    def _clear_timer(self) -> None:
        timer = self._timer
        if timer is None:
            return
        self._timer = None
        self._events.publish(
            LvaTimerChanged(timer.timer_id, timer.name, timer.total_seconds, 0)
        )

    def _publish_voice_pipeline_state(self, state: VoicePipelineState) -> None:
        if state == self._voice_pipeline_state:
            return
        self._voice_pipeline_state = state
        self._events.publish(VoicePipelineStateChanged(state))

    def _reset_disconnected_state(self) -> None:
        self._state = "idle"
        self._timer_status = "idle"
        self._lva_volume = None
        self._expected_volume_acks.clear()
        if self._voice_pipeline_state not in {None, "idle"}:
            self._publish_voice_pipeline_state("idle")
        self._clear_timer()
        self._publish_lva_connection(False)

    def _publish_lva_connection(self, connected: bool) -> None:
        if connected == self._lva_connected:
            return
        self._lva_connected = connected
        self._events.publish(LvaConnectionChanged(connected))

    async def _apply_volume_status(self, volume: object) -> None:
        if (
            not isinstance(volume, int)
            or isinstance(volume, bool)
            or not 0 <= volume <= 100
        ):
            log.warning("ignoring LVA event with invalid volume: %s", volume)
            return
        previous, self._lva_volume = self._lva_volume, volume
        # The first status of a connection only tells what LVA has; the DAC keeps
        # its own volume until LVA changes it.
        if previous is None or previous == volume:
            return
        if self._consume_expected_volume_ack(volume):
            return
        try:
            await self._apply_lva_volume(volume)
        except Exception:
            log.warning("applying LVA volume failed", exc_info=True)

    async def _apply_lva_volume(self, volume: int) -> None:
        """Follow the LVA volume, where 0 also means that its output is muted."""
        controller = await self._active_volume_controller()
        muted = await controller.is_muted()
        if volume == 0:
            if not muted:
                await controller.mute(source="lva")
            return
        if volume <= VOLUME_UNMUTE_THRESHOLD_PERCENT and muted:
            return
        await controller.set_volume(volume / 100, source="lva")
        if muted:
            await controller.unmute(source="lva")

    async def _active_volume_controller(self) -> VolumeController:
        if await self._line_out_jack.is_jack_plugged_in():
            return self._line_out
        return self._speaker

    async def _send_messages(self, websocket: LvaWebSocket) -> None:
        while True:
            message = await self._next_message()
            try:
                await websocket.send(json.dumps(message))
                self._expect_volume_ack(message)
            except Exception:
                self._retain_state_command(message)
                raise

    def _expect_volume_ack(self, message: LvaMessage) -> None:
        name = message.get("command")
        if name == "volume_silent":
            volume = 0
        elif name == "volume_set":
            data = message["data"]
            assert isinstance(data, dict)
            volume = data["volume"]
        else:
            return
        # LVA only reports changes, so an unchanged volume is never echoed.
        if volume != self._lva_volume:
            self._expected_volume_acks.append(
                (volume, time.monotonic() + VOLUME_ACK_TIMEOUT)
            )

    async def _next_message(self) -> LvaMessage:
        while True:
            message = self._take_pending_state_command()
            if message is not None:
                return message
            action_task = asyncio.create_task(self._actions.get())
            state_task = asyncio.create_task(self._pending_state_ready.wait())
            done, pending = await asyncio.wait(
                {action_task, state_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if action_task in done:
                return action_task.result()

    def _take_pending_state_command(self) -> LvaMessage | None:
        message = self._pending_mic_command
        if message is not None:
            self._pending_mic_command = None
        else:
            message = self._pending_volume_command
            self._pending_volume_command = None
        if self._pending_mic_command is None and self._pending_volume_command is None:
            self._pending_state_ready.clear()
        return message

    def _retain_state_command(self, message: LvaMessage) -> None:
        name = message.get("command")
        if name in _MIC_COMMANDS and self._pending_mic_command is None:
            self._pending_mic_command = message
        elif name in _VOLUME_COMMANDS and self._pending_volume_command is None:
            self._pending_volume_command = message
        else:
            return
        self._pending_state_ready.set()

    def _discard_actions(self) -> None:
        while not self._actions.empty():
            self._actions.get_nowait()

    def _consume_expected_volume_ack(self, volume: int) -> bool:
        now = time.monotonic()
        while self._expected_volume_acks and self._expected_volume_acks[0][1] < now:
            self._expected_volume_acks.popleft()
        for expected in self._expected_volume_acks:
            if expected[0] == volume:
                self._expected_volume_acks.remove(expected)
                return True
        return False


def _parse_timer(data: object) -> LvaTimerChanged | None:
    if not isinstance(data, dict):
        return None
    timer_id = data.get("id")
    name = data.get("name")
    total_seconds = data.get("total_seconds")
    seconds_left = data.get("seconds_left")
    if (
        not isinstance(timer_id, str)
        or not isinstance(name, str)
        or not isinstance(total_seconds, int)
        or isinstance(total_seconds, bool)
        or total_seconds <= 0
        or not isinstance(seconds_left, int)
        or isinstance(seconds_left, bool)
        or not 0 <= seconds_left <= total_seconds
    ):
        return None
    return LvaTimerChanged(
        timer_id,
        name,
        total_seconds,
        seconds_left,
        ringing=data.get("status") == "ringing",
    )
