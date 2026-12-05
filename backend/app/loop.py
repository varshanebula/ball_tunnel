"""Run loop: start the ticked robots one after another, R1 → R2 → … → R5 → R1 …, skipping the rest.

One step = one robot's trigger show, started by the loop instead of a button or the robot's own signal:
  * the robot's start output ("Output" in Robot setup) is switched ON for the length of the video, which starts
    the robot (0 = no output: only the video plays, the robot is not started)
  * its video plays on the screens showing that robot
  * then the loop waits for the robot to finish: when the video is over, the robot's trigger signal (e.g.
    output 6, which the robot holds ON for its whole sequence) must be OFF. If it is ON the loop waits until it
    goes OFF (max_step_s at most); if it is OFF the loop waits grace_s for it to come ON (a robot that starts
    late), otherwise the robot counts as done.
  * gap_s later the next robot starts.

Skipped (and logged): robots whose trigger is not ticked, not connected, already running a show, or whose
signal is still ON from before. The order and the ticked robots are read again before every step, so ticking
or unticking a robot takes effect on the next step. While the loop runs it owns every show: robot signals do
not start shows on their own, they only tell the loop that a robot is busy. Stop ends the current show (start
output OFF). COMMISSIONING only, like the trigger.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Callable

from .events import EventLog
from .trigger import TriggerError, TriggerShow, signal_name

if TYPE_CHECKING:
    from .main import Services

POLL_S = 0.05


@dataclass(frozen=True)
class LoopSettings:
    rounds: int = 0              # 0 = until Stop
    gap_s: float = 1.0           # pause between one robot finishing and the next starting
    wait_done: bool = True       # wait for the robot's trigger signal to go OFF before the next robot
    grace_s: float = 2.0         # signal OFF after the video: wait this long for it to come ON
    max_step_s: float = 120.0    # give up waiting for one robot after this (from its start)
    total_s: float = 0.0         # whole sequence's video time, split equally over the ticked robots;
                                 # 0 = each robot's own video length (Robot setup)

    def validate(self) -> None:
        if not 0 <= self.rounds <= 10000:
            raise ValueError("rounds must be 0 (until Stop) or 1-10000")
        if not 0 <= self.gap_s <= 600:
            raise ValueError("gap must be 0-600 s")
        if not 0 <= self.grace_s <= 60:
            raise ValueError("grace must be 0-60 s")
        if not 5 <= self.max_step_s <= 3600:
            raise ValueError("max time per robot must be 5-3600 s")
        if self.total_s and not 1 <= self.total_s <= 3600:
            raise ValueError("total video time must be 0 (each robot's own length) or 1-3600 s")


class LoopError(Exception):
    pass


class TriggerLoop:
    def __init__(self, svc: "Services", log: EventLog, on_change: Callable[[], None]):
        self.svc = svc
        self.log = log
        self.on_change = on_change
        saved = svc.ui.data.get("loop") or {}
        try:
            self.settings = replace(LoopSettings(), **{k: saved[k] for k in asdict(LoopSettings()) if k in saved})
            self.settings.validate()
        except (TypeError, ValueError):
            self.settings = LoopSettings()
        self._task: asyncio.Task | None = None
        self.started_by: str | None = None
        self.started_at: float | None = None
        self.round = 0
        self.steps = 0
        self.current: str | None = None
        self.phase = "stopped"        # stopped | starting | show | waiting | gap
        self.phase_since: float | None = None
        self.round_done: list[str] = []
        self.round_skipped: dict[str, str] = {}
        self.history: list[dict] = []
        self.stop_reason: str | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    # ------------------------------------------------------------------ control
    def update_settings(self, changes: dict, actor: str) -> LoopSettings:
        new = replace(self.settings, **{k: v for k, v in changes.items() if k in asdict(LoopSettings())})
        new.validate()
        self.settings = new
        self.svc.ui.data["loop"] = asdict(new)
        self.svc.ui._save()
        self.log.add("operator", f"Loop settings changed by {actor}: {asdict(new)}")
        self.on_change()
        return new

    def order(self) -> list[TriggerShow]:
        return self.svc.ordered_triggers()

    def share_ms(self) -> int | None:
        """Each robot's video time when a total is set: total ÷ number of ticked robots."""
        n = len(self.svc.triggers)
        if not self.settings.total_s or not n:
            return None
        return round(self.settings.total_s * 1000 / n)

    async def start(self, actor: str) -> None:
        if self.running:
            raise LoopError("the loop is already running")
        why = self._allowed()
        if why:
            raise LoopError(why)
        robots = self.order()
        if not robots:
            raise LoopError("no robot trigger is ticked in Robot setup")
        busy = [t.robot for t in robots if t.running]
        if busy:
            raise LoopError(f"a show is running on {', '.join(busy)}: wait or stop it first")
        self.started_by, self.started_at = actor, time.time()
        self.round, self.steps, self.stop_reason = 0, 0, None
        self.history.clear()
        names = ", ".join(t.robot for t in robots)
        rounds = f"{self.settings.rounds} round(s)" if self.settings.rounds else "until Stop"
        if self.settings.total_s:
            rounds += f", {self.settings.total_s:g} s of video split equally: {self.share_ms() / 1000:.2f} s per robot"
        self.log.add("loop", f"Loop started by {actor}: {names} ({rounds}); robots without a ticked trigger are "
                     "skipped", level="warn" if any(t.output for t in robots) else "info")
        self._task = asyncio.create_task(self._run(), name="trigger-loop")
        await asyncio.sleep(0)

    async def stop(self, actor: str, reason: str = "stopped by operator") -> None:
        task = self._task
        if task and not task.done():
            self.stop_reason = f"{reason} ({actor})"
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def _allowed(self) -> str | None:
        from .models import OperatingMode
        mode = self.svc.modes.mode
        return None if mode is OperatingMode.COMMISSIONING else \
            f"mode is {mode.value}: the loop works in COMMISSIONING only"

    # ------------------------------------------------------------------ loop
    def _set(self, phase: str, robot: str | None = None) -> None:
        self.phase, self.phase_since = phase, time.time()
        if robot is not None:
            self.current = robot
        self.on_change()

    @staticmethod
    def _fresh_signal(t: TriggerShow, since: float) -> bool | None:
        """The trigger signal's state from a read sent after `since`; None if there is no such read yet."""
        link, n = t.link, t.input
        at = link.inputs_at if 1001 <= n <= 1960 else link.outputs_at
        if at is None or at < since:
            return None
        return link.signal(n)

    def _skip_reason(self, t: TriggerShow) -> str | None:
        if not t.link.connected:
            return f"not connected ({t.link.endpoint})"
        if t.running:
            return "a show is already running"
        if self.settings.wait_done and t.input and t.link.signal(t.input):
            return f"still busy ({signal_name(t.input)} is ON)"
        return None

    async def _run(self) -> None:
        idle_rounds = 0
        try:
            while True:
                self.round += 1
                self.round_done, self.round_skipped = [], {}
                self.on_change()
                for rid in [r.id for r in self.svc.config.robots]:
                    t = self.svc.triggers.get(rid)
                    if t is None:
                        continue                                  # not ticked: silently not part of the loop
                    why = self._allowed()
                    if why:
                        raise LoopError(why)
                    skip = self._skip_reason(t)
                    if skip:
                        self.round_skipped[rid] = skip
                        self.log.add("loop", f"Round {self.round}: {rid} skipped: {skip}", robot=rid, level="warn")
                        self.on_change()
                        continue
                    await self._step(t)
                    if self.settings.gap_s:
                        self._set("gap")
                        await asyncio.sleep(self.settings.gap_s)
                if not self.svc.triggers:
                    raise LoopError("no robot trigger is ticked any more")
                idle_rounds = 0 if self.round_done else idle_rounds + 1
                if idle_rounds >= 3:
                    raise LoopError("no robot could run in 3 rounds in a row")
                if not self.round_done:
                    self._set("gap", "")
                    await asyncio.sleep(max(1.0, self.settings.gap_s))
                if self.settings.rounds and self.round >= self.settings.rounds:
                    self.stop_reason = f"{self.settings.rounds} round(s) done"
                    break
        except asyncio.CancelledError:
            for t in list(self.svc.triggers.values()):
                if t.running and t.started_by == "loop":
                    await t.stop("loop", self.stop_reason or "loop stopped")
            raise
        except LoopError as exc:
            self.stop_reason = str(exc)
            self.log.add("loop", f"Loop stopped: {exc}", level="error")
        finally:
            self.phase, self.current, self.phase_since = "stopped", None, None
            if self.stop_reason and "done" in self.stop_reason:
                self.log.add("loop", f"Loop finished: {self.stop_reason}, {self.steps} robot runs")
            elif self.stop_reason and not self.stop_reason.startswith(("no robot", "mode is")):
                self.log.add("loop", f"Loop stopped: {self.stop_reason} after {self.steps} robot runs", level="warn")
            self.on_change()

    async def _step(self, t: TriggerShow) -> None:
        rid, s = t.robot, self.settings
        entry = {"round": self.round, "robot": rid, "started_at": time.time(), "result": None, "robot_ms": None}
        self.history = ([entry] + self.history)[:30]
        self._set("starting", rid)
        share = self.share_ms()
        entry["show_ms"] = share or sum(t.durations())
        try:
            await t.start("loop", show_ms=share)
        except TriggerError as exc:
            entry["result"] = f"skipped: {exc}"
            self.round_skipped[rid] = str(exc)
            self.log.add("loop", f"Round {self.round}: {rid} skipped: {exc}", robot=rid, level="warn")
            return
        self.steps += 1
        start = time.time()
        deadline = start + s.max_step_s
        self._set("show")
        while t.running:                                          # video (and start output) running
            await asyncio.sleep(POLL_S)
        show_end = time.time()
        result = "done"
        last = t.last or {}
        if last.get("error"):
            result = f"show ended: {last['error']}"
        elif s.wait_done and t.input and t.link.connected:
            self._set("waiting")
            name = signal_name(t.input)
            seen_on = False
            grace_end = None
            while True:
                now = time.time()
                v = self._fresh_signal(t, show_end)
                if v is True:
                    seen_on = True
                elif v is False:
                    if seen_on:
                        break                                     # robot finished
                    grace_end = grace_end or now + s.grace_s
                    if now >= grace_end:
                        break                                     # robot already done (or never started)
                if not t.link.connected:
                    result = "robot link lost while waiting"
                    break
                if now >= deadline:
                    result = f"{name} still ON after {s.max_step_s:.0f} s: moving on"
                    self.log.add("loop", f"Round {self.round}: {rid} {result}", robot=rid, level="warn")
                    break
                await asyncio.sleep(POLL_S)
        entry["robot_ms"] = round((time.time() - start) * 1000)
        entry["result"] = result
        self.round_done.append(rid)
        self.log.add("loop", f"Round {self.round}: {rid} {result} ({entry['robot_ms'] / 1000:.1f} s)", robot=rid,
                     level="info" if result == "done" else "warn")
        self.on_change()

    def snapshot(self) -> dict:
        ticked = [t.robot for t in self.order()]
        return {
            "running": self.running, "phase": self.phase, "phase_since": self.phase_since, "current": self.current,
            "round": self.round, "steps": self.steps, "started_by": self.started_by, "started_at": self.started_at,
            "order": ticked, "round_done": self.round_done, "round_skipped": self.round_skipped,
            "history": self.history[:12], "stop_reason": self.stop_reason, "settings": asdict(self.settings),
            "start_outputs": {t.robot: t.output for t in self.order()},
            "share_ms": self.share_ms(),
            # each ticked robot's video time in the loop and its playback speed
            "video_ms": {t.robot: (self.share_ms() or t.show_ms or sum(t.durations())) for t in self.order()},
            "video_rate": {t.robot: round(t.rate_for(self.share_ms() or t.show_ms), 4) for t in self.order()},
        }
