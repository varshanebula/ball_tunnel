"""ECI show-socket contract (decoder eci_show_v1) and the behaviour built on it.

The frames in fixtures/eci_show_frames.jsonl were recorded on 2026-12-03 from NEBULA ECI's own
show router + ShowManager (unmodified copy of github.com/aakashb-Nebula/Nebula-Expo @ dbf8f8e) run
in a scratch test harness, as received by an observer socket (role=ball-robot, no screen=/employee=).
The harness drove TWO TEST VISITORS ("HARNESS A", "HARNESS B") with short phase lengths
(laptop 3 s, PC1 6 s, PC2-6 5 s) through six simulated display sockets, and unplugged display
phase-3 between ~8.6 s and ~20.6 s. They are software test data, not exhibition data, and they do
not replace a test against the live ECI installation.
"""
import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from websockets.asyncio.server import serve

from app.automation import PhaseCoordinator
from app.config import EciSettings, _validate, load_config
from app.controllers import Command
from app.eci import EciAdapter, EciShowDecoder
from app.kiosk import kiosk_view
from app.models import OperatingMode, RobotState

from .conftest import wait_for
from .test_eci_automation import EciPeer

FIXTURE = Path(__file__).parent / "fixtures" / "eci_show_frames.jsonl"
FRAMES = {json.loads(rec["frame"])["seq"]: rec["frame"]
          for rec in map(json.loads, FIXTURE.read_text(encoding="utf-8").splitlines())}
T = 1000.0
URL = "http://laptop:5173/display/phase-{phase}"


def decode(seq, dec=None):
    dec = dec or EciShowDecoder(URL, clock=lambda: T)
    return {p.phase: p for p in dec.decode(FRAMES[seq])}


def test_idle_snapshot_all_stations_free_and_online():
    p = decode(6)
    assert sorted(p) == [1, 2, 3, 4, 5, 6]
    for k, info in p.items():
        assert (info.busy, info.next_pending, info.screen_online, info.station_state) == (False, False, True, "AVAILABLE")
        assert info.next_due_at is None
        assert info.video_url == f"http://laptop:5173/display/phase-{k}"


def test_laptop_introduction_makes_every_phase_due_in_order():
    p = decode(8)   # INTRO_STARTED: laptop 3 s, then PC1 6 s, PC2-6 5 s each
    assert not p[1].busy
    expected = {1: 3.0, 2: 9.0, 3: 14.0, 4: 19.0, 5: 24.0, 6: 29.0}
    for k, t in expected.items():
        assert p[k].next_due_at == pytest.approx(T + t, abs=0.2)


def test_visitor_on_pc1_queue_and_upstream_due():
    p = decode(14)  # A plays Phase 1, B finished its introduction and waits for PC1
    assert p[1].busy and p[1].next_pending and p[1].station_state == "PLAYING"
    assert p[2].next_due_at == pytest.approx(T + 2.5, abs=0.3)   # A's Phase 1 ends in ~2.5 s


def test_offline_display_station_with_waiting_visitor():
    p = decode(22)  # phase-3 display unplugged; A finished Phase 2 and waits for PC3
    assert p[3].station_state == "OFFLINE" and p[3].screen_online is False
    assert p[3].next_pending and not p[3].busy
    assert p[2].busy and p[2].station_state == "COMPLETED"       # A still holds PC2
    # A waits (no running clock); B plays Phase 1 with ~0.9 s left, then Phase 2 (5 s) → PC3 in ~5.9 s
    assert p[3].next_due_at == pytest.approx(T + 5.9, abs=0.3)


def test_station_back_online_allocates_and_next_phase_due():
    p = decode(27)
    assert p[3].busy and p[3].station_state == "PLAYING" and p[3].screen_online
    assert p[4].next_due_at == pytest.approx(T + 5.0, abs=0.3)


def test_non_snapshot_frames_and_garbage_are_ignored():
    dec = EciShowDecoder()
    for frame in ('{"type":"pong","t0":1,"server_time":2}', '{"type":"HB","t":1}',
                  '{"type":"COMMAND","command":"reload","screen":"phase-1"}', "not json", "[1,2]"):
        assert dec.decode(frame) == []


def test_older_snapshots_ignored_until_reset():
    dec = EciShowDecoder(clock=lambda: T)
    assert decode(27, dec)[3].busy
    assert dec.decode(FRAMES[22]) == []          # older seq on the same connection
    dec.reset()                                   # new connection: ECI sends a full snapshot
    assert decode(22, dec)[3].station_state == "OFFLINE"


def test_no_video_url_without_display_url():
    assert all(p.video_url is None for p in EciShowDecoder(clock=lambda: T).decode(FRAMES[6]))


def test_config_defaults_and_observer_only_url():
    cfg = load_config()
    assert cfg.eci.decoder == "eci_show_v1" and cfg.eci.url.endswith("/api/v1/show/ws?role=ball-robot")
    for bad in ("ws://127.0.0.1:8000/api/v1/show/ws?role=x&screen=phase-1",
                "ws://127.0.0.1:8000/api/v1/show/ws?employee=NKL1"):
        with pytest.raises(ValueError, match="only observes"):
            _validate(replace(cfg, eci=replace(cfg.eci, url=bad)))
    with pytest.raises(ValueError, match="phase"):
        _validate(replace(cfg, eci=replace(cfg.eci, display_url="http://x:5173/display/phase-1")))


def eci_settings(port, **kw):
    return replace(EciSettings(), enabled=True, url=f"ws://127.0.0.1:{port}/api/v1/show/ws?role=ball-robot",
                   decoder="eci_show_v1", display_url=URL, reconnect_min_s=0.05, reconnect_max_s=0.1, **kw)


async def test_recorded_eci_frames_drive_lead_present_and_raise(system):
    """Replays the recorded ECI frames: robots lower ahead of their phase, stay down while ECI holds
    a visitor there, and rise again after the idle delay once ECI frees the phase."""
    peer = EciPeer()
    async with serve(peer.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        eci = EciAdapter(eci_settings(port), system.storage, system.log)
        coord = PhaseCoordinator(system.manager, system.relay, eci, system.log, lambda: eci.ready,
                                 idle_delay_s=0.3, present_lead_s=4.0)
        await eci.start()
        await coord.start()
        try:
            await wait_for(lambda: eci.ready)
            await system.relay.enable("test")
            await peer.send_raw(FRAMES[6])
            await asyncio.sleep(0.3)
            assert all(system.state(r) in ("HOME", "RELAY") for r in ("R1", "R2", "R3", "R4", "R5"))
            await peer.send_raw(FRAMES[8])                        # Phase 1 due in 3 s (< 4 s lead)
            await wait_for(lambda: system.state("R1") == "PRESENTING", timeout=5)
            await peer.send_raw(FRAMES[14])                       # Phase 2 due in 2.5 s
            await wait_for(lambda: system.state("R2") == "PRESENTING", timeout=5)
            await peer.send_raw(FRAMES[22])                       # visitor waits for PC3
            await wait_for(lambda: system.state("R3") == "PRESENTING", timeout=5)
            assert system.state("R4") != "PRESENTING"             # nothing due for Phase 4 yet
            await peer.send_raw(FRAMES[58])                       # PC1-4 free, PC5 held, PC6 contact form
            await wait_for(lambda: all(system.state(r) == "RELAY" for r in ("R1", "R2", "R3")), timeout=5)
            assert system.state("R5") == "PRESENTING"
            assert peer.received == []                            # observer: nothing is sent to ECI
            assert sum(c is Command.PRESENT for _, c in system.ctl["R4"].sent) == 0
        finally:
            await coord.stop()
            await eci.stop()


async def test_disconnect_holds_robots_and_forgets_phases(system):
    peer = EciPeer()
    async with serve(peer.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        eci = EciAdapter(eci_settings(port), system.storage, system.log)
        await eci.start()
        try:
            await wait_for(lambda: eci.ready)
            await peer.send_raw(FRAMES[27])
            await wait_for(lambda: eci.phase(3) is not None and eci.phase(3).busy)
            await peer.kick()
            await wait_for(lambda: not eci.ready)
            assert eci.phase(3) is None
            await wait_for(lambda: eci.ready and eci.status.connects == 2, timeout=3)
            await peer.send_raw(FRAMES[22])                       # older seq, but a NEW connection: accepted
            await wait_for(lambda: eci.phase(3) is not None and eci.phase(3).station_state == "OFFLINE")
        finally:
            await eci.stop()


def test_kiosk_hosts_eci_display_only_when_robot_can_present(system):
    eci = EciAdapter(replace(EciSettings(), display_url=URL), system.storage, system.log)
    r = system.manager.robots["R2"]
    mode = OperatingMode.PRODUCTION
    r.state = RobotState.HOME
    assert kiosk_view(r, eci, False, mode, automation_active=False)["eci_display_url"] is None
    v = kiosk_view(r, eci, False, mode, automation_active=True)
    assert v["eci_display_url"] == "http://laptop:5173/display/phase-2" and v["view"] == "standby"
    r.state = RobotState.PRESENTING        # lowered: keeps ECI's page even if coordination stops
    v = kiosk_view(r, eci, False, mode, automation_active=False)
    assert v["view"] == "eci_video" and v["video_url"] == "http://laptop:5173/display/phase-2"
    for st in (RobotState.FAULT, RobotState.OFFLINE, RobotState.COMMUNICATION_LOST, RobotState.MAINTENANCE):
        r.state = st
        assert kiosk_view(r, eci, False, mode, automation_active=True)["eci_display_url"] is None
    no_url = EciAdapter(EciSettings(), system.storage, system.log)
    r.state = RobotState.PRESENTING
    v = kiosk_view(r, no_url, False, mode, automation_active=True)
    assert v["eci_display_url"] is None and v["view"] == "presenting"
