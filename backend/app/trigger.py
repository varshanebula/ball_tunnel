"""Trigger show (single-robot trial): one press starts the robot and the robot's screen at the same moment.

At t0 = press + lead_ms, all on the server clock (kiosk screens convert server time to their own clock):
  * the screen starts the show: the configured MP4 ([io_trigger] video) from its first frame, or else the 3D
    ball (enter → held → exit)
  * the robot program starts ([io_trigger] program: EXECUTE program,cycles), if one is configured
  * the output is switched ON ([io_trigger] output), if one is configured, and OFF when the screen show ends

The screen message is sent at the press with server_time = t0, so every screen already has it (and has the
video loaded) when t0 arrives. Before a program is started the robot STATUS must say REPEAT, motor power ON
and no program running; otherwise the press is refused. After the screen show the trigger waits for the
program to finish (program_max_s at most, then HOLD). Stop, errors and shutdown HOLD a running program and
switch the output OFF. Robot-side problems after t0 (refused EXECUTE, output not confirmed) never cut the
screen show short: they are logged and shown as a warning on the dashboard.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import time
import zlib
from typing import Callable

from .config import IoTriggerSettings, RelaySettings
from .events import EventLog
from .io_link import AsError, IoLink, IoUnavailable
from .media import mp4_duration_ms
from .screens import ScreenHub

PROGRAM_POLL_S = 0.3


class TriggerError(Exception):
    pass


def signal_name(n: int) -> str:
    if 1001 <= n <= 1960:
        return f"input {n - 1000}"
    if 2001 <= n <= 2960:
        return f"internal signal {n}"
    return f"output {n}"


class TriggerShow:
    def __init__(self, settings: IoTriggerSettings, link: IoLink, screens: ScreenHub, log: EventLog,
                 relay_settings: Callable[[], RelaySettings], on_change: Callable[[], None] = lambda: None):
        self.settings = settings
        self.link = link
        self.screens = screens
        self.log = log
        self.relay_settings = relay_settings
        self.on_change = on_change
        self.robot = settings.robot
        self.output = settings.output            # 0 = no output
        self.program = settings.program          # "" = no program
        self.video_ms = mp4_duration_ms(settings.video) if settings.video else None
        if settings.video and not self.video_ms:
            log.add("trigger", f"Could not read the length of {settings.video}; using 6 s", robot=self.robot,
                    level="warn")
            self.video_ms = 6000
        # how long the video shows and how fast it plays: stretch = whole video over video_length_s, cut = 1x
        self.show_ms = round(settings.video_length_s * 1000) if settings.video_length_s else self.video_ms
        self.rate = self.rate_for(self.show_ms)
        self._run_ms: int | None = None      # this run's show length when the run loop sets it (total ÷ robots)
        self._video_tag = ""
        if settings.video:
            with contextlib.suppress(OSError):
                st = os.stat(settings.video)
                self._video_tag = f"{zlib.crc32(f'{settings.video}|{st.st_mtime_ns}|{st.st_size}'.encode()):08x}"
        self._task: asyncio.Task | None = None
        self.phase = "idle"   # idle | scheduled | entering | grasping | exiting | playing | robot | stopping
        self.ball_id = 0
        self.runs = 0
        self.started_by: str | None = None
        self.t0: float | None = None
        self.ends_at: float | None = None
        self.timeline: dict[str, float] = {}
        self.last: dict | None = None
        self.input = settings.input              # signal whose OFF→ON starts the show; 0 = button only
        self.input_armed = bool(settings.input)  # operator can switch the input trigger off on the dashboard
        self.allowed: Callable[[], str | None] = lambda: None   # set by the app: reason a show may not start
        self.loop_owns: Callable[[], bool] = lambda: False      # set by the app: the run loop starts the shows
        self._input_edge: tuple[str, float] | None = None       # (source, estimated input change time)
        link.add_connected_hook(self._on_link_up)
        link.add_input_hook(self._on_input)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def video_url(self) -> str | None:
        if not self.settings.video:
            return None
        return f"/media/trigger/{self.robot}.mp4?v={self._video_tag}"

    def rate_for(self, show_ms: int | None) -> float:
        """Video playback speed for a show of show_ms: stretch fills it with the whole video, cut plays at 1x."""
        if not self.video_ms or not show_ms or self.settings.video_fit != "stretch":
            return 1.0
        return min(16.0, max(1 / 16, self.video_ms / show_ms))

    def durations(self, show_ms: int | None = None) -> tuple[int, int, int]:
        """(enter, hold, exit) of the screen show; with a video: (0, video length, 0). show_ms overrides the
        robot's own video length (run loop: total ÷ robots)."""
        if show_ms is None and self.running:
            show_ms = self._run_ms
        if self.video_ms:
            return 0, show_ms or self.show_ms, 0
        r = self.relay_settings()
        if show_ms:
            return r.enter_ms, max(300, show_ms - r.enter_ms - r.exit_ms), r.exit_ms
        return r.enter_ms, self.settings.grasp_ms or r.grasp_ms, r.exit_ms

    # ------------------------------------------------------------------ control
    def set_input_armed(self, armed: bool, actor: str) -> None:
        if not self.input:
            raise TriggerError("no input trigger configured ([io_trigger] input)")
        if armed != self.input_armed:
            self.input_armed = armed
            self.log.add("trigger", f"Auto start on {signal_name(self.input)} {'ON' if armed else 'OFF'} (by {actor})",
                         robot=self.robot, level="info" if armed else "warn")
            self.on_change()

    async def _on_input(self, n: int, on: bool, at: float) -> None:
        """A watched robot signal changed. The trigger signal going OFF→ON starts the show (like the button)."""
        if n != self.input or not on or self.loop_owns():
            return                    # while the run loop runs, the signal only tells the loop the robot is busy
        name = signal_name(n)
        why = None
        if not self.input_armed:
            why = "auto start is switched off on the dashboard"
        elif self.running:
            why = "a show is already running"
        else:
            why = self.allowed()
        if why:
            self.log.add("trigger", f"Robot {name} ON ignored: {why}", robot=self.robot, level="warn")
            return
        self._input_edge = (f"robot {name}", at)
        try:
            await self.start(f"robot {name}")
        except TriggerError as exc:
            self.log.add("trigger", f"Robot {name} ON ignored: {exc}", robot=self.robot, level="warn")
        finally:
            self._input_edge = None

    async def start(self, actor: str, show_ms: int | None = None) -> dict:
        """show_ms: this run's show length instead of the robot's own video length (the run loop's equal share)."""
        if self.running:
            raise TriggerError("a trigger show is already running")
        if not self.link.connected:
            raise TriggerError(f"robot IO not connected ({self.link.endpoint}: {self.link.detail})")
        if self.program:
            try:
                st = await self.link.status()
            except (IoUnavailable, AsError) as exc:
                raise TriggerError(f"could not read the robot status: {exc}") from exc
            if not st["ready"]:
                raise TriggerError(f"robot not ready to run {self.program}: {st['why']}")
        screens = len(self.screens.for_robot(self.robot))
        if not screens:
            self.log.add("trigger", f"No kiosk screen connected for {self.robot}: nothing will show on its screen",
                         robot=self.robot, level="warn")
        self.started_by = actor
        edge = self._input_edge
        self._run_ms = show_ms
        self._task = asyncio.create_task(self._run(actor, screens, edge), name=f"trigger-show-{self.robot}")
        await asyncio.sleep(0)
        return self.snapshot()

    async def stop(self, actor: str, reason: str = "stopped by operator") -> None:
        task = self._task
        if task and not task.done():
            self.log.add("trigger", f"Trigger show stopped by {actor}: {reason}", robot=self.robot, level="warn")
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _on_link_up(self) -> None:
        """Safety after (re)connect: our output must not be left ON while no show is running."""
        if self.running or not self.output:
            return
        if self.link.outputs.get(self.output):
            self.log.add("trigger", f"Output {self.output} found ON after the IO link came up with no show "
                         "running; switching it OFF", robot=self.robot, level="warn")
            with contextlib.suppress(Exception):
                await self.link.set_output(self.output, False)

    # ------------------------------------------------------------------ show
    async def _screen(self, msg: dict) -> None:
        await self.screens.send(self.robot, {"robot": self.robot, **msg})

    async def _ball(self, action: str, at: float, duration_ms: int) -> None:
        await self._screen({"type": "ball", "action": action, "ball": self.ball_id, "duration_ms": duration_ms,
                            "server_time": at})

    async def _video(self, action: str, at: float) -> None:
        await self._screen({"type": "video", "action": action, "url": self.video_url, "run": self.runs,
                            "duration_ms": self.durations()[1], "video_ms": self.video_ms,
                            "rate": self.rate_for(self.durations()[1]),
                            "fit": self.settings.video_fit, "server_time": at})

    @staticmethod
    async def _until(t: float) -> None:
        await asyncio.sleep(max(0.0, t - time.time()))

    def _set_phase(self, phase: str) -> None:
        self.phase = phase
        self.on_change()

    async def _watch_program(self, started: float) -> float:
        """Polls STATUS until the program is no longer running; returns how long it ran (s)."""
        while True:
            await asyncio.sleep(PROGRAM_POLL_S)
            st = await self.link.status()
            if not st["running"]:
                return time.time() - started

    async def _run(self, actor: str, screens: int, edge: tuple[str, float] | None = None) -> None:
        enter, hold, exit_ = self.durations()
        video = bool(self.video_ms)
        self.ball_id += 1
        self.runs += 1
        now = time.time()
        t0 = now + self.settings.lead_ms / 1000
        t_grasp, t_exit = t0 + enter / 1000, t0 + (enter + hold) / 1000
        t_end = t_exit + exit_ / 1000
        self.t0, self.ends_at = t0, t_end
        self.timeline = {"start": t0, "end": t_end} if video else \
            {"enter": t0, "grasp": t_grasp, "exit": t_exit, "end": t_end}
        result: dict = {"run": self.runs, "by": actor, "pressed_at": now, "t0": t0, "screens": screens,
                        "output": self.output, "program": self.program or None,
                        "video": os.path.basename(self.settings.video) if video else None,
                        "ok": False, "error": None, "warning": None,
                        "source": edge[0] if edge else "button", "show_ms": enter + hold + exit_,
                        "rate": round(self.rate_for(hold), 4) if video else None}
        if edge:   # how long after the input went ON the show starts (input read interval + lead_ms)
            result["input_at"] = edge[1]
            result["reaction_ms"] = round((t0 - edge[1]) * 1000)
        warnings: list[str] = []

        def warn(msg: str) -> None:
            warnings.append(msg)
            result["warning"] = "; ".join(warnings)
            self.log.add("trigger", f"Trigger #{self.runs}: {msg}", robot=self.robot, level="warn")

        self.last = result
        self.link.hold_polling = True
        output_on = False
        watcher: asyncio.Task | None = None
        what = [f"{os.path.basename(self.settings.video)} on {self.robot}" if video else f"ball on {self.robot}"]
        if self.program:
            what.append(f"robot program {self.program}")
        if self.output:
            what.append(f"output {self.output} ON")
        self.log.add("trigger", f"Trigger #{self.runs} by {actor}: {', '.join(what)} in {self.settings.lead_ms} "
                     f"ms, show {(enter + hold + exit_) / 1000:.2f} s", robot=self.robot)
        try:
            self._set_phase("scheduled")
            if video:
                await self._video("play", t0)
            else:
                await self._ball("enter", t0, enter)
            await self._until(t0)
            self._set_phase("playing" if video else "entering")
            if self.program:
                try:
                    sent = await self.link.execute(self.program, self.settings.program_cycles)
                    result["program_sent_ms"] = round((sent - t0) * 1000, 1)
                    watcher = asyncio.create_task(self._watch_program(sent), name="trigger-program")
                except (IoUnavailable, AsError) as exc:   # the screen show still plays
                    warn(f"robot program {self.program} could not be started: {exc}")
            if self.output:
                try:
                    w = await self.link.set_output(self.output, True)
                    output_on = True
                    result.update(on_sent_ms=round((w["sent_at"] - t0) * 1000, 1),
                                  on_confirmed_ms=round((w["confirmed_at"] - t0) * 1000, 1),
                                  on_readback=w["readback"])
                    if w["readback"] is not True:
                        warn(f"output {self.output} did not read back ON (read {w['readback']}); something on "
                             "the controller, e.g. a running program, is holding it")
                except (IoUnavailable, AsError) as exc:
                    warn(f"output {self.output} could not be switched ON: {exc}")
            if not video:
                await self._until(t_grasp)
                self._set_phase("grasping")
                await self._ball("grasp", t_grasp, hold)
                await self._until(t_exit)
                self._set_phase("exiting")
                await self._ball("exit", t_exit, exit_)
            await self._until(t_end)
            if output_on:
                w = await self.link.set_output(self.output, False)
                output_on = False
                result.update(off_sent_ms=round((w["sent_at"] - t_end) * 1000, 1), off_readback=w["readback"])
                if w["readback"] is not False:
                    warn(f"output {self.output} did not read back OFF (read {w['readback']})")
            if watcher:
                self._set_phase("robot")
                left = t0 + self.settings.program_max_s - time.time()
                try:
                    ran = await asyncio.wait_for(asyncio.shield(watcher), max(0.1, left))
                    result["program_ms"] = round(ran * 1000)
                except asyncio.TimeoutError:
                    warn(f"robot program {self.program} still running after {self.settings.program_max_s:.0f} "
                         "s; holding it")
                    with contextlib.suppress(Exception):
                        await self.link.hold()
                except (IoUnavailable, AsError) as exc:
                    warn(f"lost track of robot program {self.program}: {exc}")
            result["ok"] = not warnings
            if warnings:
                self.log.add("trigger", f"Trigger #{self.runs} done: screen show played, robot side not "
                             "confirmed: " + "; ".join(warnings), robot=self.robot, level="warn")
            else:
                parts = []
                if "program_ms" in result:
                    parts.append(f"{self.program} started {result['program_sent_ms']:+.0f} ms from the show "
                                 f"start, ran {result['program_ms'] / 1000:.1f} s")
                if "on_sent_ms" in result:
                    parts.append(f"output {self.output} ON {result['on_sent_ms']:+.0f} ms, confirmed ON and OFF")
                self.log.add("trigger", f"Trigger #{self.runs} done" + (": " + "; ".join(parts) if parts else ""),
                             robot=self.robot)
        except asyncio.CancelledError:
            result["error"] = "stopped"
            with contextlib.suppress(Exception):
                await (self._video("stop", time.time()) if video else self._ball("fade", time.time(), 300))
            raise
        except (TriggerError, IoUnavailable, AsError, ValueError) as exc:
            result["error"] = str(exc)
            self.log.add("trigger", f"Trigger #{self.runs} aborted: {exc}", robot=self.robot, level="error")
            with contextlib.suppress(Exception):
                await (self._video("stop", time.time()) if video else self._ball("fade", time.time(), 300))
        finally:
            if watcher and not watcher.done():          # stopped / failed while the robot program runs
                watcher.cancel()
                try:
                    await self.link.hold()
                    result["program_held"] = True
                    self.log.add("trigger", f"Robot program {self.program} HELD", robot=self.robot, level="warn")
                except Exception as exc:  # noqa: BLE001
                    self.log.add("trigger", f"Robot program {self.program} could not be held: {exc}",
                                 robot=self.robot, level="error")
            if output_on:
                self.phase = "stopping"
                try:
                    w = await self.link.set_output(self.output, False)
                    result["off_readback"] = w["readback"]
                except Exception as exc:  # noqa: BLE001
                    result["error"] = (result["error"] or "") + f"; output {self.output} could not be switched " \
                                      f"OFF: {exc}"
                    self.log.add("trigger", f"Output {self.output} could not be switched OFF: {exc}. It is "
                                 "switched OFF when the IO link comes back.", robot=self.robot, level="error")
            self.link.hold_polling = False
            self.phase = "idle"
            self.t0 = self.ends_at = None
            self.on_change()

    def snapshot(self) -> dict:
        enter, hold, exit_ = self.durations()
        return {
            "enabled": True, "robot": self.robot, "output": self.output, "lead_ms": self.settings.lead_ms,
            "program": self.program or None, "program_cycles": self.settings.program_cycles,
            "video": {"url": self.video_url, "name": os.path.basename(self.settings.video),
                      "path": self.settings.video, "duration_ms": self.video_ms, "show_ms": self.show_ms,
                      "rate": round(self.rate, 4), "fit": self.settings.video_fit} if self.video_ms else None,
            "host": self.settings.host,
            "durations_ms": {"enter": enter, "grasp": hold, "exit": exit_, "total": enter + hold + exit_},
            "running": self.running, "phase": self.phase, "runs": self.runs, "started_by": self.started_by,
            "t0": self.t0, "ends_at": self.ends_at, "timeline": self.timeline if self.running else {},
            "screens": len(self.screens.for_robot(self.robot)), "last": self.last, "link": self.link.snapshot(),
            "input": self.input or None, "input_armed": self.input_armed,
            "input_state": self.link.signal(self.input) if self.input else None,
            "input_name": signal_name(self.input) if self.input else None,
            "loop_running": self.loop_owns(),
        }
