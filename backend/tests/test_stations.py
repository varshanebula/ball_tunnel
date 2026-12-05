"""Dashboard-edited settings: per-robot triggers (several robots), video length, and kiosk screen assignment."""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from app.config import RobotConfig

from .fake_as_terminal import FakeAsTerminal
from .test_io_trigger import client, io_up, tiny_mp4, trial_config, wait_state


@pytest.fixture
def peer():
    p = FakeAsTerminal(on_at_start={2, 4})
    yield p
    p.close()


def two_robot_config(config, peer, tmp_path, **kw):
    """R1 trigger from the config file (video, no output); R2 configured but its trigger off until enabled."""
    cfg = trial_config(config, peer, output=0, video=tiny_mp4(tmp_path / "ball.mp4", ms=400), **kw)
    return replace(cfg, robots=(RobotConfig(id="R1", phase=1, cpu="A", ip="127.0.0.1"),
                                RobotConfig(id="R2", phase=2, cpu="A", ip="127.0.0.1")),
                   cpus={"A": ("R1", "R2")})


def until(ws, pred, limit=50):
    for _ in range(limit):
        m = ws.receive_json()
        if pred(m):
            return m
    raise AssertionError("message not received")


def test_video_length_stretches_or_cuts_the_video(config, peer, tmp_path):
    with client(two_robot_config(config, peer, tmp_path, video_length_s=0.8)) as c:
        s = wait_state(c, io_up)
        v = s["io_trigger"]["video"]
        assert v["duration_ms"] == 400 and v["show_ms"] == 800 and v["rate"] == 0.5 and v["fit"] == "stretch"
        assert s["io_trigger"]["durations_ms"]["total"] == 800
        with c.websocket_connect("/ws/screen?screen=R1") as ws:
            ws.receive_json(); ws.receive_json()
            assert c.post("/api/trigger/start", json={"operator": "tech"}).status_code == 200
            video = until(ws, lambda m: m["type"] == "video")
        assert video["rate"] == 0.5 and video["duration_ms"] == 800 and video["video_ms"] == 400
        wait_state(c, lambda s: not s["io_trigger"]["running"], timeout=3)

        r = c.post("/api/stations/R1", json={"operator": "tech", "video_fit": "cut", "video_length_s": 0.6})
        assert r.status_code == 200, r.text
        s = wait_state(c, io_up)
        v = s["io_trigger"]["video"]
        assert v["show_ms"] == 600 and v["rate"] == 1.0 and s["io_trigger"]["durations_ms"]["total"] == 600


def test_station_settings_are_validated_saved_and_kept(config, peer, tmp_path):
    cfg = two_robot_config(config, peer, tmp_path)
    with client(cfg) as c:
        wait_state(c, io_up)
        bad = [{"video_length_s": 100}, {"input": 1001, "output": 1001}, {"video": "relative.mp4"},
               {"video": str(tmp_path / "missing.mp4")}, {"video_fit": "loop"}]
        for body in bad:
            r = c.post("/api/stations/R1", json={"operator": "tech", **body})
            assert r.status_code == 422, body
        assert c.post("/api/stations/R1", json={"video_length_s": 2}).status_code == 403     # operator required
        assert c.post("/api/stations/R9", json={"operator": "tech"}).status_code == 404
        r = c.post("/api/stations/R1", json={"operator": "tech", "input": 6, "video_length_s": 2.5})
        assert r.status_code == 200
        st = {x["robot"]: x for x in r.json()["stations"]}
        assert st["R1"]["input"] == 6 and st["R1"]["input_name"] == "output 6" and st["R1"]["video_length_s"] == 2.5
        assert st["R2"]["enabled"] is False and st["R2"]["host"] == "127.0.0.1"
    saved = json.loads((Path(cfg.data_dir) / "ui-settings.json").read_text())
    assert saved["stations"]["R1"]["input"] == 6
    with client(cfg) as c:                                       # restart: the dashboard settings win
        s = wait_state(c, io_up)
        assert s["io_trigger"]["input"] == 6 and s["io_trigger"]["video"]["show_ms"] == 2500


def test_second_robot_trigger_plays_only_on_its_own_screen(config, peer, tmp_path):
    with client(two_robot_config(config, peer, tmp_path)) as c:
        s = wait_state(c, io_up)
        assert [t["robot"] for t in s["triggers"]] == ["R1"]
        assert c.post("/api/trigger/start", json={"operator": "tech", "robot": "R2"}).status_code == 404
        r = c.post("/api/stations/R2", json={"operator": "tech", "enabled": True, "port": peer.port,
                                             "video_length_s": 0.5})
        assert r.status_code == 200, r.text
        s = wait_state(c, lambda s: len(s["triggers"]) == 2 and all(t["link"]["state"] == "CONNECTED"
                                                                   for t in s["triggers"]))
        assert s["views"]["R2"]["trigger_video_url"].startswith("/media/trigger/R2.mp4")
        with c.websocket_connect("/ws/screen?screen=R1") as w1, c.websocket_connect("/ws/screen?screen=R2") as w2:
            w1.receive_json(); w1.receive_json(); w2.receive_json(); w2.receive_json()
            assert c.post("/api/trigger/start", json={"operator": "tech", "robot": "R2"}).status_code == 200
            video = until(w2, lambda m: m["type"] == "video")
            assert video["robot"] == "R2" and video["duration_ms"] == 500
            s = wait_state(c, lambda s: s["views"]["R2"]["view"] == "trigger_video")
            assert s["views"]["R1"]["view"] == "standby"
        s = wait_state(c, lambda s: not any(t["running"] for t in s["triggers"]) and s["triggers"][1]["runs"] == 1)
        assert s["triggers"][0]["runs"] == 0
        r = c.post("/api/stations/R2", json={"operator": "tech", "enabled": False})
        assert r.status_code == 200
        assert [t["robot"] for t in c.get("/api/state").json()["triggers"]] == ["R1"]


def test_screens_are_assigned_and_identified_from_the_dashboard(config, peer, tmp_path):
    cfg = two_robot_config(config, peer, tmp_path)
    with client(cfg) as c:
        wait_state(c, io_up)
        with c.websocket_connect("/ws/screen?screen=Left") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello" and hello["view"] == "unassigned" and hello["screen"] == "Left"
            ws.receive_json()
            scr = {x["name"]: x for x in c.get("/api/state").json()["screens"]}
            assert scr["Left"]["robot"] is None and scr["Left"]["clients"] == 1
            assert c.post("/api/screens/Left", json={"operator": "tech", "robot": "R9"}).status_code == 422
            assert c.post("/api/screens/Left", json={"operator": "tech", "robot": "R2"}).status_code == 200
            hello = until(ws, lambda m: m["type"] == "hello")
            assert hello["robot"] == "R2" and hello["view"] == "unavailable" and hello["screen"] == "Left"
            assert c.post("/api/screens/Left/identify").json()["screens"] == 1
            ident = until(ws, lambda m: m["type"] == "identify")
            assert ident["screen"] == "Left" and ident["robot"] == "R2"
            assert c.post("/api/screens/Left/forget", json={"operator": "tech"}).status_code == 409
            # the trigger on R1 does not reach a screen showing R2
            assert c.post("/api/trigger/start", json={"operator": "tech"}).status_code == 200
            s = wait_state(c, lambda s: s["io_trigger"]["last"] is not None)
            assert s["io_trigger"]["last"]["screens"] == 0
        with pytest.raises(Exception):
            with c.websocket_connect("/ws/screen?screen=bad name") as ws:
                ws.receive_json()
    with client(cfg) as c:                                       # kept across restarts
        assert {x["name"]: x["robot"] for x in c.get("/api/state").json()["screens"]}["Left"] == "R2"
