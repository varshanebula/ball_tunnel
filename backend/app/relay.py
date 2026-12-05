"""Ball relay scheduler.

One virtual ball travels R1 → R5 across the robots that are available, entering every screen
from the LEFT and leaving through the RIGHT. Ownership is exclusive and is only transferred on
confirmed controller events:

  holder: enter (screen) → grasp period (screen timer) → THROW command
          → ACK → RELEASE event (confirmed)  → ball leaves the screen, holder gives up ownership
  target: CATCH command → ACK → CATCH event (confirmed) → target becomes the new holder

Timeouts never count as success: a missing ACK / RELEASE / CATCH aborts the pass, faults the
robot concerned (the manager does that for ACK/DONE timeouts) and the ball is dropped.
Every pass is persisted in relay_passes; the current owner in relay_state.

The relay only runs when enabled by the application (mode rules are enforced in main.py).
It is never re-enabled automatically after a restart.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import asdict, dataclass, replace
from typing import Callable

from .config import Config, RelaySettings
from .controllers import Command
from .events import EventLog
from .manager import (CommandHandle, CommandRejected, CommandTimeout, CommunicationLost, RobotStateManager,
                      TransitionError)
from .models import RobotState
from .screens import ScreenHub
from .storage import Storage

PASS_ERRORS = (TransitionError, CommandRejected, CommandTimeout, CommunicationLost)


@dataclass
class RelayStatus:
    enabled: bool = False
    phase: str = "stopped"   # stopped idle entering grasping throwing flight respawn
    owner: str | None = None
    target: str | None = None
    ball_id: int = 0
    pass_id: str | None = None
    passes: int = 0
    balls: int = 0
    aborted: int = 0
    grasp_ends_at: float | None = None
    flight_ends_at: float | None = None
    last_pass: dict | None = None
    last_abort: str | None = None
    eligible: tuple[str, ...] = ()
    started_by: str | None = None
    stop_reason: str | None = None


class BallRelay:
    def __init__(self, config: Config, manager: RobotStateManager, screens: ScreenHub, storage: Storage,
                 log: EventLog, on_change: Callable[[], None] | None = None):
        self.config = config
        self.settings: RelaySettings = config.relay
        self.manager = manager
        self.screens = screens
        self.storage = storage
        self.log = log
        self.on_change = on_change or (lambda: None)
        self.status = RelayStatus()
        self.release_requests: set[str] = set()   # robots the automation wants back (to lower them)
        self._task: asyncio.Task | None = None
        self._owner_catch: CommandHandle | None = None

    # ------------------------------------------------------------------ lifecycle
    def recover(self) -> None:
        """At start-up: the ball is virtual; any stored ownership is void after a restart."""
        st = self.storage.get_relay_state()
        self.status.ball_id = st["ball_id"]
        n = self.storage.abort_open_passes("app restarted during the pass")
        if st["owner"] or n:
            self.log.add("recovery", f"Relay ownership cleared after restart (owner was {st['owner'] or 'none'}, "
                         f"{n} open pass(es) aborted). Relay stays OFF until an operator starts it.", level="warn")
        self.storage.set_relay_state(self.status.ball_id, None)

    async def enable(self, actor: str) -> None:
        if self.status.enabled:
            return
        self.status.enabled = True
        self.status.started_by = actor
        self.status.stop_reason = None
        self.manager.set_relay_active(True, actor)
        self.log.add("relay", f"Ball relay started by {actor}")
        self._task = asyncio.create_task(self._loop(), name="relay")
        self._changed()

    async def disable(self, actor: str, reason: str) -> None:
        if not self.status.enabled:
            return
        self.status.enabled = False
        self.status.stop_reason = reason
        await self._cancel_task()
        await self._drop_ball(f"relay stopped: {reason}")
        self._abort_pass(f"relay stopped: {reason}")
        self.status.phase = "stopped"
        self.manager.set_relay_active(False, actor)
        self.log.add("relay", f"Ball relay stopped by {actor}: {reason}")
        self._changed()

    async def stop(self) -> None:
        await self._cancel_task()

    async def _cancel_task(self) -> None:
        task, self._task = self._task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def update_settings(self, **kw) -> RelaySettings:
        allowed = {k: int(v) for k, v in kw.items() if v is not None and k in ("grasp_ms",)}
        if "grasp_ms" in allowed and not 1000 <= allowed["grasp_ms"] <= 20000:
            raise ValueError("grasp_ms must be between 1000 and 20000")
        self.settings = replace(self.settings, **allowed)
        self.log.add("relay", f"Settings changed: {allowed}")
        self._changed()
        return self.settings

    # ------------------------------------------------------------------ eligibility
    def _screen_ok(self, rid: str) -> bool:
        return not self.settings.require_screen or bool(self.screens.for_robot(rid))

    def _available(self, rid: str) -> bool:
        r = self.manager.robots[rid]
        return (r.state == RobotState.RELAY and r.link_up and not r.verifying and self._screen_ok(rid)
                and rid not in self.release_requests)

    def eligible(self) -> list[str]:
        """Robots that may receive the ball (no command open)."""
        return [r.id for r in self.manager.ordered() if self._available(r.id) and r.in_flight is None]

    def _owner_ok(self, rid: str) -> bool:
        r = self.manager.robots[rid]
        ok_cmd = r.in_flight is None or (self._owner_catch is not None and r.in_flight is self._owner_catch)
        return r.state == RobotState.RELAY and r.link_up and not r.verifying and self._screen_ok(rid) and ok_cmd

    def _next_after(self, rid: str) -> str | None:
        order = [r.id for r in self.manager.ordered()]
        ok = set(self.eligible())
        return next((x for x in order[order.index(rid) + 1:] if x in ok), None)

    def _skipped_between(self, a: str, b: str) -> list[str]:
        order = [r.id for r in self.manager.ordered()]
        return order[order.index(a) + 1:order.index(b)]

    # ------------------------------------------------------------------ helpers
    def _changed(self) -> None:
        self.status.eligible = tuple(self.eligible())
        self.on_change()

    def _set_owner(self, rid: str | None) -> None:
        self.status.owner = rid
        self.storage.set_relay_state(self.status.ball_id, rid)
        self.manager.set_ball(rid)
        self._changed()

    async def _screen(self, robot_id: str, action: str, duration_ms: int = 0) -> None:
        await self.screens.send(robot_id, {"type": "ball", "action": action, "robot": robot_id,
                                           "ball": self.status.ball_id, "duration_ms": duration_ms,
                                           "server_time": time.time()})

    async def _drop_ball(self, reason: str) -> None:
        owner = self.status.owner
        if owner:
            await self._screen(owner, "fade", 400)
            self.log.add("relay", f"Ball {self.status.ball_id} dropped on {owner} ({reason})", robot=owner,
                         level="warn")
        self.status.target = None
        self.status.grasp_ends_at = None
        self.status.flight_ends_at = None
        self._owner_catch = None
        self._set_owner(None)

    def _abort_pass(self, reason: str) -> None:
        if self.status.pass_id:
            self.storage.update_pass(self.status.pass_id, outcome="ABORTED", detail=reason)
            self.status.pass_id = None
            self.status.aborted += 1
            self.status.last_abort = reason
            self.log.add("relay", f"Pass aborted: {reason}", level="warn")

    async def _hold(self, seconds: float, rid: str, stop_on_release_request: bool = False) -> bool | None:
        """Wait; False if rid stops being a valid owner, None if a release was requested, True otherwise."""
        end = time.monotonic() + seconds
        while True:
            if not self._owner_ok(rid):
                return False
            if stop_on_release_request and rid in self.release_requests:
                return None
            left = end - time.monotonic()
            if left <= 0:
                return True
            await asyncio.sleep(min(0.05, left))

    # ------------------------------------------------------------------ main loop
    async def _loop(self) -> None:
        st = self.status
        fresh = False  # the current owner still has to show the ball entering
        try:
            while st.enabled:
                # ---- make sure somebody owns the ball
                if st.owner is None or not self._owner_ok(st.owner):
                    if st.owner:
                        await self._drop_ball("owner no longer available")
                    candidates = self.eligible()
                    if not candidates:
                        st.phase = "idle"
                        self._changed()
                        await asyncio.sleep(0.25)
                        continue
                    st.ball_id += 1
                    st.balls += 1
                    self._set_owner(candidates[0])
                    self.log.add("relay", f"Ball {st.ball_id} starts on {st.owner}", robot=st.owner)
                    fresh = True
                owner = st.owner

                # ---- enter from the left (screen animation)
                if fresh:
                    st.phase = "entering"
                    self._changed()
                    await self._screen(owner, "enter", self.settings.enter_ms)
                    if await self._hold(self.settings.enter_ms / 1000, owner) is False:
                        await self._drop_ball("owner left during entry")
                        continue
                    fresh = False

                # ---- grasp period; cut short if the automation needs this robot (finish the relay action)
                st.phase = "grasping"
                st.grasp_ends_at = time.time() + self.settings.grasp_ms / 1000
                self._changed()
                await self._screen(owner, "grasp", self.settings.grasp_ms)
                held = await self._hold(self.settings.grasp_ms / 1000, owner, stop_on_release_request=True)
                st.grasp_ends_at = None
                if held is False:
                    await self._drop_ball("owner left during grasp")
                    continue

                # ---- the owner's CATCH program must be finished before it can THROW
                if self._owner_catch is not None:
                    try:
                        await self._owner_catch.wait_done(self.config.controllers.done_timeout_s["CATCH"] + 1)
                    except (asyncio.TimeoutError, *PASS_ERRORS):
                        await self._drop_ball("CATCH program did not finish")
                        continue
                    self._owner_catch = None

                # ---- throw
                target = self._next_after(owner)
                skipped = self._skipped_between(owner, target) if target else []
                st.target = target
                st.phase = "throwing"
                st.pass_id = self.storage.start_pass(st.ball_id, owner, target, skipped)
                self._changed()
                try:
                    throw = await self.manager.execute(owner, Command.THROW, "relay", "relay")
                    self.storage.update_pass(st.pass_id, throw_command=throw.command_id)
                    await throw.wait_event("RELEASE", self.config.controllers.release_timeout_s)
                except CommandTimeout as exc:
                    if self.manager.robots[owner].in_flight is not None:
                        self.manager.raise_fault(owner, "timeout", str(exc))
                    self._abort_pass(f"{owner}: {exc}")
                    await self._drop_ball("no RELEASE confirmation")
                    continue
                except PASS_ERRORS as exc:
                    self._abort_pass(f"{owner}: THROW failed: {exc}")
                    await self._drop_ball("THROW failed")
                    await asyncio.sleep(0.5)
                    continue
                released_at = time.monotonic()
                self.storage.update_pass(st.pass_id, released_at=time.time())
                await self._screen(owner, "exit", self.settings.exit_ms)
                self.log.add("relay", f"RELEASE confirmed on {owner}" + (f" → {target}" if target else
                                                                         " → out of the tunnel"), robot=owner)
                self._set_owner(None)  # ball is in the air: nobody owns it

                if target is None:
                    self.storage.update_pass(st.pass_id, outcome="EXITED")
                    st.pass_id = None
                    st.target = None
                    st.phase = "respawn"
                    self._changed()
                    await asyncio.sleep(self.settings.respawn_ms / 1000)
                    continue

                # ---- off-screen flight; the target must CONFIRM the catch
                st.phase = "flight"
                flight_ms = min(self.settings.flight_max_ms,
                                self.settings.flight_min_ms + self.settings.flight_per_skip_ms * len(skipped))
                st.flight_ends_at = time.time() + flight_ms / 1000
                self._changed()
                if target not in self.eligible():
                    self._abort_pass(f"{target} became unavailable before CATCH")
                    st.target = None
                    st.flight_ends_at = None
                    continue
                try:
                    catch = await self.manager.execute(target, Command.CATCH, "relay", "relay")
                    self.storage.update_pass(st.pass_id, catch_command=catch.command_id)
                    await catch.wait_event("CATCH", self.settings.flight_max_ms / 1000
                                           + self.config.controllers.catch_timeout_s)
                except CommandTimeout as exc:
                    if self.manager.robots[target].in_flight is not None:
                        self.manager.raise_fault(target, "timeout", str(exc))
                    self._abort_pass(f"{target}: {exc}")
                    st.target = None
                    st.flight_ends_at = None
                    continue
                except PASS_ERRORS as exc:
                    self._abort_pass(f"{target}: CATCH failed: {exc}")
                    st.target = None
                    st.flight_ends_at = None
                    continue
                # show at least the minimum flight time on screen
                remaining = flight_ms / 1000 - (time.monotonic() - released_at)
                if remaining > 0:
                    await asyncio.sleep(remaining)
                st.flight_ends_at = None
                st.passes += 1
                st.last_pass = {"pass_id": st.pass_id, "from": owner, "to": target, "skipped": skipped,
                                "flight_ms": flight_ms, "t": time.time()}
                self.storage.update_pass(st.pass_id, outcome="CAUGHT", caught_at=time.time())
                st.pass_id = None
                st.target = None
                self._owner_catch = catch
                self._set_owner(target)
                self.log.add("relay", f"CATCH confirmed: {owner} → {target}"
                             + (f" (skipped {', '.join(skipped)})" if skipped else ""), robot=target)
                fresh = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never let the relay die silently
            self.log.add("relay", f"Relay stopped by internal error: {exc!r}", level="error")
            self._abort_pass(f"internal error: {exc!r}")
            st.enabled = False
            st.phase = "stopped"
            st.stop_reason = f"internal error: {exc!r}"
            self.manager.set_relay_active(False)
            self._changed()

    def snapshot(self) -> dict:
        d = asdict(self.status)
        d["eligible"] = list(self.status.eligible)
        d["release_requests"] = sorted(self.release_requests)
        d["settings"] = asdict(self.settings)
        return d
