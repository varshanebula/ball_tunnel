"""controllers.driver = "none": no motion link at all (for the single-robot IO trial).

The robot stays OFFLINE in the state manager, so no motion command can ever be sent and the relay and
automation never use it. IO is handled separately by io_link.py.
"""
from __future__ import annotations

from .base import Command, ControllerStatus, ControllerUnavailable, RobotController


class NoMotionController(RobotController):
    def __init__(self, robot_id: str):
        super().__init__(robot_id)
        self.endpoint = "no motion link (driver: none)"

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_command(self, command_id: str, command: Command) -> None:
        raise ControllerUnavailable(f"{self.robot_id}: no motion link (controllers.driver = none)")

    async def request_status(self) -> ControllerStatus:
        raise ControllerUnavailable(f"{self.robot_id}: no motion link (controllers.driver = none)")
