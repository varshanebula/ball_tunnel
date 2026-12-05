import asyncio
from dataclasses import replace

import pytest

from app.config import load_config
from app.events import EventLog
from app.manager import RobotStateManager
from app.relay import BallRelay
from app.screens import ScreenHub
from app.storage import Storage

from .fakes import FakeController


@pytest.fixture
def config(tmp_path):
    cfg = load_config()
    return replace(
        cfg,
        data_dir=str(tmp_path / "data"),
        relay=replace(cfg.relay, grasp_ms=30, enter_ms=10, exit_ms=10, flight_min_ms=10, flight_max_ms=40,
                      flight_per_skip_ms=10, respawn_ms=20, require_screen=False),
        controllers=replace(cfg.controllers, ack_timeout_s=0.25, status_timeout_s=0.2, release_timeout_s=0.3,
                            catch_timeout_s=0.3,
                            done_timeout_s={"HOME": 0.6, "PRESENT": 0.6, "RAISE": 0.6, "THROW": 0.6, "CATCH": 0.6}),
        # tests never reach a real ECI on this machine; ECI tests start their own local test peer
        eci=replace(cfg.eci, enabled=False),
    )


class System:
    """Manager + relay wired to test-only FakeControllers and a real SQLite database."""

    def __init__(self, config, auto=True, connect=True):
        import os
        os.makedirs(config.data_dir, exist_ok=True)
        self.config = config
        self.storage = Storage(config.db_path)
        self.log = EventLog(self.storage, config.log_path)
        self.ctl = {r.id: FakeController(r.id, auto=auto) for r in config.robots}
        for c in self.ctl.values():
            c.connect_on_start = connect
        self.manager = RobotStateManager(config, self.ctl, self.storage, self.log)
        self.screens = ScreenHub(config)
        self.relay = BallRelay(config, self.manager, self.screens, self.storage, self.log)

    async def start(self):
        self.relay.recover()
        await self.manager.start()
        return self

    async def stop(self):
        await self.relay.stop()
        await self.manager.stop()
        self.storage.close()

    def state(self, rid):
        return self.manager.robots[rid].state.value


@pytest.fixture
async def system(config):
    s = await System(config).start()
    await wait_for(lambda: all(r.state.value == "HOME" for r in s.manager.robots.values()))
    yield s
    await s.stop()


@pytest.fixture
async def manual(config):
    """Controllers connected but every response is sent explicitly by the test."""
    s = await System(config, auto=False).start()
    await wait_for(lambda: all(r.state.value == "HOME" for r in s.manager.robots.values()))
    yield s
    await s.stop()


async def wait_for(pred, timeout=3.0, step=0.005):
    end = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < end:
        if pred():
            return True
        await asyncio.sleep(step)
    raise AssertionError("condition not met in time")
