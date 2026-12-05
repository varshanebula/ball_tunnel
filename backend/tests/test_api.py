import time

from fastapi.testclient import TestClient

from app.main import create_app

from .fakes import FakeController


def client(config, auto=True):
    factory = lambda c: {r.id: FakeController(r.id, auto=auto) for r in c.robots}
    return TestClient(create_app(config, controller_factory=factory, serve_frontend=False))


def wait_state(c, pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        s = c.get("/api/state").json()
        if pred(s):
            return s
        time.sleep(0.02)
    raise AssertionError("state condition not met")


def all_home(s):
    return all(r["state"] == "HOME" for r in s["robots"])


def cmd(c, rid, command, operator="tech", request_id=None):
    return c.post(f"/api/robots/{rid}/command", json={"command": command, "operator": operator,
                                                        "request_id": request_id})


def test_state_shape_and_eci_not_connected(config):
    with client(config) as c:
        s = wait_state(c, all_home)
        assert s["mode"]["mode"] == "COMMISSIONING" and s["mode"]["armed"] is False
        assert s["eci"]["state"] == "NOT_CONNECTED" and s["eci"]["ready"] is False and s["eci"]["phases"] == {}
        assert s["automation"]["active"] is False
        assert "NEBULA ECI show socket is not connected" in s["production_blockers"]
        assert {v["view"] for v in s["views"].values()} == {"standby"}
        assert all(v["eci"]["message"] == "NEBULA ECI connection unavailable" for v in s["views"].values())
        assert all(v["video_url"] is None for v in s["views"].values())
        assert [c["cpu"] for c in s["cpus"]] == ["A", "B", "C"]
        assert c.get("/api/health").json()["db_ok"] is True


def test_operator_name_required(config):
    with client(config) as c:
        wait_state(c, all_home)
        assert cmd(c, "R1", "PRESENT", operator="").status_code == 403
        assert c.post("/api/relay/start", json={}).status_code == 403
        assert c.post("/api/mode", json={"mode": "MAINTENANCE"}).status_code == 403


def test_commissioning_command_and_idempotency(config):
    with client(config) as c:
        wait_state(c, all_home)
        r1 = cmd(c, "R1", "PRESENT", request_id="click-1")
        assert r1.status_code == 200 and r1.json()["duplicate"] is False
        r2 = cmd(c, "R1", "PRESENT", request_id="click-1")
        assert r2.json()["duplicate"] is True and r2.json()["command"]["command_id"] == r1.json()["command"]["command_id"]
        wait_state(c, lambda s: s["robots"][0]["state"] == "PRESENTING")
        assert cmd(c, "R1", "PRESENT").status_code == 409            # invalid in PRESENTING
        assert cmd(c, "R9", "PRESENT").status_code == 404
        assert cmd(c, "R1", "JUMP").status_code == 400
        hist = c.get("/api/robots/R1/history").json()
        assert hist[0]["new_state"] == "PRESENTING" and hist[1]["actor"] == "tech"
        assert c.get("/api/commands?robot=R1").json()[0]["status"] == "DONE"


def test_production_blocked_without_eci(config):
    with client(config) as c:
        wait_state(c, all_home)
        r = c.post("/api/mode", json={"mode": "PRODUCTION", "operator": "lead"})
        assert r.status_code == 403 and "ECI" in r.json()["error"]
        assert c.post("/api/production/arm", json={"operator": "lead"}).status_code == 403


def test_maintenance_mode_rules(config):
    with client(config) as c:
        wait_state(c, all_home)
        assert c.post("/api/mode", json={"mode": "MAINTENANCE", "operator": "lead"}).json()["ok"]
        assert c.post("/api/relay/start", json={"operator": "lead"}).status_code == 403
        assert cmd(c, "R2", "PRESENT").status_code == 403                 # robot not in maintenance
        r = c.post("/api/robots/R2/maintenance", json={"action": "enter", "operator": "lead", "reason": "belt"})
        assert r.json()["robot"]["state"] == "MAINTENANCE"
        assert cmd(c, "R2", "THROW").status_code == 403                   # not a maintenance operation
        assert cmd(c, "R2", "PRESENT").status_code == 200
        wait_state(c, lambda s: s["robots"][1]["in_flight"] is None)
        r = c.post("/api/robots/R2/maintenance", json={"action": "exit", "operator": "lead"})
        assert r.status_code == 200, r.text
        wait_state(c, lambda s: s["robots"][1]["state"] == "PRESENTING")
        # mode survives in the database
        assert c.get("/api/state").json()["mode"]["changed_by"] == "lead"


def test_relay_commissioning_and_views(config):
    with client(config) as c:
        wait_state(c, all_home)
        assert c.post("/api/relay/start", json={"operator": "tech"}).json()["ok"]
        s = wait_state(c, lambda s: s["relay"]["passes"] >= 1, timeout=5)
        assert all(r["state"] == "RELAY" for r in s["robots"])
        assert {v["view"] for v in s["views"].values()} == {"ball"}
        assert c.get("/api/relay/passes").json()[0]["throw_command"]
        assert c.post("/api/relay/settings", json={"grasp_ms": 99999, "operator": "tech"}).status_code == 422
        assert c.post("/api/relay/settings", json={"idle_delay_s": 12, "operator": "tech"}).json()["idle_delay_s"] == 12
        assert c.post("/api/relay/stop", json={"operator": "tech"}).json()["ok"]


def test_fault_flow_via_api(config):
    with client(config) as c:
        wait_state(c, all_home)
        assert c.post("/api/robots/R1/clear_fault", json={"operator": "tech"}).status_code == 409
        assert c.post("/api/robots/R1/verify", json={"operator": "tech"}).json()["robot"]["last_status"]["pose"] == "HOME"


def test_screen_websocket_views_and_preview(config):
    with client(config) as c:
        wait_state(c, all_home)
        with c.websocket_connect("/ws/screen?robot=R3") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "hello" and hello["phase"] == 3 and hello["cpu"] == "B"
            assert ws.receive_json()["view"] == "standby"
            with c.websocket_connect("/ws/screen?robot=R4&preview=1") as pv:
                pv.receive_json()
                cpus = {x["cpu"]: x for x in c.get("/api/state").json()["cpus"]}
                assert cpus["B"]["status"] == "partial" and cpus["B"]["connected"] == 1   # preview not counted
            ws.send_json({"type": "ping", "t0": 1})
            assert ws.receive_json()["type"] in ("pong", "view")
        cpus = {x["cpu"]: x for x in c.get("/api/state").json()["cpus"]}
        assert cpus["B"]["status"] == "offline"
