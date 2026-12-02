"""Render LVA timer states on the LED ring."""

import asyncio
import logging

from satellite1d.contracts.events import (
    DaemonEvent,
    EventSubscriber,
    LvaTimerChanged,
)
from satellite1d.contracts.leds import LedAnimationController
from satellite1d.led_patterns.lva import pulse_frames, timer_tick_frames

log = logging.getLogger(__name__)


class TimerLedWorkflow:
    """Map LVA timer facts to LED animations."""

    def __init__(
        self, events: EventSubscriber, led_ring: LedAnimationController
    ) -> None:
        self._events = events
        self._led_ring = led_ring
        self._subscriber: asyncio.Queue[DaemonEvent | None] | None = None
        self._task: asyncio.Task[None] | None = None
        self._timer: LvaTimerChanged | None = None
        self._presentation_id: int | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._subscriber = self._events.subscribe()
        self._task = asyncio.create_task(self._run(), name="satellite1d-timer-led")

    async def close(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._subscriber is not None:
            self._events.unsubscribe(self._subscriber)
            self._subscriber = None

    async def _run(self) -> None:
        assert self._subscriber is not None
        while daemon_event := await self._subscriber.get():
            try:
                await self._handle_event(daemon_event)
            except Exception:
                log.warning("timer LED workflow failed", exc_info=True)

    async def _handle_event(self, event: DaemonEvent) -> None:
        if not isinstance(event, LvaTimerChanged):
            return
        # LVA counts down and ends the timers; no time left and not ringing
        # means that there is nothing to show anymore.
        self._timer = event if event.ringing or event.seconds_left > 0 else None
        await self._render_state()

    async def _render_state(self) -> None:
        if self._timer is None:
            await self._stop_presentation()
            return
        system_color = self._led_ring.system_color.raw_rgb
        if self._timer.ringing:
            self._presentation_id = await self._led_ring.show_animation(
                pulse_frames(system_color), priority=10, play_for="until_stopped"
            )
            return
        self._presentation_id = await self._led_ring.show_animation(
            timer_tick_frames(
                system_color,
                total_seconds=self._timer.total_seconds,
                seconds_left=self._timer.seconds_left,
            ),
            priority=10,
            play_for="until_stopped",
        )

    async def _stop_presentation(self) -> None:
        if self._presentation_id is not None:
            await self._led_ring.stop_animation(self._presentation_id)
            self._presentation_id = None
