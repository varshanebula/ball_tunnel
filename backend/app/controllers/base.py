"""Controller interface: the boundary between the laptop and one Kawasaki controller.

The laptop decides WHAT and WHEN; the controller decides HOW by running a taught AS program.
A controller only ever receives one of the high-level Commands below, each tagged with a
unique command_id. Nothing here touches motors, joints, brakes or trajectories.

A driver reports everything it receives as ControllerEvent objects. The driver does NOT
interpret events; RobotStateManager validates them (command id, sequence, state) and decides.

Event kinds:
  LINK_UP        TCP session established; data = HELLO fields; session = controller session id
  LINK_DOWN      TCP session lost (closed, error, or heartbeat timeout); data = {"reason": ...}
  ACK            command accepted by the AS program        (command_id)
  NAK            command refused; data = {"reason": ...}    (command_id)
  RELEASE        THROW keyframe reached: ball released      (command_id, seq)
  CATCH          CATCH keyframe reached: ball caught        (command_id, seq)
  DONE           taught program finished                    (command_id, seq, data may hold pose)
  ERROR          controller error; data = {"code", "message"} (command_id may be None)
  PROTOCOL_ERROR a line that could not be parsed; data = {"line": ...}
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Awaitable, Callable


class Command(str, Enum):
    HOME = "HOME"
    PRESENT = "PRESENT"
    RAISE = "RAISE"
    THROW = "THROW"
    CATCH = "CATCH"


class Pose(str, Enum):
    HOME = "HOME"          # taught home pose (screen above the roof)
    PRESENT = "PRESENT"    # taught present pose (screen down)
    OTHER = "OTHER"        # anywhere else (incl. mid-move)
    UNKNOWN = "UNKNOWN"    # not reported / never read


@dataclass(frozen=True)
class ControllerStatus:
    pose: Pose
    busy_command_id: str | None = None
    error: str | None = None
    mode: str | None = None          # e.g. REPEAT / TEACH, as reported
    estop: bool | None = None
    raw: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"pose": self.pose.value, "busy_command_id": self.busy_command_id, "error": self.error,
                "mode": self.mode, "estop": self.estop, "raw": self.raw}


@dataclass(frozen=True)
class ControllerEvent:
    kind: str
    command_id: str | None = None
    seq: int | None = None
    session: str | None = None
    data: dict = field(default_factory=dict)
    received_at: float = field(default_factory=time.time)


class ControllerUnavailable(Exception):
    """No link to the controller, or the request could not be transmitted."""


EventListener = Callable[[str, ControllerEvent], Awaitable[None]]


class RobotController(ABC):
    def __init__(self, robot_id: str):
        self.robot_id = robot_id
        self.link_up = False
        self.session: str | None = None
        self.endpoint = ""
        self._listener: EventListener | None = None

    def set_listener(self, listener: EventListener) -> None:
        self._listener = listener

    async def emit(self, event: ControllerEvent) -> None:
        if self._listener:
            await self._listener(self.robot_id, event)

    @abstractmethod
    async def start(self) -> None:
        """Begin connecting (and reconnecting). Must return quickly."""

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def send_command(self, command_id: str, command: Command) -> None:
        """Transmit one command. Raises ControllerUnavailable. ACK/NAK arrive as events."""

    @abstractmethod
    async def request_status(self) -> ControllerStatus:
        """Read the controller's actual status. Raises ControllerUnavailable or TimeoutError."""
