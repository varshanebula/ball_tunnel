"""Run loop: ticked robots one after another, each started by its start output, waiting for its busy signal."""
import time
from dataclasses import replace

import pytest

from app.config import RobotConfig

from .fake_as_terminal import FakeAsTerminal
from .test_io_trigger import client, tiny_mp4, trial_config, wait_state

RUN_S = 0.6          # each fake robot holds output 6 ON this long after its output 1 goes ON


def robot_peer():
    p = FakeAsTerminal(on_at_start={2, 4})
    p.cycle = (1, 6, RUN_S)          # output 1 ON starts the robot; it holds output 6 ON while it runs
    return p


@pytest.fixture
def peers():
    ps = [robot_peer() for _ in range(3)]
    yield ps
    for p in ps:
        p.close()


def loop_config(config, peers, tmp_path):
    """R1-R3; R1's trigger from the config file: start output 1, busy/trigger signal output 6, 0.3 s video."""
    cfg = trial_config(config, peers[0], output=1, input=6, input_poll_s=0.02,
                       video=tiny_mp4(tmp_path / "ball.mp4", ms=300))
    return replace(cfg, robots=tuple(RobotConfig(id=f"R{i}", phase=i, cpu="A", ip="127.0.0.1") for i in (1, 2, 3)),
                   cpus={"A": ("R1", "R2", "R3")})


def links_up(s, n):
    return len(s["triggers"]) == n and all(t["link"]["state"] == "CONNECTED" for t in s["triggers"])


def enable(c, robot, peer):
    r = c.post(f"/api/stations/{robot}", json={"operator": "tech", "enabled": True, "port": peer.port,
                                                    "output": 1})
    assert r.status_code == 200, r.text


def loop_events(c):
    return [e["message"] for e in reversed(c.get("/api/events?limit=300").json()) if e["kind"] == "loop"]


def test_loop_runs_ticked_robots_in_order_and_waits_for_each(config, peers, tmp_path):
    with client(loop_config(config, peers, tmp_path)) as c:
        enable(c, "R3", peers[2])                                  # R2 stays unticked: not part of the loop
        wait_state(c, lambda s: links_up(s, 2))
        r = c.post("/api/loop/settings", json={"operator": "tech", "rounds": 2, "gap_s": 0.1, "grace_s": 0.5})
        assert r.status_code == 200
        t0 = time.time()
        assert c.post("/api/loop/start", json={"operator": "tech"}).status_code == 200
        assert c.post("/api/loop/start", json={"operator": "tech"}).status_code == 409        # once
        assert c.post("/api/trigger/start", json={"operator": "tech"}).status_code == 409     # loop owns shows
        s = wait_state(c, lambda s: s["loop"]["running"] and s["loop"]["current"] == "R1")
        assert s["loop"]["order"] == ["R1", "R3"]
        s = wait_state(c, lambda s: not s["loop"]["running"], timeout=10)
        took = time.time() - t0
        lp = s["loop"]
        assert lp["round"] == 2 and lp["steps"] == 4 and lp["stop_reason"] == "2 round(s) done"
        assert [h["robot"] for h in reversed(lp["history"])] == ["R1", "R3", "R1", "R3"]
        assert all(h["result"] == "done" and h["robot_ms"] >= RUN_S * 1000 for h in lp["history"])
        assert took >= 4 * RUN_S
        assert peers[0].cycles == 2 and peers[2].cycles == 2 and peers[1].cycles == 0
        assert not peers[1].history                                # R2 never contacted
        # robot 1 and 3 never overlapped: R3's start output went ON only after R1's busy signal was OFF
        on1 = [t for t, on in peers[0].writes(1) if on]
        on3 = [t for t, on in peers[2].writes(1) if on]
        assert on1[0] + RUN_S < on3[0] < on1[1] < on3[1]
        # the robots' own signal (output 6 going ON) did not start extra shows
        runs = {t["robot"]: t["runs"] for t in s["triggers"]}
        assert runs == {"R1": 2, "R3": 2}
        assert all(t["last"]["by"] == "loop" for t in s["triggers"])


def test_loop_skips_unreachable_robot_and_stops_cleanly(config, peers, tmp_path):
    with client(loop_config(config, peers, tmp_path)) as c:
        enable(c, "R2", peers[1])
        enable(c, "R3", peers[2])
        wait_state(c, lambda s: links_up(s, 3))
        peers[1].close()                                           # R2's controller goes away
        wait_state(c, lambda s: next(t for t in s["triggers"] if t["robot"] == "R2")["link"]["state"] != "CONNECTED")
        c.post("/api/loop/settings", json={"operator": "tech", "rounds": 0, "gap_s": 0.05, "grace_s": 0.3})
        assert c.post("/api/loop/start", json={"operator": "tech"}).status_code == 200
        s = wait_state(c, lambda s: s["loop"]["round"] == 2 and s["loop"]["current"] == "R1"
                       and s["loop"]["phase"] in ("show", "waiting"), timeout=10)
        assert s["loop"]["steps"] >= 3
        msgs = loop_events(c)
        assert any("Round 1: R2 skipped: not connected" in m for m in msgs)
        assert c.post("/api/loop/stop", json={"operator": "tech"}).status_code == 200
        s = wait_state(c, lambda s: not s["loop"]["running"] and not any(t["running"] for t in s["triggers"]))
        assert not peers[0].sig(1) and not peers[2].sig(1)         # start outputs left OFF
        assert s["loop"]["stop_reason"].startswith("stopped by operator")


def test_loop_rules_and_settings(config, peers, tmp_path):
    cfg = loop_config(config, peers, tmp_path)
    with client(cfg) as c:
        wait_state(c, lambda s: links_up(s, 1))
        assert c.post("/api/loop/start", json={}).status_code == 403                         # operator required
        for bad in ({"rounds": -1}, {"gap_s": 9999}, {"max_step_s": 1}):
            assert c.post("/api/loop/settings", json={"operator": "tech", **bad}).status_code == 422
        assert c.post("/api/loop/settings", json={"operator": "tech", "rounds": 3, "wait_done": False}).status_code == 200
        c.post("/api/mode", json={"operator": "tech", "mode": "MAINTENANCE"})
        r = c.post("/api/loop/start", json={"operator": "tech"})
        assert r.status_code == 409 and "COMMISSIONING" in r.json()["error"]
        c.post("/api/stations/R1", json={"operator": "tech", "enabled": False})
        c.post("/api/mode", json={"operator": "tech", "mode": "COMMISSIONING"})
        r = c.post("/api/loop/start", json={"operator": "tech"})
        assert r.status_code == 409 and "no robot trigger is ticked" in r.json()["error"]
    with client(cfg) as c:                                         # settings kept across restarts
        assert c.get("/api/state").json()["loop"]["settings"]["rounds"] == 3


def test_total_video_time_is_split_equally_over_ticked_robots(config, peers, tmp_path):
    with client(loop_config(config, peers, tmp_path)) as c:
        enable(c, "R2", peers[1])
        enable(c, "R3", peers[2])
        wait_state(c, lambda s: links_up(s, 3))
        assert c.post("/api/loop/settings", json={"operator": "tech", "total_s": 0.5}).status_code == 422  # 1 s min
        r = c.post("/api/loop/settings", json={"operator": "tech", "total_s": 1.5, "rounds": 1, "gap_s": 0.05,
                                                "grace_s": 0.3})
        assert r.status_code == 200
        s = c.get("/api/state").json()
        assert s["loop"]["share_ms"] == 500 and s["loop"]["video_ms"] == {"R1": 500, "R2": 500, "R3": 500}
        assert s["loop"]["video_rate"]["R1"] == 0.6                 # 0.3 s video stretched over 0.5 s
        with c.websocket_connect("/ws/screen?screen=R1") as w1, c.websocket_connect("/ws/screen?screen=R3") as w3:
            for w in (w1, w3):
                w.receive_json(); w.receive_json()
            assert c.post("/api/loop/start", json={"operator": "tech"}).status_code == 200
            v1 = next(m for m in iter(w1.receive_json, None) if m["type"] == "video")
            v3 = next(m for m in iter(w3.receive_json, None) if m["type"] == "video")
        assert v1["duration_ms"] == v3["duration_ms"] == 500 and v1["rate"] == 0.6
        s = wait_state(c, lambda s: not s["loop"]["running"], timeout=10)
        assert [h["show_ms"] for h in s["loop"]["history"]] == [500, 500, 500]
        assert all(t["last"]["show_ms"] == 500 for t in s["triggers"])
        # each robot's own length is untouched (used again when the total is 0 and by single triggers)
        assert s["io_trigger"]["video"]["show_ms"] == 300 and s["io_trigger"]["durations_ms"]["total"] == 300
        assert all(st["video_length_s"] == 0 for st in s["stations"])
        # one robot fewer: the same total is split over two
        c.post("/api/stations/R3", json={"operator": "tech", "enabled": False})
        s = c.get("/api/state").json()
        assert s["loop"]["share_ms"] == 750 and s["loop"]["video_rate"]["R2"] == 0.4
        c.post("/api/loop/settings", json={"operator": "tech", "total_s": 0})
        assert c.get("/api/state").json()["loop"]["video_ms"] == {"R1": 300, "R2": 300}
