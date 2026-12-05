"""FastAPI application: wiring, REST API, WebSockets and the built frontend (one port, 7000).

Module boundaries
  eci.py          ECI show-socket observer (read-only, decoder eci_show_v1)
  automation.py   event processing: ECI phase info → robot decisions (PRODUCTION only)
  manager.py      robot state machines, command lifecycle, reconciliation
  relay.py        ball relay scheduler
  controllers/    Kawasaki controller communication
  kiosk.py        kiosk screen views;  screens.py  kiosk connections / CPU status
  modes.py        operating modes;     storage.py  SQLite;  events.py  structured log
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .automation import PhaseCoordinator
from .config import Config, load_config
from .controllers import Command, KawasakiTcpController, NoMotionController, RobotController
from .eci import EciAdapter
from .events import EventLog
from .config import IoTriggerSettings, validate_io_trigger
from .io_link import IoLink, TerminalFactory
from .media import mp4_duration_ms
from .stations import SCREEN_NAME, UiSettings
from .trigger import TriggerError, TriggerShow, signal_name
from .kiosk import kiosk_view, unassigned_view
from .loop import LoopError, TriggerLoop
from .manager import (CommandRejected, CommandTimeout, CommunicationLost, DuplicateRequest, RobotStateManager,
                      TransitionError)
from .models import OperatingMode, RobotState
from .modes import (ModeController, ModeError, check_operator_command, check_relay_start, production_blockers,
                    require_operator)
from .relay import BallRelay
from .screens import ScreenHub
from .storage import Storage

FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def frontend_build() -> str | None:
    """The built page's script path (changes on every frontend build); kiosk screens reload when theirs differs."""
    try:
        m = re.search(r'src="(/assets/[^"]+\.js)"', (FRONTEND_DIST / "index.html").read_text(encoding="utf-8"))
    except OSError:
        return None
    return m.group(1) if m else None
VERSION = "0.3.0"


def _local_addresses() -> list[str]:
    """This laptop's IPv4 addresses (for the screen links shown on the dashboard)."""
    try:
        addrs = socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        return []
    return sorted({a for a in addrs if not a.startswith("127.")})

ControllerFactory = Callable[[Config], dict[str, RobotController]]


def default_controllers(config: Config) -> dict[str, RobotController]:
    c = config.controllers
    if c.driver == "none":
        return {r.id: NoMotionController(r.id) for r in config.robots}
    if c.driver != "kawasaki_tcp":
        raise ValueError(f"unknown controller driver {c.driver!r}")
    return {r.id: KawasakiTcpController(r.id, r.ip, r.port or c.port, c) for r in config.robots}


class Services:
    """All long-lived objects of one running app."""

    def __init__(self, config: Config, controller_factory: ControllerFactory | None = None,
                 eci_adapter: EciAdapter | None = None, io_terminal_factory: TerminalFactory | None = None):
        self.config = config
        self.started_at = time.time()
        Path(config.data_dir).mkdir(parents=True, exist_ok=True)
        self.storage = Storage(config.db_path)
        self.log = EventLog(self.storage, config.log_path)
        self.modes = ModeController(self.storage, self.log, config.initial_mode)
        self.screens = ScreenHub(config)
        self.dashboards: set[WebSocket] = set()
        self.controllers = (controller_factory or default_controllers)(config)
        self.manager = RobotStateManager(config, self.controllers, self.storage, self.log,
                                         mode_getter=lambda: self.modes.mode, on_change=self.changed)
        self.relay = BallRelay(config, self.manager, self.screens, self.storage, self.log, on_change=self.changed)
        self.eci = eci_adapter or EciAdapter(config.eci, self.storage, self.log, on_change=self.changed)
        self.eci.add_listener(self._eci_changed)
        self.automation = PhaseCoordinator(self.manager, self.relay, self.eci, self.log,
                                           is_active=self.automation_active, idle_delay_s=config.eci.idle_delay_s,
                                           present_lead_s=config.eci.present_lead_s)
        # robot triggers: per robot an AS terminal link + trigger show ([io_trigger] enabled = true is the master
        # switch; each robot's settings are edited on the dashboard and kept in data_dir/ui-settings.json)
        self.ui = UiSettings(config)
        self.ios: dict[str, IoLink] = {}
        self.triggers: dict[str, TriggerShow] = {}
        self._io_factory = io_terminal_factory
        self._durations: dict[str, tuple[float, int | None]] = {}
        if config.io_trigger.enabled:
            for st in self.ui.stations():
                if not st.enabled:
                    continue
                try:
                    validate_io_trigger(st, config, prefix="")
                except ValueError as exc:
                    self.log.add("trigger", f"{st.robot} trigger not started, fix its settings: {exc}",
                                 robot=st.robot, level="error")
                    continue
                self._build_station(st)
        self.server_addresses = _local_addresses()
        self.loop = TriggerLoop(self, self.log, self.changed)
        self._dirty = asyncio.Event()
        self._pusher: asyncio.Task | None = None
        self._last_views: dict[str, str] = {}
        self._last_eci_ready = False

    # ------------------------------------------------------------------ robot triggers & screens
    def _build_station(self, st: IoTriggerSettings) -> IoLink:
        kw = {"terminal_factory": self._io_factory} if self._io_factory else {}
        io = IoLink(st, self.log, on_change=self.changed, **kw)
        t = TriggerShow(st, io, self.screens, self.log, relay_settings=lambda: self.relay.settings,
                        on_change=self.changed)
        t.allowed = lambda: None if self.modes.mode is OperatingMode.COMMISSIONING else \
            f"mode is {self.modes.mode.value}, the trigger works in COMMISSIONING only"
        t.loop_owns = lambda: self.loop.running
        self.ios[st.robot], self.triggers[st.robot] = io, t
        return io

    def ordered_triggers(self) -> list[TriggerShow]:
        order = {r.id: i for i, r in enumerate(self.config.robots)}
        return sorted(self.triggers.values(), key=lambda t: order.get(t.robot, 99))

    @property
    def trigger(self) -> TriggerShow | None:
        """The first robot trigger (requests that name no robot use it)."""
        ts = self.ordered_triggers()
        return ts[0] if ts else None

    async def update_station(self, robot_id: str, changes: dict, actor: str) -> IoTriggerSettings:
        if not self.config.io_trigger.enabled:
            raise TriggerError("robot triggers are switched off in the config file ([io_trigger] enabled = false)")
        old = self.triggers.get(robot_id)
        if old and old.running:
            raise TriggerError(f"a show is running on {robot_id}: stop it first")
        before = self.ui.station(robot_id)
        new = self.ui.update_station(robot_id, changes)            # ValueError when invalid
        if old:
            self.triggers.pop(robot_id, None)
            await self.ios.pop(robot_id).stop()
        if new.enabled:
            await self._build_station(new).start()
        diff = [f"{k} {getattr(before, k)!r} → {getattr(new, k)!r}" for k in changes
                if hasattr(new, k) and getattr(before, k) != getattr(new, k)]
        self.log.add("operator", f"{robot_id} trigger settings changed by {actor}: "
                     + ("; ".join(diff) if diff else "no change"), robot=robot_id)
        self.changed()
        return new

    def video_duration_ms(self, path: str) -> int | None:
        try:
            mtime = Path(path).stat().st_mtime
        except OSError:
            return None
        cached = self._durations.get(path)
        if not cached or cached[0] != mtime:
            cached = (mtime, mp4_duration_ms(path))
            self._durations[path] = cached
        return cached[1]

    def stations_snapshot(self) -> list[dict] | None:
        if not self.config.io_trigger.enabled:
            return None
        out = []
        for st in self.ui.stations():
            t = self.triggers.get(st.robot)
            natural = self.video_duration_ms(st.video) if st.video else None
            out.append({
                "robot": st.robot, "enabled": st.enabled, "active": t is not None, "running": bool(t and t.running),
                "host": st.host, "port": st.port, "input": st.input,
                "input_name": signal_name(st.input) if st.input else None, "output": st.output,
                "video": st.video, "video_name": Path(st.video).name if st.video else None,
                "video_ms": natural, "video_length_s": st.video_length_s, "video_fit": st.video_fit,
                "lead_ms": st.lead_ms, "program": st.program or None,
                "link": t.link.state if t else None,
            })
        return out

    def screen_view(self, robot_id: str | None, name: str) -> dict:
        if robot_id and robot_id in self.manager.robots:
            return {**self.views()[robot_id], "screen": name}
        return unassigned_view(name, self.modes.mode, self.eci)

    def screens_snapshot(self) -> list[dict]:
        known = self.ui.known_screens()
        out: dict[str, dict] = {}
        for c in self.screens.clients:
            e = out.setdefault(c.name, {"name": c.name, "robot": c.robot_id, "clients": 0, "addresses": [],
                                        "connected_at": c.connected_at, "last_seen": c.last_seen,
                                        "assigned": c.name in known})
            e["clients"] += 1
            if c.address not in e["addresses"]:
                e["addresses"].append(c.address)
            e["last_seen"] = max(e["last_seen"], c.last_seen)
        for name, rid in known.items():
            out.setdefault(name, {"name": name, "robot": rid or None, "clients": 0, "addresses": [],
                                  "connected_at": None, "last_seen": None, "assigned": True})
        return sorted(out.values(), key=lambda e: (e["robot"] is None, e["robot"] or "", e["name"]))

    async def assign_screen(self, name: str, robot_id: str | None, actor: str) -> None:
        self.ui.assign_screen(name, robot_id)                       # ValueError when invalid
        for c in self.screens.named(name):
            c.robot_id = robot_id
            await self.screens.send_client(c, {"type": "hello", "server_time": time.time(),
                                               "build": frontend_build(), **self.screen_view(robot_id, name)})
        self.log.add("screen", f"Screen {name} now shows {robot_id or 'nothing (not assigned)'} (set by {actor})",
                     robot=robot_id)
        self.changed()

    async def identify_screen(self, name: str) -> int:
        n = 0
        for c in self.screens.named(name):
            n += await self.screens.send_client(c, {"type": "identify", "screen": name, "robot": c.robot_id,
                                                    "server_time": time.time()})
        return n

    def automation_active(self) -> bool:
        return self.modes.mode is OperatingMode.PRODUCTION and self.modes.armed and self.eci.ready

    # ------------------------------------------------------------------ ECI failure policy ("hold")
    def _eci_changed(self) -> None:
        ready = self.eci.ready
        if self._last_eci_ready and not ready and self.modes.mode is OperatingMode.PRODUCTION and self.modes.armed:
            asyncio.get_running_loop().create_task(self.disarm("system", "ECI link lost (policy: hold)"))
        self._last_eci_ready = ready

    async def arm(self, actor: str) -> None:
        if self.modes.mode is not OperatingMode.PRODUCTION:
            raise ModeError("ARM is only possible in PRODUCTION mode")
        blockers = production_blockers(self.eci.ready, self.manager.ordered())
        if blockers:
            raise ModeError("cannot arm: " + "; ".join(blockers))
        self.modes.armed = True
        self.modes.armed_by = actor
        self.log.add("mode", f"Production ARMED by {actor}", level="warn")
        await self.relay.enable(actor)
        self.changed()

    async def disarm(self, actor: str, reason: str) -> None:
        was = self.modes.armed
        self.modes.armed = False
        self.modes.armed_by = None
        await self.relay.disable(actor, reason)
        if was:
            self.log.add("mode", f"Production DISARMED by {actor}: {reason}. Robots hold their position; "
                         "re-arm after verifying the system.", level="warn")
        self.changed()

    async def set_mode(self, mode: OperatingMode, actor: str) -> None:
        if mode is self.modes.mode:
            return
        if mode is OperatingMode.PRODUCTION:
            blockers = production_blockers(self.eci.ready, self.manager.ordered())
            if blockers:
                raise ModeError("cannot enter PRODUCTION: " + "; ".join(blockers))
        await self.disarm(actor, f"mode change to {mode.value}")
        await self.loop.stop(actor, f"mode change to {mode.value}")
        for t in list(self.triggers.values()):
            await t.stop(actor, f"mode change to {mode.value}")
        busy =[r.id for r in self.manager.ordered() if r.in_flight is not None]
        if busy:
            raise ModeError(f"wait until open commands finish ({', '.join(busy)})")
        self.modes.set(mode, actor)
        self.changed()

    # ------------------------------------------------------------------ push loop
    def changed(self) -> None:
        self._dirty.set()

    def views(self) -> dict[str, dict]:
        active = self.automation_active()
        out = {}
        for r in self.manager.ordered():
            t = self.triggers.get(r.id)
            out[r.id] = kiosk_view(r, self.eci, self.relay.status.enabled, self.modes.mode, active,
                                   trigger_robot=t is not None, trigger_show=bool(t and t.running),
                                   trigger_video_url=t.video_url if t else None)
        return out

    async def _push_loop(self) -> None:
        while True:
            await self._dirty.wait()
            await asyncio.sleep(0.03)
            self._dirty.clear()
            try:
                snap = self.snapshot()
                for ws in list(self.dashboards):
                    try:
                        await ws.send_json({"type": "state", **snap})
                    except Exception:
                        self.dashboards.discard(ws)
                for rid, view in snap["views"].items():
                    key = json.dumps(view, sort_keys=True)
                    if self._last_views.get(rid) != key:
                        self._last_views[rid] = key
                        await self.screens.send(rid, {"type": "view", **view, "server_time": time.time()})
            except Exception as exc:
                self.log.add("system", f"push loop error: {exc!r}", level="error")

    async def start(self) -> None:
        self.log.add("system", f"Ball & Robot {VERSION} starting in {self.modes.mode.value} mode "
                     f"(production not armed; relay off)")
        if not self.storage.integrity_ok():
            self.log.add("system", "SQLite integrity check FAILED", level="error")
        self.relay.recover()
        self._pusher = asyncio.create_task(self._push_loop())
        await self.manager.start()
        await self.eci.start()
        await self.automation.start()
        for io in list(self.ios.values()):
            await io.start()

    async def stop(self) -> None:
        await self.loop.stop("system", "server shutting down")
        for t in list(self.triggers.values()):
            await t.stop("system", "server shutting down")
        for io in list(self.ios.values()):
            await io.stop()
        await self.automation.stop()
        await self.relay.stop()
        await self.eci.stop()
        await self.manager.stop()
        if self._pusher:
            self._pusher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._pusher
        self.log.add("system", "Ball & Robot stopped")
        self.storage.close()

    def snapshot(self) -> dict:
        return {
            "server_time": time.time(), "started_at": self.started_at, "version": VERSION,
            "mode": self.modes.snapshot(),
            "production_blockers": production_blockers(self.eci.ready, self.manager.ordered()),
            "automation": {"active": self.automation_active(), "idle_delay_s": self.automation.idle_delay_s,
                           "present_lead_s": self.automation.present_lead_s},
            "eci": self.eci.snapshot(),
            "robots": self.manager.snapshot(),
            "relay": self.relay.snapshot(),
            "cpus": self.screens.cpu_status(),
            "views": self.views(),
            "dashboards": len(self.dashboards),
            "controller_driver": self.config.controllers.driver,
            "io_trigger": self.trigger.snapshot() if self.trigger else None,   # the first robot trigger
            "triggers": [t.snapshot() for t in self.ordered_triggers()],
            "stations": self.stations_snapshot(),
            "loop": self.loop.snapshot() if self.config.io_trigger.enabled else None,
            "screens": self.screens_snapshot(),
            "server_addresses": self.server_addresses,
            "server_port": self.config.port,
        }


# ---------------------------------------------------------------------- request bodies
class OperatorBody(BaseModel):
    operator: str | None = None


class TriggerBody(OperatorBody):
    robot: str | None = None     # which robot's trigger; None = the first one


class InputArmBody(TriggerBody):
    armed: bool


class StationBody(OperatorBody):
    enabled: bool | None = None
    host: str | None = None
    port: int | None = None
    input: int | None = None
    output: int | None = None
    video: str | None = None
    video_length_s: float | None = None
    video_fit: str | None = None
    lead_ms: int | None = None


class LoopSettingsBody(OperatorBody):
    rounds: int | None = None
    gap_s: float | None = None
    wait_done: bool | None = None
    grace_s: float | None = None
    max_step_s: float | None = None
    total_s: float | None = None


class ScreenBody(OperatorBody):
    robot: str | None = None


class CommandBody(OperatorBody):
    command: str
    request_id: str | None = None


class ModeBody(OperatorBody):
    mode: str


class MaintenanceBody(OperatorBody):
    action: str
    reason: str = ""


class SettingsBody(OperatorBody):
    grasp_ms: int | None = None
    idle_delay_s: float | None = None


def create_app(config: Config | None = None, controller_factory: ControllerFactory | None = None,
               eci_adapter: EciAdapter | None = None, serve_frontend: bool = True,
               io_terminal_factory: TerminalFactory | None = None) -> FastAPI:
    config = config or load_config()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svc = Services(config, controller_factory, eci_adapter, io_terminal_factory)
        app.state.svc = svc
        await svc.start()
        try:
            yield
        finally:
            await svc.stop()

    app = FastAPI(title="NEBULA Ball & Robot", version=VERSION, lifespan=lifespan)

    def svc() -> Services:
        return app.state.svc

    @app.exception_handler(ModeError)
    async def _mode_error(_: Request, exc: ModeError):
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=403)

    @app.exception_handler(TransitionError)
    async def _transition_error(_: Request, exc: TransitionError):
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)

    def robot_or_404(rid: str):
        if rid not in svc().manager.robots:
            raise HTTPException(404, f"unknown robot {rid}")
        return svc().manager.robots[rid]

    # ------------------------------------------------------------------ read
    @app.get("/api/health")
    async def health():
        s = svc()
        return {"ok": True, "version": VERSION, "server_time": time.time(), "mode": s.modes.mode.value,
                "eci": s.eci.status.state, "db_ok": s.storage.integrity_ok()}

    @app.get("/api/state")
    async def state():
        return svc().snapshot()

    @app.get("/api/events")
    async def events(limit: int = 200, robot: str | None = None, level: str | None = None):
        return svc().log.list(limit=max(1, min(limit, 1000)), robot=robot, level=level)

    @app.get("/api/robots/{robot_id}/history")
    async def history(robot_id: str, limit: int = 100):
        robot_or_404(robot_id)
        return svc().storage.state_history(robot_id, min(limit, 1000))

    @app.get("/api/commands")
    async def commands(robot: str | None = None, limit: int = 100):
        return svc().storage.list_commands(robot, min(limit, 1000))

    @app.get("/api/faults")
    async def faults(robot: str | None = None, open_only: bool = False, limit: int = 100):
        return svc().storage.faults(robot, open_only, min(limit, 1000))

    @app.get("/api/controller-events")
    async def controller_events(robot: str | None = None, limit: int = 100):
        return svc().storage.controller_events(robot, min(limit, 1000))

    @app.get("/api/relay/passes")
    async def relay_passes(limit: int = 100):
        return svc().storage.relay_passes(min(limit, 1000))

    @app.get("/api/eci/frames")
    async def eci_frames(limit: int = 20):
        return svc().storage.eci_frames(min(limit, 200))

    # ------------------------------------------------------------------ mode
    @app.post("/api/mode")
    async def set_mode(body: ModeBody):
        actor = require_operator(body.operator)
        try:
            mode = OperatingMode(body.mode.upper())
        except ValueError:
            raise HTTPException(400, f"unknown mode {body.mode}")
        await svc().set_mode(mode, actor)
        return {"ok": True, "mode": svc().modes.snapshot()}

    @app.post("/api/production/arm")
    async def arm(body: OperatorBody):
        await svc().arm(require_operator(body.operator))
        return {"ok": True, "mode": svc().modes.snapshot()}

    @app.post("/api/production/disarm")
    async def disarm(body: OperatorBody):
        await svc().disarm(require_operator(body.operator), "disarmed by operator")
        return {"ok": True, "mode": svc().modes.snapshot()}

    # ------------------------------------------------------------------ robots
    @app.post("/api/robots/{robot_id}/command")
    async def robot_command(robot_id: str, body: CommandBody):
        s = svc()
        r = robot_or_404(robot_id)
        actor = require_operator(body.operator)
        try:
            command = Command(body.command.upper())
        except ValueError:
            raise HTTPException(400, f"unknown command {body.command}")
        prev = s.manager.find_request(body.request_id)
        if prev:
            return {"ok": True, "duplicate": True, "command": prev}
        check_operator_command(s.modes.mode, r.state, command)
        try:
            h = await s.manager.execute(robot_id, command, "operator", actor, request_id=body.request_id)
        except DuplicateRequest as exc:
            return {"ok": True, "duplicate": True, "command": exc.record}
        except CommandRejected as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        except (CommandTimeout, CommunicationLost) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=504)
        return {"ok": True, "duplicate": False, "command": s.storage.get_command(h.command_id)}

    @app.post("/api/robots/{robot_id}/verify")
    async def verify(robot_id: str, body: OperatorBody):
        actor = require_operator(body.operator)
        r = robot_or_404(robot_id)
        if not r.link_up:
            raise TransitionError(f"{robot_id}: no controller link")
        if r.in_flight is not None:
            raise TransitionError(f"{robot_id}: busy with {r.in_flight.command.value}")
        if r.state in (RobotState.OFFLINE, RobotState.COMMUNICATION_LOST, RobotState.MAINTENANCE, RobotState.FAULT):
            await svc().manager.reconcile(robot_id, f"status check requested by {actor}", actor=actor, polls=3)
        else:
            await svc().manager.read_status(robot_id)
        return {"ok": True, "robot": r.snapshot()}

    @app.post("/api/robots/{robot_id}/clear_fault")
    async def clear_fault(robot_id: str, body: OperatorBody):
        robot_or_404(robot_id)
        state = await svc().manager.clear_fault(robot_id, require_operator(body.operator))
        return {"ok": state is not RobotState.FAULT, "state": state.value,
                "robot": svc().manager.robots[robot_id].snapshot()}

    @app.post("/api/robots/{robot_id}/maintenance")
    async def maintenance(robot_id: str, body: MaintenanceBody):
        robot_or_404(robot_id)
        actor = require_operator(body.operator)
        if svc().modes.mode is OperatingMode.PRODUCTION and svc().modes.armed:
            raise ModeError("disarm production before taking a robot into maintenance")
        if body.action == "enter":
            await svc().manager.enter_maintenance(robot_id, actor, body.reason or "no reason given")
        elif body.action == "exit":
            await svc().manager.exit_maintenance(robot_id, actor)
        else:
            raise HTTPException(400, "action must be enter or exit")
        return {"ok": True, "robot": svc().manager.robots[robot_id].snapshot()}

    # ------------------------------------------------------------------ relay
    @app.post("/api/relay/settings")
    async def relay_settings(body: SettingsBody):
        actor = require_operator(body.operator)
        s = svc()
        try:
            if body.grasp_ms is not None:
                s.relay.update_settings(grasp_ms=body.grasp_ms)
            if body.idle_delay_s is not None:
                s.automation.set_idle_delay(body.idle_delay_s)
        except ValueError as e:
            raise HTTPException(422, str(e))
        s.log.add("operator", f"Settings changed by {actor}")
        s.changed()
        return {"ok": True, "relay": s.relay.snapshot()["settings"], "idle_delay_s": s.automation.idle_delay_s}

    @app.post("/api/relay/start")
    async def relay_start(body: OperatorBody):
        actor = require_operator(body.operator)
        check_relay_start(svc().modes.mode)
        await svc().relay.enable(actor)
        return {"ok": True, "relay": svc().relay.snapshot()}

    @app.post("/api/relay/stop")
    async def relay_stop(body: OperatorBody):
        actor = require_operator(body.operator)
        if svc().modes.mode is OperatingMode.PRODUCTION and svc().modes.armed:
            raise ModeError("in PRODUCTION use DISARM to stop the relay")
        await svc().relay.disable(actor, "stopped by operator")
        return {"ok": True, "relay": svc().relay.snapshot()}

    # ------------------------------------------------------------------ robot triggers
    def trigger_or_404(robot: str | None = None) -> TriggerShow:
        s = svc()
        if robot:
            if robot not in s.triggers:
                raise HTTPException(404, f"no trigger is switched on for {robot}")
            return s.triggers[robot]
        if s.trigger is None:
            raise HTTPException(404, "no robot trigger is switched on")
        return s.trigger

    @app.post("/api/trigger/start")
    async def trigger_start(body: TriggerBody):
        t = trigger_or_404(body.robot)
        actor = require_operator(body.operator)
        if svc().modes.mode is not OperatingMode.COMMISSIONING:
            raise ModeError("the IO trigger is a commissioning test: switch to COMMISSIONING first")
        if svc().loop.running:
            return JSONResponse({"ok": False, "error": "the run loop is running: stop it first"}, status_code=409)
        try:
            snap = await t.start(actor)
        except TriggerError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return {"ok": True, "trigger": snap}

    @app.post("/api/trigger/input")
    async def trigger_input(body: InputArmBody):
        t = trigger_or_404(body.robot)
        try:
            t.set_input_armed(body.armed, require_operator(body.operator))
        except TriggerError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return {"ok": True, "trigger": t.snapshot()}

    @app.post("/api/trigger/stop")
    async def trigger_stop(body: TriggerBody):
        t = trigger_or_404(body.robot)
        await t.stop(require_operator(body.operator))
        return {"ok": True, "trigger": t.snapshot()}

    def loop_or_404() -> TriggerLoop:
        if not svc().config.io_trigger.enabled:
            raise HTTPException(404, "robot triggers are switched off ([io_trigger] enabled = false)")
        return svc().loop

    @app.post("/api/loop/start")
    async def loop_start(body: OperatorBody):
        loop = loop_or_404()
        actor = require_operator(body.operator)
        try:
            await loop.start(actor)
        except LoopError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return {"ok": True, "loop": loop.snapshot()}

    @app.post("/api/loop/stop")
    async def loop_stop(body: OperatorBody):
        loop = loop_or_404()
        await loop.stop(require_operator(body.operator))
        return {"ok": True, "loop": loop.snapshot()}

    @app.post("/api/loop/settings")
    async def loop_settings(body: LoopSettingsBody):
        loop = loop_or_404()
        actor = require_operator(body.operator)
        try:
            loop.update_settings(body.model_dump(exclude={"operator"}, exclude_none=True), actor)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
        return {"ok": True, "loop": loop.snapshot()}

    @app.get("/media/trigger/{robot_id}.mp4")
    async def trigger_video(robot_id: str):
        t = trigger_or_404(robot_id)
        if not t.settings.video:
            raise HTTPException(404, f"no video set for {robot_id}")
        return FileResponse(t.settings.video, media_type="video/mp4")

    @app.post("/api/stations/{robot_id}")
    async def station_update(robot_id: str, body: StationBody):
        actor = require_operator(body.operator)
        robot_or_404(robot_id)
        changes = body.model_dump(exclude={"operator"}, exclude_none=True)
        try:
            await svc().update_station(robot_id, changes, actor)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
        except TriggerError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
        return {"ok": True, "stations": svc().stations_snapshot()}

    @app.get("/api/videos")
    async def videos():
        """MP4 files next to the videos already in use (for the dashboard's video picker)."""
        s = svc()
        dirs = {Path(st.video).parent for st in s.ui.stations() if st.video}
        if s.config.io_trigger.video:
            dirs.add(Path(s.config.io_trigger.video).parent)
        out = []
        for d in sorted(dirs):
            with contextlib.suppress(OSError):
                for f in sorted(d.glob("*.mp4")):
                    out.append({"path": str(f), "name": f.name, "duration_ms": s.video_duration_ms(str(f))})
        return out

    @app.post("/api/screens/{name}")
    async def screen_assign(name: str, body: ScreenBody):
        actor = require_operator(body.operator)
        try:
            await svc().assign_screen(name, body.robot or None, actor)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
        return {"ok": True, "screens": svc().screens_snapshot()}

    @app.post("/api/screens/{name}/identify")
    async def screen_identify(name: str):
        return {"ok": True, "screens": await svc().identify_screen(name)}

    @app.post("/api/screens/{name}/forget")
    async def screen_forget(name: str, body: OperatorBody):
        require_operator(body.operator)
        if svc().screens.named(name):
            return JSONResponse({"ok": False, "error": f"screen {name} is connected; close it first"},
                                status_code=409)
        svc().ui.forget_screen(name)
        svc().changed()
        return {"ok": True}

    # ------------------------------------------------------------------ WebSockets
    @app.websocket("/ws/dashboard")
    async def ws_dashboard(ws: WebSocket):
        await ws.accept()
        s = svc()
        s.dashboards.add(ws)
        try:
            await ws.send_json({"type": "state", **s.snapshot()})
            while True:
                msg = await ws.receive_json()
                if msg.get("type") == "ping":
                    await ws.send_json({"type": "pong", "t0": msg.get("t0"), "server_time": time.time()})
        except (WebSocketDisconnect, RuntimeError, ValueError):
            pass
        finally:
            s.dashboards.discard(ws)
            s.changed()

    @app.websocket("/ws/screen")
    async def ws_screen(ws: WebSocket, robot: str | None = None, screen: str | None = None, preview: int = 0):
        """Kiosk screen: ?screen=<name> shows the robot assigned to that name on the dashboard (a robot id
        shows that robot until reassigned). ?robot=R1 (old pages, dashboard previews) is the same as screen=R1;
        previews must name a robot and never count as screens."""
        s = svc()
        name = (screen or robot or "").strip()
        known_robot = bool(robot) and s.config.robot(robot) is not None
        if not SCREEN_NAME.fullmatch(name) or ((preview or not screen) and not known_robot):
            await ws.close(code=4404)
            return
        rid = robot if preview else s.ui.screen_robot(name)
        await ws.accept()
        client = None
        if not preview:  # dashboard previews do not count as kiosk screens
            client = s.screens.add(rid, ws, ws.client.host if ws.client else "?", name)
            s.log.add("screen", f"Kiosk screen {name} connected from {client.address} "
                      + (f"(shows {rid})" if rid else "(not assigned to a robot yet)"), robot=rid)
            s.changed()
        try:
            view = s.screen_view(rid, name)
            await ws.send_json({"type": "hello", "server_time": time.time(), "build": frontend_build(), **view})
            await ws.send_json({"type": "view", "server_time": time.time(), **view})
            if preview:
                s.screens.add_preview(robot, ws)
            while True:
                msg = await ws.receive_json()
                if client:
                    client.last_seen = time.time()
                if msg.get("type") == "ping":
                    await ws.send_json({"type": "pong", "t0": msg.get("t0"), "server_time": time.time()})
        except (WebSocketDisconnect, RuntimeError, ValueError):
            pass
        finally:
            if client:
                s.screens.remove(client)
                s.log.add("screen", f"Kiosk screen {name} disconnected ({client.address})", robot=client.robot_id,
                          level="warn")
            else:
                s.screens.remove_preview(robot, ws)
            s.changed()

    # ------------------------------------------------------------------ frontend
    if serve_frontend and FRONTEND_DIST.exists():
        app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")
        index = FRONTEND_DIST / "index.html"

        @app.get("/{path:path}", include_in_schema=False)
        async def spa(path: str):
            if path.startswith(("api/", "ws/")):
                raise HTTPException(404)
            file = FRONTEND_DIST / path
            if path and file.is_file() and FRONTEND_DIST in file.resolve().parents:
                return FileResponse(file)
            return FileResponse(index)

    return app
