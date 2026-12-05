"""Event processing: turns ECI phase information into robot decisions (PRODUCTION only).

Active only when ALL of these hold: mode is PRODUCTION, production is ARMED by an operator, and
the ECI adapter is READY (connected with a verified decoder). Otherwise it does nothing.
It never invents phase data: if ECI does not report busy / next for a phase, nothing happens.

Per phase k (robot R with phase k):
  1. free and nobody next         → robot stays in the relay (ball animation)
  2. visitor becomes next, busy, or will need phase k within present_lead_s (ECI's own clock for
     the visitor upstream) → ask the relay to release R (it finishes the current relay action),
     then send PRESENT. ECI gives a free, online station to a visitor instantly, so the screen
     must already be on its way down when the upstream phase ends.
  3. busy                         → kiosk shows ECI's phase display (kiosk.py)
  4. phase free again             → wait idle_delay_s (cancelled if a visitor arrives)
  5. after the delay              → send RAISE; on DONE the robot rejoins the relay
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Callable

from .controllers import Command
from .eci import EciAdapter
from .events import EventLog
from .manager import (CommandRejected, CommandTimeout, CommunicationLost, DuplicateRequest, RobotStateManager,
                      TransitionError)
from .models import OperatingMode, RobotState
from .relay import BallRelay

S = RobotState
RETRY_S = 2.0


class PhaseCoordinator:
    def __init__(self, manager: RobotStateManager, relay: BallRelay, eci: EciAdapter, log: EventLog,
                 is_active: Callable[[], bool], idle_delay_s: float, present_lead_s: float = 0.0):
        self.manager = manager
        self.relay = relay
        self.eci = eci
        self.log = log
        self.is_active = is_active
        self.idle_delay_s = idle_delay_s
        self.present_lead_s = present_lead_s
        self.free_since: dict[str, float] = {}
        self._last_try: dict[str, float] = {}
        self._task: asyncio.Task | None = None
        self._was_active = False

    async def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="automation")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def set_idle_delay(self, seconds: float) -> None:
        if not 0 <= seconds <= 600:
            raise ValueError("idle_delay_s must be between 0 and 600")
        self.idle_delay_s = float(seconds)
        self.log.add("automation", f"Idle delay set to {seconds:.1f}s")

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log.add("automation", f"Automation error: {exc!r}", level="error")
            await asyncio.sleep(0.2)

    async def tick(self) -> None:
        active = self.is_active()
        if not active:
            if self._was_active:
                self.relay.release_requests.clear()
                self.free_since.clear()
                self.log.add("automation", "Visitor-driven coordination inactive (no robot movement)", level="warn")
            self._was_active = False
            return
        if not self._was_active:
            self.log.add("automation", "Visitor-driven coordination active")
        self._was_active = True
        now = time.monotonic()
        for r in self.manager.ordered():
            info = self.eci.phase(r.cfg.phase)
            if info is None or (info.busy is None and info.next_pending is None):
                continue  # ECI says nothing about this phase: no decision
            soon = info.next_due_at is not None and info.next_due_at - time.time() <= self.present_lead_s
            wanted_down = bool(info.busy) or bool(info.next_pending) or soon
            if wanted_down:
                self.free_since.pop(r.id, None)
                if r.state in (S.RELAY, S.HOME):
                    involved = (self.relay.status.owner == r.id or self.relay.status.target == r.id
                                or r.in_flight is not None)
                    if involved:
                        self.relay.release_requests.add(r.id)   # finish the current relay action first
                        continue
                    await self._try(r.id, Command.PRESENT, now, "visitor upcoming" if soon and not (info.busy or info.next_pending)
                                  else "visitor next/busy on phase")
            else:
                self.relay.release_requests.discard(r.id)
                if r.state == S.PRESENTING:
                    since = self.free_since.setdefault(r.id, now)
                    if now - since >= self.idle_delay_s:
                        await self._try(r.id, Command.RAISE, now, f"phase free for {self.idle_delay_s:.0f}s")
                else:
                    self.free_since.pop(r.id, None)

    async def _try(self, rid: str, command: Command, now: float, why: str) -> None:
        if now - self._last_try.get(rid, 0) < RETRY_S:
            return
        self._last_try[rid] = now
        try:
            await self.manager.execute(rid, command, "automation", "eci")
            self.log.add("automation", f"{command.value}: {why}", robot=rid)
            if command is Command.PRESENT:
                self.relay.release_requests.discard(rid)
            else:
                self.free_since.pop(rid, None)
        except (TransitionError, CommandRejected, CommandTimeout, CommunicationLost, DuplicateRequest) as exc:
            self.log.add("automation", f"{command.value} not executed: {exc}", robot=rid, level="warn")
