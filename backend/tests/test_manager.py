import asyncio

import pytest

from app.controllers import Command, ControllerStatus, Pose
from app.manager import CommandRejected, CommandTimeout, CommunicationLost, DuplicateRequest, TransitionError

from .conftest import System, wait_for


async def test_startup_is_offline_until_status_verified(config):
    s = System(config, connect=False)
    await s.start()
    try:
        assert all(r.state.value == "OFFLINE" for r in s.manager.robots.values())
        await s.ctl["R1"].connect(pose=Pose.HOME)
        await wait_for(lambda: s.state("R1") == "HOME")
        assert s.ctl["R1"].sent == []                       # verification never moves the arm
        hist = s.storage.state_history("R1")
        assert hist[0]["old_state"] == "OFFLINE" and "status verified" in hist[0]["reason"]
    finally:
        await s.stop()


@pytest.mark.parametrize("status,expected", [
    (ControllerStatus(pose=Pose.PRESENT), "PRESENTING"),
    (ControllerStatus(pose=Pose.OTHER), "FAULT"),
    (ControllerStatus(pose=Pose.HOME, error="E6007"), "FAULT"),
    (ControllerStatus(pose=Pose.HOME, estop=True), "FAULT"),
    (ControllerStatus(pose=Pose.HOME, mode="TEACH"), "FAULT"),
])
async def test_reconcile_uses_actual_status(config, status, expected):
    s = System(config, connect=False)
    await s.start()
    try:
        s.ctl["R2"].status = status
        await s.ctl["R2"].connect()
        await wait_for(lambda: s.state("R2") == expected)
        assert s.ctl["R2"].sent == []
    finally:
        await s.stop()


async def test_busy_controller_is_waited_for_not_commanded(config):
    s = System(config, connect=False)
    await s.start()
    try:
        s.ctl["R1"].status = ControllerStatus(pose=Pose.OTHER, busy_command_id="old1")
        await s.ctl["R1"].connect()
        await wait_for(lambda: "still running" in s.manager.robots["R1"].activity)
        assert s.state("R1") == "OFFLINE"
        s.ctl["R1"].status = ControllerStatus(pose=Pose.HOME)
        await wait_for(lambda: s.state("R1") == "HOME", timeout=3)
        assert s.ctl["R1"].sent == []
    finally:
        await s.stop()


async def test_present_lifecycle_requires_ack_and_done(manual):
    s, c = manual, manual.ctl["R1"]
    task = asyncio.create_task(s.manager.execute("R1", Command.PRESENT, "operator", "tech"))
    await wait_for(lambda: c.sent)
    cid = c.sent[0][0]
    assert s.state("R1") == "HOME"                  # nothing changes before the ACK
    await c.ack(cid)
    h = await task
    assert s.state("R1") == "PREPARING"
    await asyncio.sleep(0.1)
    assert s.state("R1") == "PREPARING"             # elapsed time is not success
    await c.evt("DONE", cid)
    assert s.state("R1") == "PRESENTING"
    assert s.storage.get_command(cid)["status"] == "DONE"
    assert h.done.done()


async def test_nak_changes_nothing(manual):
    s, c = manual, manual.ctl["R1"]
    task = asyncio.create_task(s.manager.execute("R1", Command.PRESENT, "operator", "tech"))
    await wait_for(lambda: c.sent)
    await c.nak_now(c.sent[0][0], "screen cable not detected")
    with pytest.raises(CommandRejected, match="screen cable"):
        await task
    assert s.state("R1") == "HOME"
    assert s.storage.get_command(c.sent[0][0])["status"] == "REJECTED"
    assert s.manager.robots["R1"].in_flight is None


async def test_ack_timeout_faults_robot(manual):
    s = manual
    with pytest.raises(CommandTimeout):
        await s.manager.execute("R1", Command.PRESENT, "operator", "tech")
    assert s.state("R1") == "FAULT"
    cmd = s.storage.list_commands("R1")[0]
    assert cmd["status"] == "FAILED" and "no ACK" in cmd["detail"]
    assert s.storage.faults("R1", open_only=True)[0]["source"] == "timeout"


async def test_done_timeout_faults_robot(manual):
    s, c = manual, manual.ctl["R1"]
    task = asyncio.create_task(s.manager.execute("R1", Command.PRESENT, "operator", "tech"))
    await wait_for(lambda: c.sent)
    await c.ack(c.sent[0][0])
    await task
    await wait_for(lambda: s.state("R1") == "FAULT", timeout=2)
    assert "no DONE" in s.manager.robots["R1"].fault


async def test_duplicate_commands_rejected(manual):
    s, c = manual, manual.ctl["R1"]
    task = asyncio.create_task(s.manager.execute("R1", Command.PRESENT, "operator", "tech", request_id="req-1"))
    await wait_for(lambda: c.sent)
    with pytest.raises(TransitionError, match="busy"):
        await s.manager.execute("R1", Command.PRESENT, "operator", "tech")
    with pytest.raises(DuplicateRequest):
        await s.manager.execute("R1", Command.PRESENT, "operator", "tech", request_id="req-1")
    assert len(c.sent) == 1
    await c.ack(c.sent[0][0])
    await task
    await c.evt("DONE", c.sent[0][0])
    with pytest.raises(DuplicateRequest):  # idempotent even after completion
        await s.manager.execute("R1", Command.RAISE, "operator", "tech", request_id="req-1")
    assert len(c.sent) == 1


async def test_invalid_commands_for_state(manual):
    s = manual
    with pytest.raises(TransitionError):
        await s.manager.execute("R1", Command.RAISE, "operator", "tech")      # not presenting
    s.manager.set_relay_active(True)
    with pytest.raises(TransitionError, match="relay scheduler"):
        await s.manager.execute("R1", Command.THROW, "operator", "tech")
    assert manual.ctl["R1"].sent == []


async def test_stale_and_out_of_order_events_rejected(manual):
    s, c = manual, manual.ctl["R1"]
    task = asyncio.create_task(s.manager.execute("R1", Command.THROW, "operator", "tech"))
    await wait_for(lambda: c.sent)
    cid = c.sent[0][0]
    await c.evt("RELEASE", cid)                       # before ACK
    await c.ack(cid)
    await task
    await c.ack(cid)                                  # duplicate ACK
    await c.evt("RELEASE", "someoneelse")             # unknown command
    await c.evt("RELEASE", cid, session="old-session")  # stale session
    await c.evt("DONE", cid)                          # DONE without RELEASE
    await c.evt("RELEASE", cid, seq=10)
    await c.evt("RELEASE", cid, seq=11)               # duplicate RELEASE
    await c.evt("DONE", cid, seq=9)                   # old sequence number
    await c.evt("DONE", cid, seq=12)                  # valid
    evs = s.storage.controller_events("R1")[::-1]
    verdicts = [(e["kind"], e["accepted"]) for e in evs if e["kind"] not in ("LINK_UP",)]
    assert verdicts == [("RELEASE", 0), ("ACK", 1), ("ACK", 0), ("RELEASE", 0), ("RELEASE", 0), ("DONE", 0),
                        ("RELEASE", 1), ("RELEASE", 0), ("DONE", 0), ("DONE", 1)]
    assert s.manager.robots["R1"].counts["rejected_events"] == 7
    assert s.storage.get_command(cid)["status"] == "DONE"


async def test_link_loss_mid_command_then_recovery_without_movement(manual):
    s, c = manual, manual.ctl["R1"]
    task = asyncio.create_task(s.manager.execute("R1", Command.PRESENT, "operator", "tech"))
    await wait_for(lambda: c.sent)
    await c.ack(c.sent[0][0])
    await task
    await c.drop()
    assert s.state("R1") == "COMMUNICATION_LOST"
    assert s.storage.get_command(c.sent[0][0])["status"] == "LINK_LOST"
    with pytest.raises(TransitionError, match="no controller link"):
        await s.manager.execute("R1", Command.RAISE, "operator", "tech")
    # the PRESENT finished while we were disconnected: status shows the screen down
    c.status = ControllerStatus(pose=Pose.PRESENT)
    await c.connect()
    await wait_for(lambda: s.state("R1") == "PRESENTING")
    assert len(c.sent) == 1                           # nothing was re-sent or resumed


async def test_link_loss_fails_waiters(manual):
    s, c = manual, manual.ctl["R1"]
    task = asyncio.create_task(s.manager.execute("R1", Command.PRESENT, "operator", "tech"))
    await wait_for(lambda: c.sent)
    await c.drop()
    with pytest.raises(CommunicationLost):
        await task


async def test_controller_error_event_faults_and_records(system):
    c = system.ctl["R3"]
    await c.evt("ERROR", None, code="E1032", message="servo overload")
    assert system.state("R3") == "FAULT"
    f = system.storage.faults("R3", open_only=True)[0]
    assert f["source"] == "controller" and "servo overload" in f["message"]


async def test_clear_fault_needs_healthy_status(system):
    c = system.ctl["R3"]
    c.status = ControllerStatus(pose=Pose.HOME, error="E1032")
    await c.evt("ERROR", None, message="servo overload")
    assert (await system.manager.clear_fault("R3", "tech")).value == "FAULT"   # controller still in error
    c.status = ControllerStatus(pose=Pose.HOME)      # technician reset the controller
    state = await system.manager.clear_fault("R3", "tech")
    assert state.value == "HOME"
    assert system.storage.faults("R3", open_only=True) == []
    assert system.storage.faults("R3")[0]["cleared_by"] == "tech"


async def test_fault_out_of_pose_needs_supervised_home(system):
    c = system.ctl["R4"]
    c.status = ControllerStatus(pose=Pose.OTHER)
    await c.evt("ERROR", None, message="collision detected")
    with pytest.raises(TransitionError, match="clear the fault first"):
        await system.manager.execute("R4", Command.HOME, "operator", "tech")
    assert (await system.manager.clear_fault("R4", "tech")).value == "FAULT"   # healthy, but not in a pose
    h = await system.manager.execute("R4", Command.HOME, "operator", "tech")
    await h.wait_done(1)
    assert system.state("R4") == "HOME"


async def test_maintenance_enter_exit(system):
    await system.manager.enter_maintenance("R2", "tech", "gripper check")
    assert system.state("R2") == "MAINTENANCE"
    h = await system.manager.execute("R2", Command.PRESENT, "operator", "tech")
    await h.wait_done(1)
    assert system.state("R2") == "MAINTENANCE"        # stays in maintenance while operated
    assert (await system.manager.exit_maintenance("R2", "tech")).value == "PRESENTING"


async def test_history_records_reason_actor_and_time(system):
    h = await system.manager.execute("R5", Command.PRESENT, "operator", "alice")
    await h.wait_done(1)
    rows = system.storage.state_history("R5")
    assert [r["new_state"] for r in rows[:2]] == ["PRESENTING", "PREPARING"]
    assert rows[1]["actor"] == "alice" and rows[1]["at"] > 0 and "acknowledged" in rows[1]["reason"]
