import asyncio

from app.controllers import Command

from .conftest import System, wait_for


def passes(s, outcome=None):
    rows = s.storage.relay_passes()[::-1]
    return [r for r in rows if outcome is None or r["outcome"] == outcome]


async def test_ball_passes_in_order_with_confirmed_events(system):
    owners = []
    system.manager.on_change = lambda: owners.append(system.relay.status.owner)
    await system.relay.enable("tech")
    await wait_for(lambda: len(passes(system, "CAUGHT")) >= 4, timeout=5)
    caught = passes(system, "CAUGHT")[:4]
    assert [(p["from_robot"], p["to_robot"]) for p in caught] == [("R1", "R2"), ("R2", "R3"), ("R3", "R4"),
                                                                   ("R4", "R5")]
    for p in caught:  # every handover is backed by real command ids and confirmed timestamps
        assert p["throw_command"] and p["catch_command"] and p["released_at"] and p["caught_at"]
        assert system.storage.get_command(p["throw_command"])["status"] in ("ACKED", "DONE")
    await wait_for(lambda: any(p["outcome"] == "EXITED" for p in passes(system)), timeout=5)
    await system.relay.disable("tech", "test over")


async def test_ownership_is_exclusive(system):
    violations = []

    def check():
        holders = [r.id for r in system.manager.robots.values() if r.has_ball]
        if len(holders) > 1:
            violations.append(holders)

    system.manager.on_change = check
    system.relay.on_change = check
    await system.relay.enable("tech")
    await wait_for(lambda: len(passes(system, "CAUGHT")) >= 6, timeout=8)
    await system.relay.disable("tech", "test over")
    assert violations == []


async def test_owner_set_only_after_catch_confirmed(config):
    s = await System(config, auto=True).start()
    try:
        await wait_for(lambda: all(r.state.value == "HOME" for r in s.manager.robots.values()))
        s.ctl["R2"].no_catch = True          # R2 acknowledges CATCH but never reports the catch
        await s.relay.enable("tech")
        await wait_for(lambda: s.state("R2") == "FAULT", timeout=5)
        aborted = passes(s, "ABORTED")
        assert aborted and aborted[0]["to_robot"] == "R2" and aborted[0]["caught_at"] is None
        assert not s.manager.robots["R2"].has_ball
        assert "no CATCH" in s.manager.robots["R2"].fault
        # the relay continues with the remaining robots: R2 is excluded
        await wait_for(lambda: any(p["from_robot"] == "R1" and p["to_robot"] == "R3" and p["outcome"] == "CAUGHT"
                                   for p in passes(s)), timeout=5)
    finally:
        await s.stop()


async def test_missing_release_faults_thrower(config):
    s = await System(config, auto=True).start()
    try:
        await wait_for(lambda: all(r.state.value == "HOME" for r in s.manager.robots.values()))
        s.ctl["R1"].no_release = True
        await s.relay.enable("tech")
        await wait_for(lambda: s.state("R1") == "FAULT", timeout=5)
        p = passes(s)[0]
        assert p["outcome"] == "ABORTED" and p["released_at"] is None and "no RELEASE" in p["detail"]
        assert s.storage.faults("R1", open_only=True)
    finally:
        await s.stop()


async def test_nak_on_throw_drops_ball_without_fault(config):
    s = await System(config, auto=True).start()
    try:
        await wait_for(lambda: all(r.state.value == "HOME" for r in s.manager.robots.values()))
        s.ctl["R1"].nak[Command.THROW] = "safety fence open"
        await s.relay.enable("tech")
        await wait_for(lambda: s.relay.status.aborted >= 1, timeout=5)
        assert s.state("R1") == "RELAY"           # a refusal is not a fault
        assert "safety fence open" in s.relay.status.last_abort
    finally:
        await s.stop()


async def test_unavailable_robots_are_skipped(system):
    await system.manager.enter_maintenance("R2", "tech", "check")
    await system.ctl["R4"].drop()
    await system.relay.enable("tech")
    await wait_for(lambda: len(passes(system, "CAUGHT")) >= 2, timeout=5)
    pairs = [(p["from_robot"], p["to_robot"]) for p in passes(system, "CAUGHT")[:2]]
    assert pairs == [("R1", "R3"), ("R3", "R5")]
    assert passes(system, "CAUGHT")[0]["skipped"] == ["R2"]
    await system.relay.disable("tech", "done")


async def test_robot_without_screen_is_skipped(config):
    from dataclasses import replace
    cfg = replace(config, relay=replace(config.relay, require_screen=True))
    s = await System(cfg).start()
    try:
        await wait_for(lambda: all(r.state.value == "HOME" for r in s.manager.robots.values()))

        class WS:
            async def send_json(self, _):
                pass

        for rid in ("R1", "R3"):
            s.screens.add(rid, WS(), "test")
        await s.relay.enable("tech")
        await wait_for(lambda: passes(s, "CAUGHT"), timeout=5)
        assert (passes(s, "CAUGHT")[0]["from_robot"], passes(s, "CAUGHT")[0]["to_robot"]) == ("R1", "R3")
    finally:
        await s.stop()


async def test_release_request_finishes_relay_action_first(system):
    await system.relay.enable("tech")
    await wait_for(lambda: system.relay.status.owner == "R2" and system.relay.status.phase == "grasping", timeout=5)
    system.relay.release_requests.add("R2")
    # R2 throws on (grasp cut short) instead of dropping the ball
    await wait_for(lambda: any(p["from_robot"] == "R2" and p["outcome"] == "CAUGHT" for p in passes(system)),
                   timeout=5)
    await wait_for(lambda: system.manager.robots["R2"].in_flight is None)
    assert system.relay.status.aborted == 0
    assert "R2" not in system.relay.eligible()
    await system.relay.disable("tech", "done")


async def test_link_loss_during_pass_aborts_without_assuming_success(config):
    s = await System(config, auto=True).start()
    try:
        await wait_for(lambda: all(r.state.value == "HOME" for r in s.manager.robots.values()))
        s.ctl["R2"].no_ack.add(Command.CATCH)
        await s.relay.enable("tech")
        await wait_for(lambda: any(cmd is Command.CATCH for _, cmd in s.ctl["R2"].sent), timeout=5)
        await s.ctl["R2"].drop()
        await wait_for(lambda: s.relay.status.aborted >= 1, timeout=3)
        assert s.state("R2") == "COMMUNICATION_LOST"
        assert not s.manager.robots["R2"].has_ball
    finally:
        await s.stop()


async def test_disable_returns_robots_home_and_persists_owner(system):
    await system.relay.enable("tech")
    await wait_for(lambda: system.relay.status.owner is not None, timeout=3)
    assert system.storage.get_relay_state()["owner"] == system.relay.status.owner
    await system.relay.disable("tech", "end of day")
    assert all(system.state(r) == "HOME" for r in system.manager.robots)
    assert system.storage.get_relay_state()["owner"] is None


async def test_settings_validation(system):
    import pytest
    with pytest.raises(ValueError):
        system.relay.update_settings(grasp_ms=50000)
    assert system.relay.update_settings(grasp_ms=4500).grasp_ms == 4500
    await asyncio.sleep(0)
