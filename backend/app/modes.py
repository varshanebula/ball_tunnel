"""Operating modes and what each one permits.

PRODUCTION     visitor-driven operation. Entering it requires a READY ECI link (connected with a
               eci_show_v1 decoder) and every in-service robot verified. Robot movement
               comes only from ECI phase events (automation) and the relay, after an operator
               ARMs production. No manual movement commands.
COMMISSIONING  technician-approved testing of individual robots and of the relay, without any
               visitor events. Every command is attributed to a named technician.
MAINTENANCE    approved maintenance: movement commands only for robots that are themselves in
               MAINTENANCE state. Relay and automation are off.

The mode is persisted. "Armed" is never persisted: after a restart production must be
re-armed by an operator (no automatic resumption of movement).
"""
from __future__ import annotations

import time

from .controllers import Command
from .events import EventLog
from .models import OperatingMode, RobotState
from .storage import Storage

M = OperatingMode
S = RobotState


class ModeError(Exception):
    """Not permitted in the current operating mode."""


class ModeController:
    def __init__(self, storage: Storage, log: EventLog, initial: OperatingMode):
        self.storage = storage
        self.log = log
        stored = storage.get_meta("mode")
        self.mode = OperatingMode(stored) if stored else initial
        if not stored:
            storage.set_meta("mode", self.mode.value)
        self.changed_at = float(storage.get_meta("mode_changed_at") or time.time())
        self.changed_by = storage.get_meta("mode_changed_by") or "initial configuration"
        self.armed = False
        self.armed_by: str | None = None

    def set(self, mode: OperatingMode, actor: str) -> None:
        old = self.mode
        self.mode = mode
        self.changed_at = time.time()
        self.changed_by = actor
        self.armed = False
        self.armed_by = None
        self.storage.set_meta("mode", mode.value)
        self.storage.set_meta("mode_changed_at", str(self.changed_at))
        self.storage.set_meta("mode_changed_by", actor)
        self.log.add("mode", f"Operating mode {old.value} → {mode.value} by {actor}", level="warn")

    def snapshot(self) -> dict:
        return {"mode": self.mode.value, "changed_at": self.changed_at, "changed_by": self.changed_by,
                "armed": self.armed, "armed_by": self.armed_by}


def require_operator(actor: str | None) -> str:
    actor = (actor or "").strip()
    if not actor or len(actor) > 64:
        raise ModeError("an operator / technician name is required for this action")
    return actor


def check_operator_command(mode: OperatingMode, robot_state: RobotState, command: Command) -> None:
    if mode is M.PRODUCTION:
        raise ModeError("manual movement commands are not allowed in PRODUCTION; switch to COMMISSIONING")
    if mode is M.MAINTENANCE:
        if robot_state is not S.MAINTENANCE:
            raise ModeError("in MAINTENANCE mode, put the robot into maintenance first")
        if command not in (Command.HOME, Command.PRESENT, Command.RAISE):
            raise ModeError(f"{command.value} is not a maintenance operation")


def check_relay_start(mode: OperatingMode) -> None:
    if mode is M.MAINTENANCE:
        raise ModeError("the relay cannot run in MAINTENANCE mode")
    if mode is M.PRODUCTION:
        raise ModeError("in PRODUCTION the relay starts with ARM production")


def production_blockers(eci_ready: bool, robots: list) -> list[str]:
    blockers = []
    if not eci_ready:
        blockers.append("NEBULA ECI show socket is not connected")
    for r in robots:
        if r.state is S.MAINTENANCE:
            continue
        if r.state not in (S.HOME, S.RELAY, S.PRESENTING):
            blockers.append(f"{r.id} is {r.state.value} (status not verified)")
    return blockers
