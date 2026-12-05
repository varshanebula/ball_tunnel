"""Load config.toml into typed, validated settings."""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

from .models import OperatingMode

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config.toml"
COMMANDS = ("HOME", "PRESENT", "RAISE", "THROW", "CATCH")


@dataclass(frozen=True)
class RelaySettings:
    grasp_ms: int = 4500             # ball held on screen (animation; not a physical assumption)
    enter_ms: int = 1000
    exit_ms: int = 450
    flight_min_ms: int = 600         # off-screen flight shown for at least this long ...
    flight_max_ms: int = 1000        # ... and the CATCH must be confirmed within flight_max + catch timeout
    flight_per_skip_ms: int = 200
    respawn_ms: int = 2000
    require_screen: bool = True      # skip robots whose kiosk screen is not connected


@dataclass(frozen=True)
class ControllerSettings:
    driver: str = "kawasaki_tcp"
    port: int = 49152                # TBC with the integrator (AS TCP_LISTEN port)
    connect_timeout_s: float = 3.0
    reconnect_min_s: float = 1.0
    reconnect_max_s: float = 15.0
    heartbeat_s: float = 1.0
    heartbeat_timeout_s: float = 3.5
    ack_timeout_s: float = 2.0
    status_timeout_s: float = 2.0
    release_timeout_s: float = 5.0   # THROW ACK → RELEASE event
    catch_timeout_s: float = 5.0     # CATCH ACK → CATCH event
    done_timeout_s: dict = field(default_factory=lambda: {
        "HOME": 25.0, "PRESENT": 15.0, "RAISE": 15.0, "THROW": 8.0, "CATCH": 8.0})


@dataclass(frozen=True)
class EciSettings:
    enabled: bool = False            # False = NOT CONNECTED, nothing is read from ECI
    url: str = ""                    # ECI show socket, e.g. ws://127.0.0.1:8000/api/v1/show/ws?role=ball-robot
    headers: dict = field(default_factory=dict)
    decoder: str = "unverified"      # "eci_show_v1" = ECI show snapshots; "unverified" = record frames only
    display_url: str = ""            # ECI's own display page per phase, "{phase}" replaced; "" = not hosted
    present_lead_s: float = 20.0     # start PRESENT this long before ECI will need the phase
    connect_timeout_s: float = 5.0
    reconnect_min_s: float = 1.0
    reconnect_max_s: float = 30.0
    silence_timeout_s: float = 0.0   # 0 = disabled until ECI's heartbeat interval is confirmed
    record_frames: int = 200
    idle_delay_s: float = 8.0        # phase free → wait this long before raising the robot
    on_disconnect: str = "hold"      # only "hold" is implemented: stop coordination, no movement


@dataclass(frozen=True)
class IoTriggerSettings:
    """Single-robot IO trial: the robot's AS monitor terminal (telnet) switches one output in step with the
    ball animation on that robot's screen. Independent of the motion protocol in [controllers]."""
    enabled: bool = False
    robot: str = "R1"                # whose kiosk screen plays the ball
    host: str = "192.168.0.1"        # controller address (AS monitor terminal)
    port: int = 23
    output: int = 1                  # signal switched ON while the show runs; 0 = none
    program: str = ""                # robot program started by the trigger (EXECUTE program,cycles); "" = none
    program_cycles: int = 1
    program_max_s: float = 120.0     # a program still running after this is HELD and reported
    status_poll_s: float = 2.0       # robot STATUS read interval between shows (when program is set)
    video: str = ""                  # MP4 played on the robot's screen by the trigger; "" = the 3D ball
    video_length_s: float = 0.0      # how long the video shows; 0 = its own length
    video_fit: str = "stretch"       # stretch: the whole video plays slower/faster to fill video_length_s;
                                     # cut: normal speed, stopped at video_length_s (or last frame held)
    input: int = 0                   # robot signal whose OFF→ON starts the show: an output (1-960, e.g. 1), an
                                     # input (1001 = input 1) or internal (2001+); 0 = button only
    input_poll_s: float = 0.1        # read interval for that signal (one read of 16 signals ≈ 60-110 ms on robot 1)
    lead_ms: int = 300               # trigger → ball and output start (screens get the message first)
    grasp_ms: int | None = None      # ball hold on screen; None = relay.grasp_ms
    poll_s: float = 0.7              # output state read-back interval
    connect_timeout_s: float = 3.0
    reconnect_min_s: float = 1.0
    reconnect_max_s: float = 15.0


@dataclass(frozen=True)
class RobotConfig:
    id: str
    phase: int
    cpu: str
    ip: str = ""
    port: int | None = None          # overrides controllers.port


@dataclass(frozen=True)
class Config:
    host: str = "0.0.0.0"
    port: int = 7000
    initial_mode: OperatingMode = OperatingMode.COMMISSIONING
    data_dir: str = "data"
    relay: RelaySettings = field(default_factory=RelaySettings)
    controllers: ControllerSettings = field(default_factory=ControllerSettings)
    eci: EciSettings = field(default_factory=EciSettings)
    io_trigger: IoTriggerSettings = field(default_factory=IoTriggerSettings)
    robots: tuple[RobotConfig, ...] = ()
    cpus: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def db_path(self) -> str:
        return str(Path(self.data_dir) / "ballrobot.sqlite3")

    @property
    def log_path(self) -> str:
        return str(Path(self.data_dir) / "events.jsonl")

    def robot(self, robot_id: str) -> RobotConfig | None:
        return next((r for r in self.robots if r.id == robot_id), None)

    def with_overrides(self, **kw) -> "Config":
        return replace(self, **kw)


def _validate(cfg: Config) -> None:
    ids = [r.id for r in cfg.robots]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate robot ids")
    for r in cfg.robots:
        if r.cpu not in cfg.cpus or r.id not in cfg.cpus[r.cpu]:
            raise ValueError(f"robot {r.id} is mapped to CPU {r.cpu} but [cpus] does not list it")
    if cfg.controllers.driver not in ("kawasaki_tcp", "none"):
        raise ValueError(f"controllers.driver must be kawasaki_tcp or none, not {cfg.controllers.driver!r}")
    if cfg.io_trigger.enabled:
        validate_io_trigger(cfg.io_trigger, cfg)
    missing = set(COMMANDS) - set(cfg.controllers.done_timeout_s)
    if missing:
        raise ValueError(f"controllers.done_timeout_s is missing {sorted(missing)}")
    if cfg.eci.on_disconnect != "hold":
        raise ValueError("eci.on_disconnect: only 'hold' is supported")
    if cfg.eci.enabled and not cfg.eci.url.startswith(("ws://", "wss://")):
        raise ValueError("eci.enabled = true needs eci.url = ws://… or wss://…")
    from urllib.parse import parse_qs, urlsplit
    q = parse_qs(urlsplit(cfg.eci.url).query)
    if "screen" in q or "employee" in q:
        # ECI treats a socket with screen= as that display PC (online, given visitors) and one with
        # employee= as a signed-in employee: Ball & Robot must only ever observe.
        raise ValueError("eci.url must not contain screen= or employee= (Ball & Robot only observes ECI)")
    if cfg.eci.display_url and "{phase}" not in cfg.eci.display_url:
        raise ValueError("eci.display_url must contain {phase}, e.g. http://192.168.1.10:5173/display/phase-{phase}")
    if not 0 <= cfg.eci.present_lead_s <= 120:
        raise ValueError("eci.present_lead_s must be between 0 and 120")
    if not cfg.relay.flight_min_ms <= cfg.relay.flight_max_ms:
        raise ValueError("relay.flight_min_ms must be <= flight_max_ms")


def validate_io_trigger(io: IoTriggerSettings, cfg: Config, prefix: str = "io_trigger.") -> None:
    """Checks one robot trigger's settings (config file or dashboard); ValueError says what is wrong."""
    p = prefix
    if cfg.robot(io.robot) is None:
        raise ValueError(f"{p}robot {io.robot!r} is not in [[robots]]")
    if not (io.output == 0 or 1 <= io.output <= 960 or 2001 <= io.output <= 2960):
        raise ValueError(f"{p}output must be 0 (none), an output (1-960) or internal signal "
                         "(2001-2960); inputs 1001-1960 cannot be set")
    if io.program and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,14}", io.program):
        raise ValueError(f"{p}program {io.program!r} is not a valid AS program name")
    if not 1 <= io.program_cycles <= 1000:
        raise ValueError(f"{p}program_cycles must be between 1 and 1000")
    if io.program_max_s <= 0 or io.status_poll_s <= 0:
        raise ValueError(f"{p}program_max_s and status_poll_s must be > 0")
    if not (io.input == 0 or 1 <= io.input <= 960 or 1001 <= io.input <= 1960 or 2001 <= io.input <= 2960):
        raise ValueError(f"{p}input must be 0 (off) or a robot signal: output 1-960, input 1001-1960 "
                         "or internal 2001-2960")
    if io.input and io.input == io.output:
        raise ValueError(f"{p}input and output cannot be the same signal (the show would retrigger "
                         "itself); set output = 0 to only watch it")
    if io.input_poll_s <= 0:
        raise ValueError(f"{p}input_poll_s must be > 0")
    if io.video and not Path(io.video).is_file():
        raise ValueError(f"{p}video file not found: {io.video}")
    if not 0 <= io.lead_ms <= 5000:
        raise ValueError(f"{p}lead_ms must be between 0 and 5000")
    if io.grasp_ms is not None and not 500 <= io.grasp_ms <= 60000:
        raise ValueError(f"{p}grasp_ms must be between 500 and 60000")
    if io.poll_s <= 0:
        raise ValueError(f"{p}poll_s must be > 0")
    if io.video_fit not in ("stretch", "cut"):
        raise ValueError(f"{p}video_fit must be stretch or cut")
    if io.video_length_s and not 0.5 <= io.video_length_s <= 600:
        raise ValueError(f"{p}video_length_s must be 0 (the video's own length) or 0.5-600 s")
    if io.video and io.video_length_s and io.video_fit == "stretch":
        from .media import mp4_duration_ms
        natural = mp4_duration_ms(io.video)
        if natural and not natural / 16 <= io.video_length_s * 1000 <= natural * 16:
            raise ValueError(f"{p}video_length_s: a {natural / 1000:.1f} s video can be stretched to "
                             f"{natural / 16000:.1f}-{natural * 16 / 1000:.0f} s")


def _io_trigger(raw: dict, config_path: Path) -> IoTriggerSettings:
    raw = dict(raw)
    if raw.get("video") and not Path(raw["video"]).is_absolute():     # relative to the config file
        raw["video"] = str((config_path.resolve().parent / raw["video"]).resolve())
    return IoTriggerSettings(**raw)


def load_config(path: str | os.PathLike | None = None) -> Config:
    path = Path(path or os.environ.get("BALLROBOT_CONFIG") or DEFAULT_PATH)
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    app = raw.get("app", {})
    server = raw.get("server", {})
    robots = tuple(sorted((RobotConfig(**r) for r in raw.get("robots", [])), key=lambda r: r.phase))
    cpus = {k: tuple(v) for k, v in raw.get("cpus", {}).items()}
    ctl = dict(raw.get("controllers", {}))
    if "done_timeout_s" in ctl:
        ctl["done_timeout_s"] = {**ControllerSettings().done_timeout_s, **ctl["done_timeout_s"]}
    data_dir = Path(os.environ.get("BALLROBOT_DATA") or app.get("data_dir", "data"))
    if not data_dir.is_absolute():
        data_dir = path.resolve().parent / data_dir
    cfg = Config(
        host=server.get("host", "0.0.0.0"),
        port=int(server.get("port", 7000)),
        initial_mode=OperatingMode(app.get("initial_mode", "COMMISSIONING")),
        data_dir=str(data_dir),
        relay=RelaySettings(**raw.get("relay", {})),
        controllers=ControllerSettings(**ctl),
        eci=EciSettings(**raw.get("eci", {})),
        io_trigger=_io_trigger(raw.get("io_trigger", {}), path),
        robots=robots,
        cpus=cpus,
    )
    _validate(cfg)
    return cfg
