"""NEBULA ECI integration boundary (read-only).

ECI's ShowManager is the single authority for visitors, phases and display stations. This app
only ever READS it, as an observer on ECI's show socket.

Contract (from the ECI source, github.com/aakashb-Nebula/Nebula-Expo @ dbf8f8e):
  * WebSocket /api/v1/show/ws?role=<any>. No authentication. A socket WITHOUT screen= / employee=
    is a plain observer: ECI sends it a full snapshot on connect and after every change, and the
    socket has no effect on ECI's scheduling. (screen= would register a display station, so the
    config refuses it.)
  * Snapshot: {type, seq, event, server_time, sessions[], laptop, stations[], ...}.
    stations[k]: {station, connected, owner, state AVAILABLE|PLAYING|PAUSED|COMPLETED|FEEDBACK|OFFLINE,
    remaining, next, queue[]}; sessions[]: {session_id, state, station, want, remaining, ...}.
    Display PC k plays Phase k. Other frames (pong, HB, COMMAND) carry no station data.

`EciShowDecoder` implements that contract. It is written against ECI's source, not yet exercised
against a live ECI installation (see PROJECT_STATUS.md).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Protocol

from .config import EciSettings
from .events import EventLog
from .storage import Storage


@dataclass(frozen=True)
class PhaseInfo:
    """What ECI says about one phase. None = not known (never guessed)."""
    phase: int
    busy: bool | None = None            # a visitor is being presented on this phase
    next_pending: bool | None = None    # a visitor is queued as next for this phase
    screen_online: bool | None = None   # ECI considers the phase display online
    video_url: str | None = None        # URL of ECI's own phase display, as given by ECI
    next_due_at: float | None = None    # wall-clock time a visitor upstream will need this phase (running clock only)
    station_state: str | None = None    # ECI's own station state, for display
    updated_at: float = field(default_factory=time.time)


class EciDecoder(Protocol):
    name: str
    verified: bool   # True only for a decoder written against the real ECI protocol

    def decode(self, frame: str) -> list[PhaseInfo]: ...


class UnverifiedDecoder:
    """Default: the ECI schema is unknown, so nothing is derived from frames."""
    name = "unverified"
    verified = False

    def decode(self, frame: str) -> list[PhaseInfo]:
        return []


class EciShowDecoder:
    """ECI show-socket snapshots → PhaseInfo per display station (station k = Phase k).

    busy         the station has an owner (presenting, paused, phase done but waiting, contact form)
    next_pending the station's queue is not empty (a visitor waits for this station)
    next_due_at  earliest time a visitor upstream will need it, from that visitor's own ECI clock: the
                 remaining time of its running stage (laptop introduction = stage 0, station j = stage j)
                 plus the lengths ECI configured for the stages in between. Optimistic if a station in
                 between is busy (the robot then lowers early, never late). Visitors that are waiting
                 or paused have no running clock and give no due time (ECI resends on resume).
    Snapshots older than the last one seen on this connection (seq) are ignored.
    """
    name = "eci_show_v1"
    verified = True   # written against ECI's source; live validation tracked separately

    def __init__(self, display_url: str = "", clock: Callable[[], float] = time.time):
        self.display_url = display_url
        self.clock = clock
        self.last_seq: int | None = None

    def reset(self) -> None:
        self.last_seq = None

    def decode(self, frame: str) -> list[PhaseInfo]:
        try:
            msg = json.loads(frame)
        except ValueError:
            return []
        if not isinstance(msg, dict) or not isinstance(msg.get("stations"), list):
            return []   # pong / HB / COMMAND: no station data
        seq = msg.get("seq")
        if isinstance(seq, int):
            if self.last_seq is not None and seq < self.last_seq:
                return []
            self.last_seq = seq
        now = self.clock()
        sessions = [s for s in msg.get("sessions") or [] if isinstance(s, dict)]
        stations = {st.get("station"): st for st in msg["stations"] if isinstance(st, dict)}

        # earliest time each station will be needed by a visitor whose clock is running upstream of it:
        # remaining time of its current stage + the configured lengths of the stages in between
        # (stage 0 = laptop introduction, stage k = station k; ECI moves visitors strictly k -> k+1).
        due_by: dict[int, float] = {}
        for sess in sessions:
            state, rem, dur = sess.get("state"), sess.get("remaining"), sess.get("durations")
            if state == "INTRO_PLAYING":
                stage = 0
            elif state == "PRESENTING" and isinstance(sess.get("station"), int):
                stage = sess["station"]
            else:
                continue   # waiting / paused / done: no running clock to predict from
            if not isinstance(rem, (int, float)) or not isinstance(dur, list):
                continue
            t = now + float(rem)
            for k in range(stage + 1, len(dur)):
                if k > stage + 1:
                    between = dur[k - 1]
                    if not isinstance(between, (int, float)):
                        break
                    t += float(between)
                if t < due_by.get(k, float("inf")):
                    due_by[k] = t

        out = []
        for k, st in stations.items():
            if not isinstance(k, int):
                continue
            out.append(PhaseInfo(
                phase=k,
                busy=bool(st.get("owner")),
                next_pending=bool(st.get("queue") or st.get("next")),
                screen_online=bool(st.get("connected")),
                video_url=self.display_url.replace("{phase}", str(k)) if self.display_url else None,
                next_due_at=due_by.get(k),
                station_state=st.get("state") if isinstance(st.get("state"), str) else None,
                updated_at=now,
            ))
        return out


DECODERS: dict[str, Callable[..., EciDecoder]] = {"unverified": UnverifiedDecoder, "eci_show_v1": EciShowDecoder}


@dataclass
class EciStatus:
    state: str = "NOT_CONNECTED"     # NOT_CONNECTED | CONNECTING | CONNECTED
    enabled: bool = False
    decoder: str = "unverified"
    protocol_verified: bool = False
    url: str = ""
    detail: str = "ECI integration disabled in config.toml"
    connected_since: float | None = None
    last_frame_at: float | None = None
    frames: int = 0
    connects: int = 0


class EciAdapter:
    def __init__(self, settings: EciSettings, storage: Storage, log: EventLog,
                 on_change: Callable[[], None] | None = None, decoder: EciDecoder | None = None):
        self.settings = settings
        self.storage = storage
        self.log = log
        self.on_change = on_change or (lambda: None)
        if decoder is None:
            if settings.decoder not in DECODERS:
                raise ValueError(f"unknown ECI decoder {settings.decoder!r}")
            decoder = (EciShowDecoder(settings.display_url) if settings.decoder == "eci_show_v1"
                       else DECODERS[settings.decoder]())
        self.decoder = decoder
        self.status = EciStatus(enabled=settings.enabled, decoder=decoder.name,
                                protocol_verified=decoder.verified, url=settings.url)
        self.phases: dict[int, PhaseInfo] = {}
        self._listeners: list[Callable[[], None]] = []
        self._task: asyncio.Task | None = None

    @property
    def ready(self) -> bool:
        """True only when connected AND the protocol decoder is verified against the real ECI."""
        return self.status.state == "CONNECTED" and self.decoder.verified

    def add_listener(self, fn: Callable[[], None]) -> None:
        self._listeners.append(fn)

    def _notify(self) -> None:
        self.on_change()
        for fn in self._listeners:
            fn()

    def phase(self, phase: int) -> PhaseInfo | None:
        return self.phases.get(phase) if self.ready else None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if not self.settings.enabled:
            self.log.add("eci", "ECI integration disabled in config.toml: NOT CONNECTED", level="warn")
            return
        self._task = asyncio.create_task(self._run(), name="eci")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def _set(self, state: str, detail: str) -> None:
        self.status.state = state
        self.status.detail = detail
        if state != "CONNECTED":
            self.status.connected_since = None
            self.phases.clear()   # unknown again: never keep stale visitor data
        self._notify()

    async def _run(self) -> None:
        import websockets  # shipped with uvicorn[standard]

        backoff = self.settings.reconnect_min_s
        last_reason = None   # log a failed attempt only when it differs from the previous one
        while True:
            self._set("CONNECTING", f"connecting to {self.settings.url}")
            try:
                async with websockets.connect(self.settings.url,
                                              additional_headers=self.settings.headers or None,
                                              open_timeout=self.settings.connect_timeout_s,
                                              max_size=2 ** 22) as ws:
                    self.status.connects += 1
                    if hasattr(self.decoder, "reset"):
                        self.decoder.reset()   # ECI sends a full snapshot on every connect
                    self.status.connected_since = time.time()
                    backoff = self.settings.reconnect_min_s
                    last_reason = None
                    self._set("CONNECTED", "connected (observer, receive-only)" + ("" if self.decoder.verified else
                              "; protocol NOT verified, no phase data is derived"))
                    self.log.add("eci", f"Connected to ECI ({self.settings.url}), decoder={self.decoder.name}"
                                 f"{'' if self.decoder.verified else ' (UNVERIFIED: frames recorded only)'}")
                    await self._receive(ws)
                    reason = "connection closed by ECI"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
            if reason != last_reason:
                self.log.add("eci", f"ECI not connected: {reason} (retrying)", level="warn")
                last_reason = reason
            self._set("NOT_CONNECTED", reason)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self.settings.reconnect_max_s)

    async def _receive(self, ws) -> None:
        silence = self.settings.silence_timeout_s
        while True:
            frame = await (asyncio.wait_for(ws.recv(), silence) if silence > 0 else ws.recv())
            text = frame if isinstance(frame, str) else frame.decode("utf-8", "replace")
            self.status.frames += 1
            self.status.last_frame_at = time.time()
            self.storage.add_eci_frame(text, self.settings.record_frames)
            changed = False
            for info in self.decoder.decode(text):
                if self.phases.get(info.phase) != info:
                    self.phases[info.phase] = info
                    changed = True
            if changed:
                self._notify()

    def snapshot(self) -> dict:
        d = asdict(self.status)
        d["ready"] = self.ready
        d["phases"] = {k: asdict(v) for k, v in self.phases.items()} if self.ready else {}
        return d
