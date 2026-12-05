import asyncio
import sqlite3

import pytest

from app.controllers import Command, ControllerStatus, Pose
from app.storage import Storage

from .conftest import System, wait_for


async def test_restart_reconciles_before_any_movement(config):
    # --- first run: R1 starts presenting, R3 owns the ball, then the app "crashes"
    s1 = await System(config, auto=False).start()
    await wait_for(lambda: all(r.state.value == "HOME" for r in s1.manager.robots.values()))
    c = s1.ctl["R1"]
    task = asyncio.create_task(s1.manager.execute("R1", Command.PRESENT, "operator", "tech"))
    await wait_for(lambda: c.sent)
    await c.ack(c.sent[0][0])
    await task
    s1.storage.set_relay_state(7, "R3")
    open_cid = c.sent[0][0]
    await s1.stop()

    # --- second run on the same database
    s2 = System(config, auto=False, connect=False)
    await s2.start()
    try:
        r1 = s2.manager.robots["R1"]
        assert r1.state.value == "OFFLINE"                        # never trusted from storage
        assert r1.last_known["state"] == "PREPARING"              # but shown as last known
        assert s2.storage.get_command(open_cid)["status"] == "ABANDONED"
        assert s2.storage.get_relay_state()["owner"] is None      # virtual ball ownership void
        assert s2.relay.status.enabled is False                   # relay never auto-resumes
        assert any("ABANDONED" in e["message"] for e in s2.log.list(50))
        # the controller finished the PRESENT on its own; status says the screen is down
        s2.ctl["R1"].status = ControllerStatus(pose=Pose.PRESENT)
        await s2.ctl["R1"].connect()
        await wait_for(lambda: s2.state("R1") == "PRESENTING")
        assert all(ctl.sent == [] for ctl in s2.ctl.values())   # nothing was moved to recover
    finally:
        await s2.stop()


async def test_restart_keeps_maintenance_flag(config):
    s1 = await System(config).start()
    await wait_for(lambda: s1.state("R2") == "HOME")
    await s1.manager.enter_maintenance("R2", "tech", "belt")
    await s1.stop()
    s2 = await System(config).start()
    try:
        await wait_for(lambda: s2.state("R2") == "MAINTENANCE")
        await wait_for(lambda: s2.state("R1") == "HOME")
    finally:
        await s2.stop()


async def test_restart_with_open_relay_pass(config):
    s1 = await System(config).start()
    await wait_for(lambda: all(r.state.value == "HOME" for r in s1.manager.robots.values()))
    pid = s1.storage.start_pass(3, "R1", "R2", [])
    s1.storage.set_relay_state(3, "R1")
    await s1.stop()
    s2 = await System(config).start()
    try:
        row = next(p for p in s2.storage.relay_passes() if p["pass_id"] == pid)
        assert row["outcome"] == "ABORTED" and "restarted" in row["detail"]
        assert s2.relay.status.ball_id == 3
    finally:
        await s2.stop()


def test_database_survives_reopen_and_checks_integrity(tmp_path):
    db = str(tmp_path / "x.sqlite3")
    st = Storage(db)
    st.save_robot("R1", "HOME", 1.0, "ok", "HOME", None, True, {"pose": "HOME"})
    st.insert_command("c1", "req", "R1", "PRESENT", "operator", "tech", "COMMISSIONING")
    st.add_fault("R1", "controller", "E1")
    st.close()
    st2 = Storage(db)
    assert st2.integrity_ok()
    assert st2.load_robots()["R1"]["last_status"] == {"pose": "HOME"}
    assert st2.command_by_request("req")["command_id"] == "c1"
    assert st2.open_commands()[0]["command_id"] == "c1"
    with pytest.raises(sqlite3.IntegrityError):          # request ids are unique (idempotency)
        st2.insert_command("c2", "req", "R1", "PRESENT", "operator", "tech", "COMMISSIONING")
    st2.close()


def test_schema_version_mismatch_refuses_to_start(tmp_path):
    db = str(tmp_path / "x.sqlite3")
    st = Storage(db)
    st.set_meta("schema_version", "999")
    st.close()
    with pytest.raises(RuntimeError, match="schema"):
        Storage(db)


def test_log_sequence_continues_across_restarts(tmp_path):
    from app.events import EventLog
    db = str(tmp_path / "x.sqlite3")
    st = Storage(db)
    log = EventLog(st, str(tmp_path / "e.jsonl"))
    log.add("a", "one")
    log.add("a", "two")
    st.close()
    st2 = Storage(db)
    e = EventLog(st2).add("a", "three")
    assert e["seq"] == 3 and len(e["event_id"]) == 32
    lines = (tmp_path / "e.jsonl").read_text().splitlines()
    assert len(lines) == 2 and '"ts"' in lines[0]
    st2.close()
