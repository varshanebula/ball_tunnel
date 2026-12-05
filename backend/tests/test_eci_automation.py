"""ECI adapter mechanics and visitor-driven event processing.

These tests use a local WebSocket test peer and a TEST-ONLY decoder for a simple made-up frame
format, to exercise the adapter and automation logic in isolation. Compatibility with ECI's real
show socket is covered by test_eci_show.py (frames recorded from ECI's own code).
"""
import asyncio
import json
from dataclasses import replace

from websockets.asyncio.server import serve

from app.config import EciSettings
from app.controllers import Command
from app.eci import EciAdapter, PhaseInfo
from app.automation import PhaseCoordinator

from .conftest import System, wait_for


class TestOnlyDecoder:
    """Decodes frames of the form {"test_phase": k, "busy": .., "next": ..}. Not ECI's format."""
    name = "test-only"
    verified = True

    def decode(self, frame):
        d = json.loads(frame)
        return [PhaseInfo(d["test_phase"], busy=d.get("busy"), next_pending=d.get("next"),
                          video_url=d.get("video"))] if "test_phase" in d else []


class EciPeer:
    def __init__(self):
        self.clients = set()
        self.received = []

    async def handler(self, ws):
        self.clients.add(ws)
        try:
            async for msg in ws:
                self.received.append(msg)
        finally:
            self.clients.discard(ws)

    async def send(self, obj):
        await self.send_raw(json.dumps(obj))

    async def send_raw(self, text):
        for ws in list(self.clients):
            await ws.send(text)

    async def kick(self):
        for ws in list(self.clients):
            await ws.close()


def settings(port, **kw):
    return replace(EciSettings(), enabled=True, url=f"ws://127.0.0.1:{port}/api/v1/show/ws",
                   reconnect_min_s=0.05, reconnect_max_s=0.1, **kw)


async def test_disabled_adapter_is_not_connected(system):
    eci = EciAdapter(EciSettings(), system.storage, system.log)
    await eci.start()
    assert eci.status.state == "NOT_CONNECTED" and not eci.ready
    assert eci.phase(1) is None
    assert "disabled" in eci.status.detail
    await eci.stop()


async def test_unverified_decoder_derives_nothing_and_sends_nothing(system):
    peer = EciPeer()
    async with serve(peer.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        eci = EciAdapter(settings(port), system.storage, system.log)
        await eci.start()
        try:
            await wait_for(lambda: eci.status.state == "CONNECTED")
            assert not eci.ready                                      # connected, but protocol unverified
            await peer.send({"test_phase": 1, "busy": True, "anything": "x"})
            await wait_for(lambda: eci.status.frames == 1)
            assert eci.phases == {} and eci.phase(1) is None          # nothing is ever guessed
            assert system.storage.eci_frames()[0]["size"] > 0         # frame kept for protocol analysis
            assert peer.received == []                                # read-only: no messages sent to ECI
        finally:
            await eci.stop()


async def test_disconnect_clears_phase_data_and_reconnects(system):
    peer = EciPeer()
    async with serve(peer.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        eci = EciAdapter(settings(port), system.storage, system.log, decoder=TestOnlyDecoder())
        await eci.start()
        try:
            await wait_for(lambda: eci.ready)
            await peer.send({"test_phase": 2, "busy": True})
            await wait_for(lambda: eci.phase(2) is not None and eci.phase(2).busy)
            await peer.kick()
            await wait_for(lambda: eci.status.state != "CONNECTED")
            assert eci.phase(2) is None                               # stale visitor data dropped
            await wait_for(lambda: eci.ready and eci.status.connects == 2, timeout=3)
            assert eci.phase(2) is None                               # unknown until ECI says again
        finally:
            await eci.stop()


async def test_phase_events_drive_present_and_delayed_raise(system):
    peer = EciPeer()
    async with serve(peer.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        eci = EciAdapter(settings(port), system.storage, system.log, decoder=TestOnlyDecoder())
        active = {"on": True}
        coord = PhaseCoordinator(system.manager, system.relay, eci, system.log, lambda: active["on"] and eci.ready,
                                 idle_delay_s=0.3)
        await eci.start()
        await coord.start()
        try:
            await wait_for(lambda: eci.ready)
            await system.relay.enable("test")
            await peer.send({"test_phase": 3, "next": True})                 # visitor next for phase 3
            await wait_for(lambda: system.state("R3") == "PRESENTING", timeout=5)
            assert any(cmd is Command.PRESENT for _, cmd in system.ctl["R3"].sent)
            assert "R3" not in system.relay.eligible()
            await peer.send({"test_phase": 3, "busy": True, "next": False})
            await asyncio.sleep(0.4)
            assert system.state("R3") == "PRESENTING"                       # busy: stays down
            await peer.send({"test_phase": 3, "busy": False, "next": False})  # phase free
            await asyncio.sleep(0.15)
            assert system.state("R3") == "PRESENTING"                       # idle delay not over
            await wait_for(lambda: system.state("R3") == "RELAY", timeout=3)  # raised, rejoined relay
            # a phase ECI says nothing about is never touched
            assert not any(cmd is Command.PRESENT for _, cmd in system.ctl["R5"].sent)
        finally:
            await coord.stop()
            await eci.stop()


async def test_inactive_coordination_never_moves_robots(system):
    eci = EciAdapter(EciSettings(), system.storage, system.log, decoder=TestOnlyDecoder())
    eci.phases[1] = PhaseInfo(1, busy=True)
    coord = PhaseCoordinator(system.manager, system.relay, eci, system.log, lambda: eci.ready, idle_delay_s=0)
    await coord.tick()
    assert system.ctl["R1"].sent == [] and system.state("R1") == "HOME"
