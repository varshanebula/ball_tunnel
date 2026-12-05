"""KawasakiTcpController against an in-process TCP test peer that speaks the PROPOSED protocol.

The peer is test scaffolding only. Passing these tests does NOT validate the real AS program.
"""
import asyncio
from dataclasses import replace

from app.config import ControllerSettings
from app.controllers import Command, KawasakiTcpController, Pose

from .conftest import wait_for

FAST = replace(ControllerSettings(), connect_timeout_s=0.5, reconnect_min_s=0.05, reconnect_max_s=0.1,
               heartbeat_s=0.05, heartbeat_timeout_s=0.25, status_timeout_s=0.3)


class Peer:
    def __init__(self, robot_id="R1", answer_pings=True):
        self.robot_id = robot_id
        self.answer_pings = answer_pings
        self.lines: list[str] = []
        self.writers: list[asyncio.StreamWriter] = []
        self.connections = 0
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _client(self, reader, writer):
        self.connections += 1
        self.writers.append(writer)
        writer.write(f"HELLO {self.robot_id} sess{self.connections}\n".encode())
        await writer.drain()
        try:
            while line := await reader.readline():
                text = line.decode().strip()
                self.lines.append(text)
                parts = text.split()
                if parts[0] == "PING" and self.answer_pings:
                    writer.write(f"PONG {parts[1]}\n".encode())
                elif parts[0] == "STATUS":
                    writer.write(f"STATUS {parts[1]} pose=HOME busy=- error=- mode=REPEAT estop=0\n".encode())
                elif parts[0] == "CMD":
                    cid = parts[1]
                    writer.write(f"ACK {cid}\nEVT 1 {cid} RELEASE\nEVT 2 {cid} DONE\n".encode())
                await writer.drain()
        except ConnectionError:
            pass

    async def send(self, text):
        self.writers[-1].write(text.encode())
        await self.writers[-1].drain()

    async def close(self):
        for w in self.writers:
            w.close()
        self.server.close()


async def make(peer, robot_id="R1"):
    port = await peer.start()
    ctl = KawasakiTcpController(robot_id, "127.0.0.1", port, FAST)
    events = []

    async def listener(rid, ev):
        events.append(ev)

    ctl.set_listener(listener)
    await ctl.start()
    return ctl, events


async def test_connect_command_and_status():
    peer = Peer()
    ctl, events = await make(peer)
    try:
        await wait_for(lambda: ctl.link_up)
        assert events[0].kind == "LINK_UP" and events[0].session == "sess1"
        st = await ctl.request_status()
        assert st.pose is Pose.HOME and st.mode == "REPEAT"
        await ctl.send_command("abc123", Command.THROW)
        await wait_for(lambda: [e.kind for e in events][-3:] == ["ACK", "RELEASE", "DONE"])
        assert "CMD abc123 THROW" in peer.lines
        rel = events[-2]
        assert rel.command_id == "abc123" and rel.seq == 1 and rel.session == "sess1"
    finally:
        await ctl.stop()
        await peer.close()


async def test_wrong_robot_identity_is_refused():
    peer = Peer(robot_id="R9")
    ctl, events = await make(peer, robot_id="R1")
    try:
        await asyncio.sleep(0.3)
        assert not ctl.link_up and "R9" in (ctl.last_error or "")
        assert not any(e.kind == "LINK_UP" for e in events)
    finally:
        await ctl.stop()
        await peer.close()


async def test_heartbeat_loss_drops_link_and_reconnects():
    peer = Peer(answer_pings=False)
    ctl, events = await make(peer)
    try:
        await wait_for(lambda: any(e.kind == "LINK_DOWN" for e in events), timeout=3)
        down = next(e for e in events if e.kind == "LINK_DOWN")
        assert "heartbeat" in down.data["reason"]
        await wait_for(lambda: peer.connections >= 2, timeout=3)   # reconnects with backoff
    finally:
        await ctl.stop()
        await peer.close()


async def test_protocol_errors_are_reported_not_guessed():
    peer = Peer()
    ctl, events = await make(peer)
    try:
        await wait_for(lambda: ctl.link_up)
        await peer.send("GARBAGE here\nEVT 3 c1 TELEPORT\n")
        await wait_for(lambda: sum(e.kind == "PROTOCOL_ERROR" for e in events) == 2)
    finally:
        await ctl.stop()
        await peer.close()


async def test_send_without_link_raises():
    from app.controllers import ControllerUnavailable
    ctl = KawasakiTcpController("R1", "127.0.0.1", 1, FAST)
    try:
        await ctl.send_command("c1", Command.HOME)
    except ControllerUnavailable:
        pass
    else:
        raise AssertionError("expected ControllerUnavailable")
