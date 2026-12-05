"""TEST-ONLY controller double for controlled fault injection.

This is NOT a simulator of the Kawasaki controller and is never used by the application.
Each test decides exactly what the "controller" reports, so the state manager and relay can
be exercised against ACKs, NAKs, missing events, stale events and link loss.
"""
from __future__ import annotations

import asyncio
import itertools

from app.controllers import Command, ControllerEvent, ControllerStatus, ControllerUnavailable, Pose, RobotController

_sessions = itertools.count(1)


class FakeController(RobotController):
    def __init__(self, robot_id: str, *, auto: bool = False, pose: Pose = Pose.HOME, step_s: float = 0.005):
        super().__init__(robot_id)
        self.endpoint = f"test:{robot_id}"
        self.auto = auto                     # answer commands automatically (happy path)
        self.step_s = step_s
        self.status = ControllerStatus(pose=pose, mode="REPEAT", estop=False)
        self.sent: list[tuple[str, Command]] = []
        self.seq = 0
        # fault injection switches (used when auto=True)
        self.nak: dict[Command, str] = {}
        self.no_ack: set[Command] = set()
        self.no_release = False
        self.no_catch = False
        self.no_done: set[Command] = set()
        self.status_fails = 0
        self.connect_on_start = True

    async def start(self) -> None:
        if self.connect_on_start:
            await self.connect()

    async def stop(self) -> None:
        self.link_up = False

    # ---------------------------------------------------------------- link
    async def connect(self, pose: Pose | None = None) -> None:
        if pose is not None:
            self.status = ControllerStatus(pose=pose, mode="REPEAT", estop=False)
        self.session = f"s{next(_sessions)}"
        self.seq = 0
        self.link_up = True
        await self.emit(ControllerEvent("LINK_UP", session=self.session, data={"robot": self.robot_id}))

    async def drop(self, reason: str = "test: link dropped") -> None:
        self.link_up = False
        await self.emit(ControllerEvent("LINK_DOWN", session=self.session, data={"reason": reason}))

    # ---------------------------------------------------------------- manual reporting
    async def ack(self, cid: str) -> None:
        await self.emit(ControllerEvent("ACK", command_id=cid, session=self.session))

    async def nak_now(self, cid: str, reason: str = "refused") -> None:
        await self.emit(ControllerEvent("NAK", command_id=cid, session=self.session, data={"reason": reason}))

    async def evt(self, kind: str, cid: str | None, seq: int | None = None, session: str | None = None,
                  **data) -> None:
        if seq is None:
            self.seq += 1
            seq = self.seq
        await self.emit(ControllerEvent(kind, command_id=cid, seq=seq, session=session or self.session, data=data))

    # ---------------------------------------------------------------- RobotController
    async def send_command(self, command_id: str, command: Command) -> None:
        if not self.link_up:
            raise ControllerUnavailable(f"{self.robot_id}: no link")
        self.sent.append((command_id, command))
        if self.auto:
            asyncio.get_running_loop().create_task(self._auto(command_id, command))

    async def request_status(self) -> ControllerStatus:
        if not self.link_up:
            raise ControllerUnavailable("no link")
        if self.status_fails > 0:
            self.status_fails -= 1
            raise asyncio.TimeoutError()
        await asyncio.sleep(0)
        return self.status

    async def _auto(self, cid: str, command: Command) -> None:
        await asyncio.sleep(self.step_s)
        if not self.link_up:
            return
        if command in self.nak:
            await self.nak_now(cid, self.nak[command])
            return
        if command in self.no_ack:
            return
        await self.ack(cid)
        await asyncio.sleep(self.step_s)
        if command is Command.THROW:
            if self.no_release:
                return
            await self.evt("RELEASE", cid)
        elif command is Command.CATCH:
            if self.no_catch:
                return
            await self.evt("CATCH", cid)
        elif command is Command.PRESENT:
            self.status = ControllerStatus(pose=Pose.PRESENT, mode="REPEAT", estop=False)
        elif command in (Command.RAISE, Command.HOME):
            self.status = ControllerStatus(pose=Pose.HOME, mode="REPEAT", estop=False)
        if command in self.no_done:
            return
        await asyncio.sleep(self.step_s)
        if self.link_up:
            await self.evt("DONE", cid)
