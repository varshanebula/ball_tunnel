"""Central robot state manager: the single authority for robot state.

Principles
  * A physical state is only ever derived from the controller: ACK, DONE, RELEASE, CATCH,
    or a STATUS read. Elapsed time is used for timeouts only, never as proof of success.
  * One command in flight per robot. A second command is rejected (duplicate prevention).
  * Every controller event is validated: it must belong to the current controller session,
    carry a strictly increasing sequence number, and match the in-flight command. Anything
    else is persisted with accepted = 0 and a reject reason (stale-event rejection).
  * After start-up, a link loss or a fault, a robot is unavailable until its controller
    STATUS has been read and reconciled. Nothing is ever moved automatically to recover.
"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Callable

from .config import Config, RobotConfig
from .controllers import (Command, ControllerEvent, ControllerStatus, ControllerUnavailable, Pose,
                          RobotController)
from .events import EventLog
from .models import ACTIVITY, OperatingMode, RobotState, can_transition
from .storage import Storage, new_id

S = RobotState


class TransitionError(Exception):
    """A request that is not allowed in the robot's current state."""


class CommandRejected(Exception):
    """The controller answered NAK."""


class CommandTimeout(Exception):
    """No ACK / event / DONE within the configured time. The physical outcome is unknown."""


class CommunicationLost(Exception):
    """The controller link dropped while the command was open. The physical outcome is unknown."""


class DuplicateRequest(Exception):
    def __init__(self, record: dict):
        super().__init__(f"request {record.get('request_id')} already processed as command {record['command_id']}")
        self.record = record


def _quiet_future() -> asyncio.Future:
    fut = asyncio.get_running_loop().create_future()
    fut.add_done_callback(lambda f: f.cancelled() or f.exception())  # mark exception as retrieved
    return fut


@dataclass
class CommandHandle:
    command_id: str
    robot_id: str
    command: Command
    source: str
    actor: str
    status: str = "PENDING"
    acked: asyncio.Future = field(default_factory=_quiet_future)
    done: asyncio.Future = field(default_factory=_quiet_future)
    events: dict = field(default_factory=lambda: {"RELEASE": _quiet_future(), "CATCH": _quiet_future()})
    watchdog: asyncio.Task | None = None

    async def wait_event(self, kind: str, timeout: float) -> dict:
        try:
            return await asyncio.wait_for(asyncio.shield(self.events[kind]), timeout)
        except asyncio.TimeoutError as exc:
            raise CommandTimeout(f"no {kind} for {self.command.value} ({self.command_id}) within {timeout:.1f}s") from exc

    async def wait_done(self, timeout: float | None = None) -> dict:
        return await asyncio.wait_for(asyncio.shield(self.done), timeout)

    def fail_all(self, exc: Exception) -> None:
        for fut in (self.acked, self.done, *self.events.values()):
            if not fut.done():
                fut.set_exception(exc)


@dataclass
class Robot:
    cfg: RobotConfig
    state: RobotState = RobotState.OFFLINE
    since: float = field(default_factory=time.time)
    reason: str = "start-up: controller status not yet read"
    activity: str = ACTIVITY[RobotState.OFFLINE]
    link_up: bool = False
    session: str | None = None
    last_seq: int = -1
    pose: str = Pose.UNKNOWN.value
    fault: str | None = None
    maintenance: bool = False
    last_status: dict | None = None
    status_read_at: float | None = None
    last_known: dict | None = None
    in_flight: CommandHandle | None = None
    verifying: bool = False
    has_ball: bool = False
    endpoint: str = ""
    counts: dict = field(default_factory=lambda: {"commands": 0, "throws": 0, "catches": 0, "faults": 0,
                                                  "rejected_events": 0})

    @property
    def id(self) -> str:
        return self.cfg.id

    def snapshot(self) -> dict:
        f = self.in_flight
        return {
            "id": self.id, "phase": self.cfg.phase, "cpu": self.cfg.cpu, "ip": self.cfg.ip,
            "endpoint": self.endpoint, "state": self.state.value, "since": self.since, "reason": self.reason,
            "activity": self.activity, "link_up": self.link_up, "session": self.session, "pose": self.pose,
            "fault": self.fault, "maintenance": self.maintenance, "verifying": self.verifying,
            "last_status": self.last_status, "status_read_at": self.status_read_at,
            "last_known": self.last_known, "has_ball": self.has_ball, "counts": dict(self.counts),
            "in_flight": None if f is None else {"command_id": f.command_id, "command": f.command.value,
                                                 "status": f.status, "source": f.source},
        }


# Which states each command may be issued from (mode rules live in modes.py)
COMMAND_FROM: dict[Command, set[RobotState]] = {
    Command.PRESENT: {S.HOME, S.RELAY, S.MAINTENANCE},
    Command.RAISE: {S.PRESENTING, S.MAINTENANCE},
    Command.HOME: {S.HOME, S.FAULT, S.MAINTENANCE},
    Command.THROW: {S.RELAY, S.HOME},
    Command.CATCH: {S.RELAY, S.HOME},
}


class RobotStateManager:
    def __init__(self, config: Config, controllers: dict[str, RobotController], storage: Storage, log: EventLog,
                 mode_getter: Callable[[], OperatingMode] = lambda: OperatingMode.COMMISSIONING,
                 on_change: Callable[[], None] | None = None):
        self.config = config
        self.controllers = controllers
        self.storage = storage
        self.log = log
        self.mode_getter = mode_getter
        self.on_change = on_change or (lambda: None)
        self.robots: dict[str, Robot] = {r.id: Robot(r) for r in config.robots}
        for r in self.robots.values():
            r.endpoint = getattr(controllers.get(r.id), "endpoint", "")
        self.relay_active = False
        self._locks = {rid: asyncio.Lock() for rid in self.robots}
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ lifecycle
    def ordered(self) -> list[Robot]:
        return sorted(self.robots.values(), key=lambda r: r.cfg.phase)

    def get(self, robot_id: str) -> Robot:
        if robot_id not in self.robots:
            raise KeyError(robot_id)
        return self.robots[robot_id]

    async def start(self) -> None:
        """Restart recovery: show stored state as 'last known', close open commands, wait for links."""
        stored = self.storage.load_robots()
        for r in self.ordered():
            prev = stored.get(r.id)
            if prev:
                r.last_known = {"state": prev["state"], "since": prev["since"], "reason": prev["reason"],
                                "pose": prev["pose"], "fault": prev["fault"]}
                r.maintenance = prev["state"] == S.MAINTENANCE.value
            self._persist(r)
        abandoned = self.storage.open_commands()
        for c in abandoned:
            self.storage.update_command(c["command_id"], status="ABANDONED", completed_at=time.time(),
                                        detail="app restarted while the command was open; outcome unknown")
            self.log.add("recovery", f"Command {c['name']} ({c['command_id'][:8]}) was open at shutdown: marked "
                         "ABANDONED, physical outcome will be read from the controller", robot=c["robot_id"],
                         level="warn", command_id=c["command_id"])
        for rid, ctl in self.controllers.items():
            ctl.set_listener(self._on_event)
        for ctl in self.controllers.values():
            await ctl.start()

    async def stop(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        for t in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        for r in self.robots.values():
            if r.in_flight and r.in_flight.watchdog:
                r.in_flight.watchdog.cancel()
        for ctl in self.controllers.values():
            await ctl.stop()

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    # ------------------------------------------------------------------ state
    def _persist(self, r: Robot) -> None:
        self.storage.save_robot(r.id, r.state.value, r.since, r.reason, r.pose, r.fault, r.link_up, r.last_status)

    def _transition(self, r: Robot, new: RobotState, reason: str, actor: str = "system", level: str = "info") -> None:
        if r.state == new:
            r.reason = reason
            self._persist(r)
            return
        if not can_transition(r.state, new):
            raise TransitionError(f"{r.id}: {r.state.value} → {new.value} is not allowed")
        old = r.state
        r.state = new
        r.since = time.time()
        r.reason = reason
        r.activity = ACTIVITY[new] if new != S.FAULT else f"Fault: {r.fault}"
        if new != S.RELAY:
            r.has_ball = False
        self.storage.add_state_history(r.id, old.value, new.value, reason, actor, r.since)
        self._persist(r)
        self.log.add("state", f"{old.value} → {new.value} ({reason})", robot=r.id, level=level,
                     old=old.value, new=new.value, actor=actor)
        self.on_change()

    def _settle_up(self, r: Robot, reason: str, actor: str = "system") -> None:
        """Robot verified at home: HOME, RELAY (relay running) or MAINTENANCE (flagged)."""
        if r.maintenance:
            if r.state != S.MAINTENANCE:
                self._transition(r, S.MAINTENANCE, reason, actor)
            return
        if r.state != S.HOME:
            self._transition(r, S.HOME, reason, actor)
        if self.relay_active and r.link_up and r.in_flight is None:
            self._transition(r, S.RELAY, "relay is running", actor)

    def raise_fault(self, robot_id: str, source: str, message: str, command_id: str | None = None,
                    actor: str = "system") -> None:
        r = self.get(robot_id)
        r.fault = message
        r.counts["faults"] += 1
        self.storage.add_fault(r.id, source, message, command_id)
        h = r.in_flight
        if h is not None:
            self._close_command(r, "FAILED", message, CommandTimeout(message) if source == "timeout"
                                else CommandRejected(message))
        if not r.link_up and r.state in (S.OFFLINE, S.COMMUNICATION_LOST):
            self.log.add("fault", f"{message} (robot already {r.state.value})", robot=r.id, level="error")
            self._persist(r)
            return
        if r.state == S.FAULT:
            r.activity = f"Fault: {message}"
            self._persist(r)
            self.log.add("fault", message, robot=r.id, level="error")
            self.on_change()
            return
        self._transition(r, S.FAULT, message, actor, level="error")

    # ------------------------------------------------------------------ commands
    def find_request(self, request_id: str | None) -> dict | None:
        return self.storage.command_by_request(request_id) if request_id else None

    async def execute(self, robot_id: str, command: Command, source: str, actor: str,
                      request_id: str | None = None) -> CommandHandle:
        """Send one command and wait for its ACK. Returns the handle; DONE/events arrive later."""
        r = self.get(robot_id)
        async with self._locks[r.id]:
            if request_id:
                prev = self.storage.command_by_request(request_id)
                if prev:
                    raise DuplicateRequest(prev)
            if not r.link_up:
                raise TransitionError(f"{r.id}: no controller link")
            if r.verifying:
                raise TransitionError(f"{r.id}: controller status is being verified")
            if r.in_flight is not None:
                raise TransitionError(f"{r.id}: busy with {r.in_flight.command.value} "
                                      f"({r.in_flight.command_id[:8]}, {r.in_flight.status})")
            if r.state not in COMMAND_FROM[command]:
                raise TransitionError(f"{r.id}: {command.value} not allowed in {r.state.value}")
            if r.state == S.FAULT and command is Command.HOME:
                fresh = r.status_read_at is not None and r.status_read_at >= r.since
                if not fresh or not r.last_status or r.last_status.get("error") or r.last_status.get("estop"):
                    raise TransitionError(f"{r.id}: clear the fault first (needs a status read after the fault "
                                          "showing no controller error)")
            if command in (Command.THROW, Command.CATCH) and r.state == S.RELAY and source != "relay":
                raise TransitionError(f"{r.id}: THROW/CATCH in RELAY are issued by the relay scheduler only")

            cid = new_id()
            try:
                self.storage.insert_command(cid, request_id, r.id, command.value, source, actor,
                                            self.mode_getter().value)
            except sqlite3.IntegrityError:
                raise DuplicateRequest(self.storage.command_by_request(request_id) or {"command_id": "?"})
            h = CommandHandle(cid, r.id, command, source, actor)
            r.in_flight = h
            r.counts["commands"] += 1
            try:
                await self.controllers[r.id].send_command(cid, command)
            except ControllerUnavailable as exc:
                self._close_command(r, "FAILED", f"not transmitted: {exc}", exc)
                raise TransitionError(str(exc)) from exc
            h.status = "SENT"
            self.storage.update_command(cid, status="SENT", sent_at=time.time())
            self.log.add("command", f"{command.value} sent ({cid[:8]}, {source}/{actor})", robot=r.id,
                         command_id=cid)
            self.on_change()

        timeout = self.config.controllers.ack_timeout_s
        try:
            await asyncio.wait_for(asyncio.shield(h.acked), timeout)
        except asyncio.TimeoutError:
            if r.in_flight is h:
                self.raise_fault(r.id, "timeout", f"no ACK for {command.value} within {timeout:.1f}s "
                                 "(outcome unknown, status check required)", cid)
            raise CommandTimeout(f"{r.id}: no ACK for {command.value} within {timeout:.1f}s")
        # NAK / link loss surface as exceptions from h.acked (raised above by wait_for)
        return h

    def _close_command(self, r: Robot, status: str, detail: str, exc: Exception | None = None) -> None:
        h = r.in_flight
        if h is None:
            return
        h.status = status
        self.storage.update_command(h.command_id, status=status, completed_at=time.time(), detail=detail)
        if h.watchdog and h.watchdog is not asyncio.current_task():
            h.watchdog.cancel()
        if exc is not None:
            h.fail_all(exc)
        r.in_flight = None
        self.on_change()

    async def _done_watchdog(self, r: Robot, h: CommandHandle) -> None:
        limit = self.config.controllers.done_timeout_s[h.command.value]
        try:
            await asyncio.wait_for(asyncio.shield(h.done), limit)
        except asyncio.TimeoutError:
            if r.in_flight is h:
                self.raise_fault(r.id, "timeout", f"no DONE for {h.command.value} within {limit:.0f}s "
                                 "(outcome unknown, status check required)", h.command_id)
        except Exception:
            pass

    # ------------------------------------------------------------------ controller events
    def _validate(self, r: Robot, ev: ControllerEvent) -> str | None:
        """Return a reject reason, or None if the event is acceptable."""
        if ev.kind in ("LINK_UP", "LINK_DOWN", "PROTOCOL_ERROR"):
            return None
        if ev.session is not None and r.session is not None and ev.session != r.session:
            return f"stale session {ev.session} (current {r.session})"
        if ev.seq is not None:
            if ev.seq <= r.last_seq:
                return f"stale or duplicate seq {ev.seq} (last {r.last_seq})"
        if ev.kind == "ERROR":
            return None  # errors are safety-relevant: always accepted from the current session
        h = r.in_flight
        if h is None or ev.command_id != h.command_id:
            return f"{ev.kind} for command {ev.command_id} which is not in flight"
        if ev.kind == "ACK" and h.status != "SENT":
            return f"duplicate ACK (command is {h.status})"
        if ev.kind == "NAK" and h.status != "SENT":
            return f"NAK after {h.status}"
        if ev.kind in ("RELEASE", "CATCH", "DONE") and h.status != "ACKED":
            return f"{ev.kind} before ACK (command is {h.status})"
        if ev.kind == "RELEASE" and (h.command is not Command.THROW or h.events["RELEASE"].done()):
            return "RELEASE not expected" if h.command is not Command.THROW else "duplicate RELEASE"
        if ev.kind == "CATCH" and (h.command is not Command.CATCH or h.events["CATCH"].done()):
            return "CATCH not expected" if h.command is not Command.CATCH else "duplicate CATCH"
        if ev.kind == "DONE" and h.command is Command.THROW and not h.events["RELEASE"].done():
            return "DONE for THROW without RELEASE"
        if ev.kind == "DONE" and h.command is Command.CATCH and not h.events["CATCH"].done():
            return "DONE for CATCH without CATCH event"
        return None

    async def _on_event(self, robot_id: str, ev: ControllerEvent) -> None:
        r = self.robots[robot_id]
        reject = self._validate(r, ev)
        self.storage.add_controller_event(r.id, ev.session, ev.seq, ev.command_id, ev.kind, ev.data,
                                          reject is None, reject)
        if reject:
            r.counts["rejected_events"] += 1
            self.log.add("controller", f"Rejected {ev.kind}: {reject}", robot=r.id, level="warn",
                         command_id=ev.command_id, seq=ev.seq)
            self.on_change()
            return
        if ev.seq is not None:
            r.last_seq = ev.seq
        h = r.in_flight

        if ev.kind == "LINK_UP":
            r.link_up = True
            r.session = ev.session
            r.last_seq = -1
            self.log.add("controller", f"Link up ({r.endpoint}, session {ev.session})", robot=r.id)
            self._spawn(self.reconcile(r.id, "controller link established", actor="system"))
        elif ev.kind == "LINK_DOWN":
            r.link_up = False
            reason = ev.data.get("reason", "link lost")
            if h is not None:
                self._close_command(r, "LINK_LOST", f"link lost while {h.status}: outcome unknown",
                                    CommunicationLost(reason))
            self.log.add("controller", f"Link down: {reason}", robot=r.id, level="warn")
            if r.state not in (S.OFFLINE, S.COMMUNICATION_LOST, S.MAINTENANCE):
                self._transition(r, S.COMMUNICATION_LOST, reason, level="warn")
        elif ev.kind == "ACK":
            h.status = "ACKED"
            self.storage.update_command(h.command_id, status="ACKED", acked_at=time.time())
            if r.state != S.MAINTENANCE:
                if h.command is Command.PRESENT:
                    self._transition(r, S.PREPARING, f"PRESENT acknowledged ({h.command_id[:8]})", h.actor)
                elif h.command in (Command.RAISE, Command.HOME):
                    self._transition(r, S.RETURNING, f"{h.command.value} acknowledged ({h.command_id[:8]})", h.actor)
            r.activity = f"{h.command.value} running" if r.state == S.MAINTENANCE else r.activity
            h.watchdog = self._spawn(self._done_watchdog(r, h))
            h.acked.set_result(None)
        elif ev.kind == "NAK":
            reason = ev.data.get("reason", "refused")
            self.log.add("controller", f"NAK {h.command.value}: {reason}", robot=r.id, level="warn",
                         command_id=h.command_id)
            self._close_command(r, "REJECTED", reason, CommandRejected(f"{r.id}: {h.command.value} refused: {reason}"))
        elif ev.kind in ("RELEASE", "CATCH"):
            r.counts["throws" if ev.kind == "RELEASE" else "catches"] += 1
            self.log.add("controller", f"{ev.kind} confirmed ({h.command_id[:8]})", robot=r.id,
                         command_id=h.command_id)
            h.events[ev.kind].set_result(dict(ev.data, at=ev.received_at))
        elif ev.kind == "DONE":
            cmd = h.command
            self.log.add("controller", f"DONE {cmd.value} ({h.command_id[:8]})", robot=r.id, command_id=h.command_id)
            h.status = "DONE"
            self.storage.update_command(h.command_id, status="DONE", completed_at=time.time())
            if h.watchdog:
                h.watchdog.cancel()
            r.in_flight = None
            if cmd is Command.PRESENT:
                r.pose = Pose.PRESENT.value
                if r.state == S.PREPARING:
                    self._transition(r, S.PRESENTING, "PRESENT done: screen is down", h.actor)
            elif cmd in (Command.RAISE, Command.HOME):
                r.pose = Pose.HOME.value
                if r.state == S.RETURNING:
                    self._settle_up(r, f"{cmd.value} done: arm at home", h.actor)
            elif r.state == S.HOME and self.relay_active:
                self._settle_up(r, "relay is running")
            self._persist(r)
            h.done.set_result(dict(ev.data))
        elif ev.kind == "ERROR":
            msg = ev.data.get("message") or ev.data.get("code") or "controller error"
            self.raise_fault(r.id, "controller", f"controller error: {msg}", ev.command_id)
        elif ev.kind == "PROTOCOL_ERROR":
            self.log.add("controller", f"Protocol error: {ev.data.get('error')} ({ev.data.get('line')!r})",
                         robot=r.id, level="warn")
        self.on_change()

    # ------------------------------------------------------------------ reconciliation
    async def read_status(self, robot_id: str) -> ControllerStatus:
        r = self.get(robot_id)
        st = await self.controllers[r.id].request_status()
        r.last_status = st.to_dict()
        r.status_read_at = time.time()
        if st.pose is not Pose.UNKNOWN:
            r.pose = st.pose.value
        self._persist(r)
        self.log.add("controller", f"Status: pose={st.pose.value} busy={st.busy_command_id or '-'} "
                     f"error={st.error or '-'} mode={st.mode or '?'} estop={st.estop}", robot=r.id,
                     status=st.to_dict())
        return st

    async def reconcile(self, robot_id: str, why: str, actor: str = "system", polls: int = 30) -> RobotState:
        """Read the controller status and settle the robot into the state it reports. Never moves the arm."""
        r = self.get(robot_id)
        if r.verifying:
            return r.state
        r.verifying = True
        r.activity = "Verifying controller status"
        self.on_change()
        try:
            for _ in range(polls):
                if not r.link_up:
                    return r.state
                try:
                    st = await self.read_status(r.id)
                except (ControllerUnavailable, asyncio.TimeoutError) as exc:
                    self.log.add("controller", f"Status read failed: {exc or type(exc).__name__}", robot=r.id,
                                 level="warn")
                    await asyncio.sleep(1.0)
                    continue
                if st.busy_command_id:
                    r.activity = f"Controller still running {st.busy_command_id[:8]}; waiting (no new commands)"
                    self.on_change()
                    await asyncio.sleep(1.0)
                    continue
                self._apply_status(r, st, why, actor)
                return r.state
            if r.link_up and r.state not in (S.FAULT, S.MAINTENANCE):
                r.fault = "controller status could not be verified"
                self.raise_fault(r.id, "reconcile", r.fault)
            return r.state
        finally:
            r.verifying = False
            if r.state != S.FAULT:
                r.activity = ACTIVITY[r.state] if r.state != S.MAINTENANCE else r.activity
            self.on_change()

    def _apply_status(self, r: Robot, st: ControllerStatus, why: str, actor: str) -> None:
        if st.error or st.estop:
            problem = f"controller reports {'E-stop' if st.estop else 'error ' + str(st.error)}"
            if r.state == S.MAINTENANCE:
                r.fault = problem
                self.log.add("controller", f"{problem} (robot stays in MAINTENANCE)", robot=r.id, level="warn")
                return
            self.raise_fault(r.id, "reconcile", problem)
            return
        if st.mode and st.mode.upper() == "TEACH" and r.state != S.MAINTENANCE:
            self.raise_fault(r.id, "reconcile", "controller is in TEACH mode")
            return
        if r.maintenance:
            if r.state != S.MAINTENANCE:
                self._transition(r, S.MAINTENANCE, f"{why}; status verified (pose {st.pose.value}), "
                                 "robot is flagged for maintenance", actor)
            r.activity = f"Maintenance · verified pose {st.pose.value}"
            return
        if st.pose is Pose.HOME:
            r.fault = None
            self._settle_up(r, f"{why}; status verified: arm at home", actor)
        elif st.pose is Pose.PRESENT:
            r.fault = None
            if r.state != S.PRESENTING:
                self._transition(r, S.PRESENTING, f"{why}; status verified: screen is down", actor)
        else:
            self.raise_fault(r.id, "reconcile", f"arm not in a taught pose ({st.pose.value}); "
                             "supervised re-home required")

    # ------------------------------------------------------------------ operator actions (no movement)
    async def clear_fault(self, robot_id: str, actor: str) -> RobotState:
        r = self.get(robot_id)
        if r.state != S.FAULT:
            raise TransitionError(f"{r.id} has no fault to clear")
        if not r.link_up:
            raise TransitionError(f"{r.id}: no controller link")
        self.log.add("operator", f"Clear fault requested by {actor}", robot=r.id)
        state = await self.reconcile(r.id, f"fault cleared by {actor}", actor=actor, polls=3)
        if state != S.FAULT:
            n = self.storage.clear_faults(r.id, actor)
            self.log.add("operator", f"{n} fault(s) cleared by {actor}", robot=r.id)
        elif r.last_status and not r.last_status.get("error") and not r.last_status.get("estop"):
            # controller healthy but arm out of a taught pose: operator may now issue a supervised HOME
            self.log.add("operator", "Controller healthy; arm needs a supervised HOME", robot=r.id, level="warn")
        return state

    async def enter_maintenance(self, robot_id: str, actor: str, reason: str) -> None:
        r = self.get(robot_id)
        async with self._locks[r.id]:
            if r.in_flight is not None:
                raise TransitionError(f"{r.id}: busy with {r.in_flight.command.value}")
            if r.state not in (S.HOME, S.PRESENTING, S.FAULT, S.OFFLINE, S.COMMUNICATION_LOST, S.RELAY):
                raise TransitionError(f"{r.id}: cannot enter maintenance from {r.state.value}")
            if r.state == S.RELAY:
                self._transition(r, S.HOME, "leaving relay for maintenance", actor)
            r.maintenance = True
            self._transition(r, S.MAINTENANCE, f"maintenance by {actor}: {reason}", actor, level="warn")

    async def exit_maintenance(self, robot_id: str, actor: str) -> RobotState:
        r = self.get(robot_id)
        if r.state != S.MAINTENANCE:
            raise TransitionError(f"{r.id} is not in maintenance")
        if r.in_flight is not None:
            raise TransitionError(f"{r.id}: busy with {r.in_flight.command.value}")
        if not r.link_up:
            raise TransitionError(f"{r.id}: no controller link; status must be verified before leaving maintenance")
        r.maintenance = False
        state = await self.reconcile(r.id, f"maintenance ended by {actor}", actor=actor, polls=3)
        if state == S.MAINTENANCE:  # could not verify
            r.maintenance = True
        return state

    # ------------------------------------------------------------------ relay hooks
    def set_relay_active(self, active: bool, actor: str = "system") -> None:
        self.relay_active = active
        for r in self.ordered():
            if active and r.state == S.HOME and r.link_up and r.in_flight is None and not r.verifying:
                self._transition(r, S.RELAY, "relay started", actor)
            elif not active and r.state == S.RELAY:
                self._transition(r, S.HOME, "relay stopped", actor)
        self.on_change()

    def set_ball(self, robot_id: str | None) -> None:
        for r in self.robots.values():
            r.has_ball = r.id == robot_id
        self.on_change()

    def snapshot(self) -> list[dict]:
        return [r.snapshot() for r in self.ordered()]
