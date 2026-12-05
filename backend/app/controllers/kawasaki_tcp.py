"""Kawasaki controller driver over TCP (AS "network messages"), using the PROPOSED line protocol.

Connection monitoring:
  * connects to <ip>:<port> with a timeout, reconnects with exponential backoff
  * the first line must be HELLO <robot_id> <session>; a wrong robot id is rejected
  * PING every heartbeat_s; if nothing is received for heartbeat_timeout_s the link is dropped
  * every received line is reported upward unchanged (validation happens in the state manager)

This driver never retries a command on its own and never invents a response.

HARDWARE STATUS: not yet validated against a real controller. Verified only against an
in-process TCP test peer (tests/test_kawasaki_tcp.py).
"""
from __future__ import annotations

import asyncio
import contextlib
import time

from ..config import ControllerSettings
from .base import Command, ControllerEvent, ControllerStatus, ControllerUnavailable, RobotController
from .protocol import ProtocolError, encode_command, encode_ping, encode_status, parse_line, status_from_fields
from ..storage import new_id


class KawasakiTcpController(RobotController):
    def __init__(self, robot_id: str, host: str, port: int, settings: ControllerSettings):
        super().__init__(robot_id)
        self.host = host
        self.port = port
        self.settings = settings
        self.endpoint = f"{host}:{port}"
        self._task: asyncio.Task | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._status_waiters: dict[str, asyncio.Future] = {}
        self._last_rx = 0.0
        self._ping_n = 0
        self.last_error: str | None = None
        self._hb_lost: str | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"ctl-{self.robot_id}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._close()

    async def _close(self) -> None:
        w, self._writer = self._writer, None
        if w:
            w.close()
            with contextlib.suppress(Exception):
                await w.wait_closed()

    async def _run(self) -> None:
        backoff = self.settings.reconnect_min_s
        while True:
            reason = "connect failed"
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.host, self.port), self.settings.connect_timeout_s)
                self._writer = writer
                hello = parse_line(await asyncio.wait_for(reader.readline(), self.settings.connect_timeout_s))
                if hello.kind != "HELLO":
                    raise ProtocolError(f"expected HELLO, got {hello.kind}")
                if hello.ident != self.robot_id:
                    raise ProtocolError(f"controller says it is {hello.ident}, expected {self.robot_id}")
                self.session = hello.session
                self.link_up = True
                self.last_error = None
                self._last_rx = time.monotonic()
                backoff = self.settings.reconnect_min_s
                await self.emit(ControllerEvent("LINK_UP", session=self.session,
                                                data={"robot": hello.ident, **hello.fields}))
                reason = await self._session(reader)
            except asyncio.CancelledError:
                await self._drop("app stopping")
                raise
            except (OSError, asyncio.TimeoutError, ProtocolError, asyncio.IncompleteReadError) as exc:
                reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            await self._drop(reason)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self.settings.reconnect_max_s)

    async def _drop(self, reason: str) -> None:
        was_up = self.link_up
        self.link_up = False
        self.last_error = reason
        for fut in self._status_waiters.values():
            if not fut.done():
                fut.set_exception(ControllerUnavailable(f"link lost: {reason}"))
        self._status_waiters.clear()
        await self._close()
        if was_up:
            await self.emit(ControllerEvent("LINK_DOWN", session=self.session, data={"reason": reason}))

    async def _session(self, reader: asyncio.StreamReader) -> str:
        self._hb_lost: str | None = None
        hb = asyncio.create_task(self._heartbeat())
        try:
            while True:
                line = await reader.readline()
                if not line:
                    return self._hb_lost or "connection closed by controller"
                self._last_rx = time.monotonic()
                await self._handle(line)
        finally:
            hb.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self.settings.heartbeat_s)
            if time.monotonic() - self._last_rx > self.settings.heartbeat_timeout_s:
                # closing the transport makes readline() return EOF; _session reports this reason
                self._hb_lost = f"heartbeat lost: no data for {self.settings.heartbeat_timeout_s:.1f}s"
                if self._writer:
                    self._writer.transport.abort()
                return
            self._ping_n += 1
            with contextlib.suppress(ControllerUnavailable):
                await self._write(encode_ping(self._ping_n))

    async def _handle(self, line: bytes) -> None:
        try:
            msg = parse_line(line)
        except ProtocolError as exc:
            await self.emit(ControllerEvent("PROTOCOL_ERROR", session=self.session,
                                            data={"line": line[:200].decode("ascii", "replace"), "error": str(exc)}))
            return
        if msg.kind == "PONG":
            return
        if msg.kind == "STATUS":
            fut = self._status_waiters.pop(msg.ident or "", None)
            if fut and not fut.done():
                fut.set_result(status_from_fields(msg.fields))
            return
        if msg.kind == "ACK":
            await self.emit(ControllerEvent("ACK", command_id=msg.ident, session=self.session))
        elif msg.kind == "NAK":
            await self.emit(ControllerEvent("NAK", command_id=msg.ident, session=self.session,
                                            data={"reason": msg.reason}))
        elif msg.kind == "EVT":
            await self.emit(ControllerEvent(msg.event or "", command_id=msg.ident, seq=msg.seq,
                                            session=self.session, data=dict(msg.fields)))
        elif msg.kind == "HELLO":
            await self.emit(ControllerEvent("PROTOCOL_ERROR", session=self.session,
                                            data={"line": "HELLO", "error": "unexpected HELLO mid-session"}))

    # ------------------------------------------------------------------ requests
    async def _write(self, data: bytes) -> None:
        if not self.link_up or self._writer is None:
            raise ControllerUnavailable(f"{self.robot_id}: no link to {self.endpoint}")
        async with self._write_lock:
            try:
                self._writer.write(data)
                await self._writer.drain()
            except (OSError, RuntimeError) as exc:
                raise ControllerUnavailable(f"{self.robot_id}: write failed: {exc}") from exc

    async def send_command(self, command_id: str, command: Command) -> None:
        await self._write(encode_command(command_id, command))

    async def request_status(self) -> ControllerStatus:
        req = new_id()[:16]
        fut = asyncio.get_running_loop().create_future()
        self._status_waiters[req] = fut
        try:
            await self._write(encode_status(req))
            return await asyncio.wait_for(fut, self.settings.status_timeout_s)
        finally:
            self._status_waiters.pop(req, None)

