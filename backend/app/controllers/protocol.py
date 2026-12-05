"""Line protocol between the laptop and the AS program on each controller.

STATUS: PROPOSED. This is the contract the AS program must implement (see PROJECT_STATUS.md
§Controller protocol). It must be confirmed with the Kawasaki integrator before Phase 3.

ASCII, one message per line, terminated by LF (CR LF accepted). Fields separated by single
spaces; key=value pairs carry no spaces. The laptop is the TCP client.

Laptop → controller
  CMD <command_id> <HOME|PRESENT|RAISE|THROW|CATCH>
  STATUS <request_id>
  PING <n>

Controller → laptop
  HELLO <robot_id> <session_id> [key=value ...]   first line after connect; new session_id per boot/connection
  ACK <command_id>
  NAK <command_id> <reason ...>
  EVT <seq> <command_id|-> <RELEASE|CATCH|DONE|ERROR> [key=value ...]   seq strictly increasing per session
  STATUS <request_id> pose=<HOME|PRESENT|OTHER> busy=<command_id|-> error=<code|-> mode=<...> estop=<0|1>
  PONG <n>
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .base import Command, ControllerStatus, Pose

EVENT_KINDS = {"RELEASE", "CATCH", "DONE", "ERROR"}
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class ProtocolError(ValueError):
    pass


@dataclass(frozen=True)
class Message:
    kind: str                   # HELLO ACK NAK EVT STATUS PONG
    ident: str | None = None    # command id / request id / robot id / ping number
    seq: int | None = None
    event: str | None = None    # for EVT
    session: str | None = None  # for HELLO
    reason: str | None = None   # for NAK
    fields: dict = field(default_factory=dict)


def _check_id(value: str, what: str) -> str:
    if not _ID.match(value):
        raise ProtocolError(f"invalid {what}: {value!r}")
    return value


def encode_command(command_id: str, command: Command) -> bytes:
    return f"CMD {_check_id(command_id, 'command id')} {Command(command).value}\n".encode("ascii")


def encode_status(request_id: str) -> bytes:
    return f"STATUS {_check_id(request_id, 'request id')}\n".encode("ascii")


def encode_ping(n: int) -> bytes:
    return f"PING {int(n)}\n".encode("ascii")


def _kv(parts: list[str]) -> dict:
    out = {}
    for p in parts:
        if "=" not in p:
            raise ProtocolError(f"expected key=value, got {p!r}")
        k, v = p.split("=", 1)
        if not k:
            raise ProtocolError(f"empty key in {p!r}")
        out[k] = v
    return out


def parse_line(raw: bytes | str) -> Message:
    try:
        line = raw.decode("ascii") if isinstance(raw, bytes) else raw
    except UnicodeDecodeError as exc:
        raise ProtocolError("non-ASCII line") from exc
    line = line.rstrip("\r\n")
    if not line or len(line) > 1024:
        raise ProtocolError("empty or oversized line")
    parts = line.split(" ")
    kind = parts[0]
    if kind == "HELLO":
        if len(parts) < 3:
            raise ProtocolError("HELLO needs robot_id and session_id")
        return Message("HELLO", ident=_check_id(parts[1], "robot id"), session=_check_id(parts[2], "session id"),
                       fields=_kv(parts[3:]))
    if kind == "ACK":
        if len(parts) != 2:
            raise ProtocolError("ACK needs exactly one command id")
        return Message("ACK", ident=_check_id(parts[1], "command id"))
    if kind == "NAK":
        if len(parts) < 2:
            raise ProtocolError("NAK needs a command id")
        return Message("NAK", ident=_check_id(parts[1], "command id"), reason=" ".join(parts[2:]) or "unspecified")
    if kind == "EVT":
        if len(parts) < 4:
            raise ProtocolError("EVT needs seq, command id and event")
        try:
            seq = int(parts[1])
        except ValueError as exc:
            raise ProtocolError(f"bad seq {parts[1]!r}") from exc
        if seq < 0:
            raise ProtocolError("negative seq")
        cid = None if parts[2] == "-" else _check_id(parts[2], "command id")
        if parts[3] not in EVENT_KINDS:
            raise ProtocolError(f"unknown event {parts[3]!r}")
        return Message("EVT", ident=cid, seq=seq, event=parts[3], fields=_kv(parts[4:]))
    if kind == "STATUS":
        if len(parts) < 2:
            raise ProtocolError("STATUS needs a request id")
        fields = _kv(parts[2:])
        if "pose" not in fields:
            raise ProtocolError("STATUS without pose")
        return Message("STATUS", ident=_check_id(parts[1], "request id"), fields=fields)
    if kind == "PONG":
        if len(parts) != 2 or not parts[1].isdigit():
            raise ProtocolError("PONG needs a number")
        return Message("PONG", ident=parts[1])
    raise ProtocolError(f"unknown message {kind!r}")


def status_from_fields(fields: dict) -> ControllerStatus:
    pose_raw = fields.get("pose", "").upper()
    pose = Pose(pose_raw) if pose_raw in ("HOME", "PRESENT", "OTHER") else Pose.UNKNOWN
    busy = fields.get("busy")
    err = fields.get("error")
    estop = fields.get("estop")
    return ControllerStatus(
        pose=pose,
        busy_command_id=None if busy in (None, "-", "") else busy,
        error=None if err in (None, "-", "", "0") else err,
        mode=fields.get("mode"),
        estop=None if estop is None else estop == "1",
        raw=dict(fields),
    )
