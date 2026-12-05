"""Single-robot IO trial: AS terminal client, IO link and the trigger show (ball + output in step).

The controller is FakeAsTerminal, a local test peer modelled on robot 1's live answers. Passing these says
nothing about the physical robot; see the live check in PROJECT_STATUS.md.
"""
import asyncio
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.config import IoTriggerSettings, RobotConfig
from app.events import EventLog
from app.io_link import AsTerminal, IoLink, IoUnavailable, reply_value, strip_telnet
from app.main import create_app
from app.storage import Storage

from .conftest import wait_for
from .fake_as_terminal import FakeAsTerminal
from .fakes import FakeController


@pytest.fixture
def peer():
    p = FakeAsTerminal(on_at_start={2, 4})       # like robot 1: outputs 2 and 4 ON at rest
    yield p
    p.close()


def io_settings(peer, **kw):
    base = dict(enabled=True, robot="R1", host="127.0.0.1", port=peer.port, output=1, lead_ms=60, poll_s=0.05,
                connect_timeout_s=1.0, reconnect_min_s=0.05, reconnect_max_s=0.1)
    return IoTriggerSettings(**{**base, **kw})


def trial_config(config, peer, **kw):
    """Like config.r1-trial.toml: R1 only, no motion link, IO trigger on the fake terminal, short ball times."""
    return replace(config, robots=(RobotConfig(id="R1", phase=1, cpu="A", ip="127.0.0.1"),), cpus={"A": ("R1",)},
                   controllers=replace(config.controllers, driver="none"),
                   relay=replace(config.relay, enter_ms=80, grasp_ms=150, exit_ms=80),
                   io_trigger=io_settings(peer, **kw))


# ---------------------------------------------------------------------- AS terminal client
def test_parsing_helpers():
    assert strip_telnet(b"\xff\xfb\x01 Connecting\r\nlogin: ") == " Connecting\r\nlogin: "
    assert reply_value("TYPE SIG(2)", "TYPE SIG(2) \r\n -1 \r\n>") == -1
    assert reply_value("TYPE BITS(17,14)", "TYPE BITS(17,14) \r\n 17 \r\n>") == 17
    assert reply_value("TYPE SIG(1)", "TYPE SIG(1) \r\n>") is None


def test_terminal_login_read_write_and_input_guard(peer):
    t = AsTerminal("127.0.0.1", peer.port, timeout=1.0)
    assert t.connect() == "AUX3"
    assert t.read_signal(2) is True and t.read_signal(1) is False
    block = t.read_block(1, 30)
    assert [n for n, v in block.items() if v] == [2, 4]
    t.set_signal(1, True)
    assert peer.sig(1) and t.read_signal(1) is True
    t.set_signal(1, False)
    assert not peer.sig(1)
    with pytest.raises(ValueError):          # guard: never sent
        t.set_signal(1001, True)
    assert not any(c == "SIGNAL 1001" for _, c in peer.history)
    t.close()


# ---------------------------------------------------------------------- IO link
async def test_link_connects_polls_writes_and_reconnects(peer, tmp_path):
    storage = Storage(str(tmp_path / "db.sqlite3"))
    link = IoLink(io_settings(peer), EventLog(storage, str(tmp_path / "log.jsonl")))
    await link.start()
    try:
        await wait_for(lambda: link.connected and link.outputs.get(2) is True)
        assert link.terminal == "AUX3" and link.outputs.get(1) is False
        w = await link.set_output(1, True)
        assert w["readback"] is True and peer.sig(1) and link.outputs[1] is True
        await link.set_output(1, False)
        peer.signals[5] = True                       # someone else switches output 5: the poll sees it
        await wait_for(lambda: link.outputs.get(5) is True)
        peer.drop_clients()                          # link loss → reconnect
        await wait_for(lambda: not link.connected, timeout=2)
        await wait_for(lambda: link.connected, timeout=3)
        with pytest.raises(ValueError):
            await link.set_output(1001, True)
    finally:
        await link.stop()
        storage.close()
    with pytest.raises(IoUnavailable):
        await link.set_output(1, True)


# ---------------------------------------------------------------------- trigger show via the API
def client(cfg):
    return TestClient(create_app(cfg, serve_frontend=False))


def wait_state(c, pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        s = c.get("/api/state").json()
        if pred(s):
            return s
        time.sleep(0.01)
    raise AssertionError("state condition not met")


def io_up(s):
    return s["io_trigger"]["link"]["state"] == "CONNECTED"


def test_trigger_plays_ball_and_holds_output_for_its_duration(config, peer):
    cfg = trial_config(config, peer)
    with client(cfg) as c:
        s = wait_state(c, io_up)
        assert [r["id"] for r in s["robots"]] == ["R1"] and s["robots"][0]["state"] == "OFFLINE"
        assert s["views"]["R1"]["view"] == "standby"                    # not "Robot not available"
        assert s["io_trigger"]["durations_ms"]["total"] == 310
        with c.websocket_connect("/ws/screen?robot=R1") as ws:
            assert ws.receive_json()["type"] == "hello"
            ws.receive_json()
            pressed = time.time()
            r = c.post("/api/trigger/start", json={"operator": "tech"})
            assert r.status_code == 200 and r.json()["trigger"]["running"] is True
            msgs = []
            while len([m for m in msgs if m["type"] == "ball"]) < 3:
                msgs.append(ws.receive_json())
        balls = [m for m in msgs if m["type"] == "ball"]
        assert [b["action"] for b in balls] == ["enter", "grasp", "exit"]
        assert any(m["type"] == "view" and m["view"] == "ball" for m in msgs)
        t0 = balls[0]["server_time"]
        assert t0 == pytest.approx(pressed + 0.06, abs=0.05)              # lead_ms ahead of the press
        assert balls[1]["server_time"] == pytest.approx(t0 + 0.08, abs=1e-6)
        assert balls[2]["server_time"] == pytest.approx(t0 + 0.23, abs=1e-6)
        s = wait_state(c, lambda s: not s["io_trigger"]["running"])
        last = s["io_trigger"]["last"]
        assert last["ok"] is True and last["on_readback"] is True and last["off_readback"] is False
        writes = peer.writes(1)
        assert [on for _, on in writes] == [True, False]
        on_at, off_at = writes[0][0], writes[1][0]
        assert on_at - t0 == pytest.approx(0, abs=0.04)                  # ON with the ball start
        assert off_at - on_at == pytest.approx(0.31, abs=0.05)            # ON for the whole ball time
        assert not peer.sig(1) and peer.sig(2) and peer.sig(4)            # 2 and 4 untouched
        assert s["views"]["R1"]["view"] == "standby"
        assert s["io_trigger"]["link"]["outputs"]["1"] is False


def test_stop_mid_show_switches_output_off(config, peer):
    cfg = trial_config(config, peer)
    cfg = replace(cfg, relay=replace(cfg.relay, grasp_ms=3000))
    with client(cfg) as c:
        wait_state(c, io_up)
        c.post("/api/trigger/start", json={"operator": "tech"})
        wait_for_sync(lambda: peer.sig(1))
        assert c.post("/api/trigger/start", json={"operator": "tech"}).status_code == 409   # one at a time
        assert c.post("/api/trigger/stop", json={"operator": "tech"}).status_code == 200
        s = wait_state(c, lambda s: not s["io_trigger"]["running"])
        assert not peer.sig(1) and s["io_trigger"]["last"]["error"] == "stopped"


def test_refused_write_still_plays_ball_and_rules(config, peer):
    cfg = trial_config(config, peer)
    with client(cfg) as c:
        wait_state(c, io_up)
        assert c.post("/api/trigger/start", json={}).status_code == 403                    # operator required
        peer.refuse.add(1)
        with c.websocket_connect("/ws/screen?robot=R1") as ws:
            ws.receive_json(); ws.receive_json()
            c.post("/api/trigger/start", json={"operator": "tech"})
            balls = []
            while len(balls) < 3:
                m = ws.receive_json()
                if m["type"] == "ball":
                    balls.append(m["action"])
        assert balls == ["enter", "grasp", "exit"]                         # the ball is not cut short
        s = wait_state(c, lambda s: s["io_trigger"]["last"] and not s["io_trigger"]["running"])
        last = s["io_trigger"]["last"]
        assert last["ok"] is False and last["error"] is None and "E1078" in last["warning"]
        assert not peer.sig(1)
        peer.refuse.clear()
        assert c.post("/api/mode", json={"mode": "MAINTENANCE", "operator": "tech"}).status_code == 200
        r = c.post("/api/trigger/start", json={"operator": "tech"})
        assert r.status_code == 403 and "COMMISSIONING" in r.json()["error"]


def test_output_held_by_robot_program_warns_but_ball_plays(config, peer):
    """Robot 1 in REPEAT running `expo`: SIGNAL 1 is accepted but output 1 stays OFF."""
    peer.held.add(1)
    with client(trial_config(config, peer)) as c:
        wait_state(c, io_up)
        c.post("/api/trigger/start", json={"operator": "tech"})
        s = wait_state(c, lambda s: s["io_trigger"]["last"] and not s["io_trigger"]["running"])
        last = s["io_trigger"]["last"]
        assert last["error"] is None and last["ok"] is False and last["on_readback"] is False
        assert "did not read back ON" in last["warning"]
        assert [on for _, on in peer.writes(1)] == [True, False]       # still switched OFF at the end


def test_start_refused_without_link_and_output_left_on_is_cleared(config, peer):
    cfg = trial_config(config, replace_port(peer))
    with client(cfg) as c:
        r = c.post("/api/trigger/start", json={"operator": "tech"})
        assert r.status_code == 409 and "not connected" in r.json()["error"]
    peer.signals[1] = True                       # output 1 left ON (e.g. link lost mid-show)
    with client(trial_config(config, peer)) as c:
        wait_state(c, io_up)
        wait_for_sync(lambda: not peer.sig(1))


def test_trigger_disabled_in_normal_config(config):
    factory = lambda cf: {r.id: FakeController(r.id) for r in cf.robots}
    with TestClient(create_app(config, serve_frontend=False, controller_factory=factory)) as c:
        assert c.get("/api/state").json()["io_trigger"] is None
        assert c.post("/api/trigger/start", json={"operator": "tech"}).status_code == 404


# ---------------------------------------------------------------------- helpers
def wait_for_sync(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met")


class _Closed:
    """A port nothing listens on."""
    def __init__(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()


def replace_port(_peer):
    return _Closed()


# ---------------------------------------------------------------------- program + video show
def tiny_mp4(path, ms=400):
    """Just enough MP4 for the duration reader: an 'mvhd' box (timescale 1000)."""
    import struct
    path.write_bytes(b"\x00\x00\x00\x6cmvhd" + b"\x00\x00\x00\x00" + b"\x00" * 8 + struct.pack(">II", 1000, ms))
    return str(path)


def program_config(config, peer, tmp_path, **kw):
    cfg = trial_config(config, peer)
    io = replace(cfg.io_trigger, output=0, program="expo", program_cycles=1, program_max_s=5.0, status_poll_s=0.2,
                 video=tiny_mp4(tmp_path / "ball.mp4"), **kw)
    return replace(cfg, io_trigger=io)


def test_trigger_starts_program_and_video_together(config, peer, tmp_path):
    peer.program_run_s = 0.8                         # robot runs longer than the 0.4 s video
    with client(program_config(config, peer, tmp_path)) as c:
        s = wait_state(c, lambda s: io_up(s) and s["io_trigger"]["link"]["robot_status"])
        t = s["io_trigger"]
        assert t["video"]["duration_ms"] == 400 and t["program"] == "expo"
        assert t["link"]["robot_status"]["ready"] is True
        url = s["views"]["R1"]["trigger_video_url"]
        assert url.startswith("/media/trigger/R1.mp4?v=")
        assert c.get(url).content.startswith(b"\x00\x00\x00\x6cmvhd")
        with c.websocket_connect("/ws/screen?robot=R1") as ws:
            ws.receive_json(); ws.receive_json()
            pressed = time.time()
            assert c.post("/api/trigger/start", json={"operator": "tech"}).status_code == 200
            msgs = []
            while not any(m["type"] == "video" for m in msgs) or \
                    not any(m["type"] == "view" and m["view"] == "trigger_video" for m in msgs):
                msgs.append(ws.receive_json())
        video = next(m for m in msgs if m["type"] == "video")
        assert video["action"] == "play" and video["url"] == url and video["rate"] == 1.0
        t0 = video["server_time"]
        assert t0 == pytest.approx(pressed + 0.06, abs=0.05)
        s = wait_state(c, lambda s: s["io_trigger"]["phase"] == "robot", timeout=2)   # video over, robot still busy
        assert s["views"]["R1"]["view"] == "trigger_video"
        s = wait_state(c, lambda s: not s["io_trigger"]["running"], timeout=4)
        last = s["io_trigger"]["last"]
        assert last["ok"] is True and last["warning"] is None
        execs = [(at, cmd) for at, cmd in peer.history if cmd.startswith("EXECUTE")]
        assert [cmd for _, cmd in execs] == ["EXECUTE expo,1"]
        assert execs[0][0] - t0 == pytest.approx(0, abs=0.04)                    # robot starts with the video
        assert last["program_ms"] == pytest.approx(800, abs=350)
        assert not peer.writes(1)                                                # output 0 = no output
        assert s["views"]["R1"]["view"] == "standby"


def test_trigger_refused_unless_robot_ready(config, peer, tmp_path):
    peer.mode = "TEACH"
    with client(program_config(config, peer, tmp_path)) as c:
        wait_state(c, io_up)
        r = c.post("/api/trigger/start", json={"operator": "tech"})
        assert r.status_code == 409 and "TEACH" in r.json()["error"]
        peer.mode, peer.motor_on = "REPEAT", False
        r = c.post("/api/trigger/start", json={"operator": "tech"})
        assert r.status_code == 409 and "motor power is OFF" in r.json()["error"]
        peer.motor_on = True
        peer.running_program, peer.program_until = "expo", time.time() + 60    # expo looping on its own
        r = c.post("/api/trigger/start", json={"operator": "tech"})
        assert r.status_code == 409 and "already running" in r.json()["error"]
        assert not any(cmd.startswith("EXECUTE") for _, cmd in peer.history)


def test_stop_holds_the_robot_program(config, peer, tmp_path):
    peer.program_run_s = 30
    with client(program_config(config, peer, tmp_path)) as c:
        wait_state(c, io_up)
        assert c.post("/api/trigger/start", json={"operator": "tech"}).status_code == 200
        wait_for_sync(lambda: peer.program_running())
        assert c.post("/api/trigger/stop", json={"operator": "tech"}).status_code == 200
        s = wait_state(c, lambda s: not s["io_trigger"]["running"])
        assert "HOLD" in [cmd for _, cmd in peer.history] and not peer.program_running()
        assert s["io_trigger"]["last"]["error"] == "stopped" and s["io_trigger"]["last"]["program_held"] is True


def test_refused_execute_still_plays_video(config, peer, tmp_path):
    peer.programs = set()                             # EXECUTE answers with an AS error
    with client(program_config(config, peer, tmp_path)) as c:
        wait_state(c, io_up)
        assert c.post("/api/trigger/start", json={"operator": "tech"}).status_code == 200
        s = wait_state(c, lambda s: s["io_trigger"]["last"] and not s["io_trigger"]["running"])
        last = s["io_trigger"]["last"]
        assert last["error"] is None and "P1001" in last["warning"] and last["ok"] is False


def test_screen_hello_carries_frontend_build(config, peer, monkeypatch):
    """Kiosk screens compare this to their own script and reload after an app update."""
    import app.main as main_mod
    monkeypatch.setattr(main_mod, "frontend_build", lambda: "/assets/index-test.js")
    with client(trial_config(config, peer)) as c:
        with c.websocket_connect("/ws/screen?robot=R1") as ws:
            hello = ws.receive_json()
    assert hello["type"] == "hello" and hello["build"] == "/assets/index-test.js"


# ---------------------------------------------------------------------- robot input 1 starts the show
def input_config(config, peer):
    return trial_config(config, peer, input=1001, input_poll_s=0.02)


def events(c):
    return [e["message"] for e in c.get("/api/events?limit=300").json()]

def test_input_1_on_starts_show_once_per_press(config, peer):
    with client(input_config(config, peer)) as c:
        s = wait_state(c, lambda s: io_up(s) and s["io_trigger"]["input_state"] is False)
        assert s["io_trigger"]["input"] == 1001 and s["io_trigger"]["input_armed"] is True
        assert s["io_trigger"]["link"]["inputs"]["1001"] is False
        peer.signals[1001] = True                                    # operator presses: input 1 ON
        s = wait_state(c, lambda s: s["io_trigger"]["runs"] == 1)
        s = wait_state(c, lambda s: not s["io_trigger"]["running"])
        last = s["io_trigger"]["last"]
        assert last["ok"] is True and last["source"] == "robot input 1" and last["by"] == "robot input 1"
        assert 0 < last["reaction_ms"] < 400                         # input read interval + lead_ms
        assert [on for _, on in peer.writes(1)] == [True, False]     # output 1 ON for the show, then OFF
        time.sleep(0.3)                                              # input still held ON: no second show
        assert c.get("/api/state").json()["io_trigger"]["runs"] == 1
        peer.signals[1001] = False
        wait_state(c, lambda s: s["io_trigger"]["input_state"] is False)
        peer.signals[1001] = True                                    # pressed again
        wait_state(c, lambda s: s["io_trigger"]["runs"] == 2)


def test_input_already_on_at_connect_does_not_trigger(config, peer):
    peer.signals[1001] = True
    with client(input_config(config, peer)) as c:
        wait_state(c, lambda s: io_up(s) and s["io_trigger"]["input_state"] is True)
        time.sleep(0.3)
        assert c.get("/api/state").json()["io_trigger"]["runs"] == 0


def test_input_trigger_switched_off_or_wrong_mode_is_ignored(config, peer):
    with client(input_config(config, peer)) as c:
        wait_state(c, lambda s: io_up(s) and s["io_trigger"]["input_state"] is False)
        assert c.post("/api/trigger/input", json={"armed": False}).status_code == 403     # operator required
        r = c.post("/api/trigger/input", json={"armed": False, "operator": "tech"})
        assert r.status_code == 200 and r.json()["trigger"]["input_armed"] is False
        peer.signals[1001] = True
        wait_for_sync(lambda: any("ignored: auto start is switched off" in m for m in events(c)))
        peer.signals[1001] = False
        c.post("/api/trigger/input", json={"armed": True, "operator": "tech"})
        c.post("/api/mode", json={"mode": "MAINTENANCE", "operator": "tech"})
        wait_state(c, lambda s: s["io_trigger"]["input_state"] is False)
        peer.signals[1001] = True
        wait_for_sync(lambda: any("COMMISSIONING only" in m for m in events(c)))
        assert c.get("/api/state").json()["io_trigger"]["runs"] == 0 and not peer.writes(1)


def test_no_input_configured_means_button_only(config, peer):
    with client(trial_config(config, peer)) as c:
        s = wait_state(c, io_up)
        assert s["io_trigger"]["input"] is None and s["io_trigger"]["link"]["inputs"] == {}
        assert c.post("/api/trigger/input", json={"armed": True, "operator": "tech"}).status_code == 409


# ---------------------------------------------------------------------- robot OUTPUT 1 pulse starts the show
def test_short_output_pulse_starts_video_show(config, peer, tmp_path):
    """Robot 1: the operator's trigger shows up as a ~0.15 s pulse on OUTPUT 1; the app only watches it."""
    cfg = trial_config(config, peer, input=1, input_poll_s=0.01, output=0)
    cfg = replace(cfg, io_trigger=replace(cfg.io_trigger, video=tiny_mp4(tmp_path / "ball.mp4")))
    with client(cfg) as c:
        s = wait_state(c, lambda s: io_up(s) and s["io_trigger"]["input_state"] is False)
        assert s["io_trigger"]["input_name"] == "output 1"
        with c.websocket_connect("/ws/screen?robot=R1") as ws:
            ws.receive_json(); ws.receive_json()
            peer.signals[1] = True                      # pulse...
            time.sleep(0.15)
            peer.signals[1] = False                     # ...gone again
            msgs = []
            while not any(m["type"] == "video" for m in msgs):
                msgs.append(ws.receive_json())
        s = wait_state(c, lambda s: not s["io_trigger"]["running"] and s["io_trigger"]["runs"] == 1)
        last = s["io_trigger"]["last"]
        assert last["ok"] is True and last["source"] == "robot output 1" and last["reaction_ms"] < 400
        assert not peer.writes(1)                       # the app never switches the signal it watches


def test_trigger_signal_cannot_be_the_switched_output(config, peer):
    from app.config import _validate
    with pytest.raises(ValueError, match="cannot be the same"):
        _validate(trial_config(config, peer, input=1, output=1))
