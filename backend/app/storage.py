"""Persistent storage (SQLite, WAL mode).

The database is the record of what the app *asked for* and what the controllers *reported*.
It never decides physical state on its own: after a restart, stored state is shown as
"last known" and robots stay unavailable until their controller status is read again.

Schema version 1 — documented in PROJECT_STATUS.md §Database schema.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS robots (
    robot_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    since REAL NOT NULL,
    reason TEXT,
    pose TEXT,
    fault TEXT,
    link_up INTEGER NOT NULL DEFAULT 0,
    last_status TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS state_history (
    event_id TEXT PRIMARY KEY,
    robot_id TEXT NOT NULL,
    old_state TEXT NOT NULL,
    new_state TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_state_history_robot ON state_history(robot_id, at);
CREATE TABLE IF NOT EXISTS commands (
    command_id TEXT PRIMARY KEY,
    request_id TEXT UNIQUE,
    robot_id TEXT NOT NULL,
    name TEXT NOT NULL,
    source TEXT NOT NULL,          -- operator | relay | automation | recovery
    actor TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,          -- PENDING SENT ACKED DONE REJECTED FAILED TIMEOUT LINK_LOST ABANDONED
    created_at REAL NOT NULL,
    sent_at REAL,
    acked_at REAL,
    completed_at REAL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_commands_robot ON commands(robot_id, created_at);
CREATE INDEX IF NOT EXISTS ix_commands_status ON commands(status);
CREATE TABLE IF NOT EXISTS controller_events (
    event_id TEXT PRIMARY KEY,
    robot_id TEXT NOT NULL,
    session TEXT,
    seq INTEGER,
    command_id TEXT,
    kind TEXT NOT NULL,
    data TEXT,
    accepted INTEGER NOT NULL,
    reject_reason TEXT,
    received_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ctl_events_robot ON controller_events(robot_id, received_at);
CREATE TABLE IF NOT EXISTS relay_passes (
    pass_id TEXT PRIMARY KEY,
    ball_id INTEGER NOT NULL,
    from_robot TEXT NOT NULL,
    to_robot TEXT,
    skipped TEXT NOT NULL,
    throw_command TEXT,
    catch_command TEXT,
    started_at REAL NOT NULL,
    released_at REAL,
    caught_at REAL,
    outcome TEXT NOT NULL,         -- IN_PROGRESS CAUGHT EXITED ABORTED
    detail TEXT
);
CREATE TABLE IF NOT EXISTS relay_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    ball_id INTEGER NOT NULL,
    owner TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS faults (
    fault_id TEXT PRIMARY KEY,
    robot_id TEXT NOT NULL,
    source TEXT NOT NULL,          -- controller | timeout | link | reconcile
    message TEXT NOT NULL,
    command_id TEXT,
    raised_at REAL NOT NULL,
    cleared_at REAL,
    cleared_by TEXT
);
CREATE INDEX IF NOT EXISTS ix_faults_robot ON faults(robot_id, raised_at);
CREATE TABLE IF NOT EXISTS log (
    event_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    at REAL NOT NULL,
    level TEXT NOT NULL,
    kind TEXT NOT NULL,
    robot_id TEXT,
    message TEXT NOT NULL,
    data TEXT
);
CREATE INDEX IF NOT EXISTS ix_log_seq ON log(seq);
CREATE TABLE IF NOT EXISTS eci_frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    size INTEGER NOT NULL,
    text TEXT NOT NULL
);
"""

OPEN_COMMAND_STATUSES = ("PENDING", "SENT", "ACKED")


def new_id() -> str:
    return uuid.uuid4().hex


def _dumps(v: Any) -> str | None:
    return None if v is None else json.dumps(v, separators=(",", ":"), default=str)


class Storage:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.executescript(SCHEMA)
            stored = self.get_meta("schema_version")
            if stored is None:
                self.set_meta("schema_version", str(SCHEMA_VERSION))
            elif int(stored) != SCHEMA_VERSION:
                raise RuntimeError(f"database schema v{stored} != app schema v{SCHEMA_VERSION}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, tuple(params))

    def _rows(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, tuple(params)).fetchall()]

    def integrity_ok(self) -> bool:
        return self._rows("PRAGMA integrity_check")[0]["integrity_check"] == "ok"

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str) -> str | None:
        rows = self._rows("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, key: str, value: str) -> None:
        self._exec("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, value))

    # ------------------------------------------------------------------ robots
    def save_robot(self, robot_id: str, state: str, since: float, reason: str | None, pose: str | None,
                   fault: str | None, link_up: bool, last_status: dict | None) -> None:
        self._exec(
            """INSERT INTO robots(robot_id,state,since,reason,pose,fault,link_up,last_status,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(robot_id) DO UPDATE SET state=excluded.state, since=excluded.since,
                 reason=excluded.reason, pose=excluded.pose, fault=excluded.fault, link_up=excluded.link_up,
                 last_status=excluded.last_status, updated_at=excluded.updated_at""",
            (robot_id, state, since, reason, pose, fault, int(link_up), _dumps(last_status), time.time()))

    def load_robots(self) -> dict[str, dict]:
        out = {}
        for r in self._rows("SELECT * FROM robots"):
            r["last_status"] = json.loads(r["last_status"]) if r["last_status"] else None
            out[r["robot_id"]] = r
        return out

    def add_state_history(self, robot_id: str, old: str, new: str, reason: str, actor: str, at: float) -> str:
        eid = new_id()
        self._exec("INSERT INTO state_history VALUES(?,?,?,?,?,?,?)", (eid, robot_id, old, new, reason, actor, at))
        return eid

    def state_history(self, robot_id: str | None = None, limit: int = 100) -> list[dict]:
        if robot_id:
            return self._rows("SELECT * FROM state_history WHERE robot_id=? ORDER BY at DESC LIMIT ?",
                              (robot_id, limit))
        return self._rows("SELECT * FROM state_history ORDER BY at DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ commands
    def insert_command(self, command_id: str, request_id: str | None, robot_id: str, name: str, source: str,
                       actor: str, mode: str) -> None:
        self._exec("""INSERT INTO commands(command_id,request_id,robot_id,name,source,actor,mode,status,created_at)
                      VALUES(?,?,?,?,?,?,?, 'PENDING', ?)""",
                   (command_id, request_id, robot_id, name, source, actor, mode, time.time()))

    def update_command(self, command_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self._exec(f"UPDATE commands SET {cols} WHERE command_id=?", (*fields.values(), command_id))

    def get_command(self, command_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM commands WHERE command_id=?", (command_id,))
        return rows[0] if rows else None

    def command_by_request(self, request_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM commands WHERE request_id=?", (request_id,))
        return rows[0] if rows else None

    def open_commands(self) -> list[dict]:
        marks = ",".join("?" * len(OPEN_COMMAND_STATUSES))
        return self._rows(f"SELECT * FROM commands WHERE status IN ({marks})", OPEN_COMMAND_STATUSES)

    def list_commands(self, robot_id: str | None = None, limit: int = 100) -> list[dict]:
        if robot_id:
            return self._rows("SELECT * FROM commands WHERE robot_id=? ORDER BY created_at DESC LIMIT ?",
                              (robot_id, limit))
        return self._rows("SELECT * FROM commands ORDER BY created_at DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ controller events
    def add_controller_event(self, robot_id: str, session: str | None, seq: int | None, command_id: str | None,
                             kind: str, data: dict | None, accepted: bool, reject_reason: str | None = None) -> str:
        eid = new_id()
        self._exec("INSERT INTO controller_events VALUES(?,?,?,?,?,?,?,?,?,?)",
                   (eid, robot_id, session, seq, command_id, kind, _dumps(data), int(accepted), reject_reason,
                    time.time()))
        return eid

    def controller_events(self, robot_id: str | None = None, limit: int = 100) -> list[dict]:
        if robot_id:
            return self._rows("SELECT * FROM controller_events WHERE robot_id=? ORDER BY received_at DESC LIMIT ?",
                              (robot_id, limit))
        return self._rows("SELECT * FROM controller_events ORDER BY received_at DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------------ relay
    def get_relay_state(self) -> dict:
        rows = self._rows("SELECT * FROM relay_state WHERE id=1")
        return rows[0] if rows else {"id": 1, "ball_id": 0, "owner": None, "updated_at": 0.0}

    def set_relay_state(self, ball_id: int, owner: str | None) -> None:
        self._exec("""INSERT INTO relay_state(id,ball_id,owner,updated_at) VALUES(1,?,?,?)
                      ON CONFLICT(id) DO UPDATE SET ball_id=excluded.ball_id, owner=excluded.owner,
                      updated_at=excluded.updated_at""", (ball_id, owner, time.time()))

    def start_pass(self, ball_id: int, from_robot: str, to_robot: str | None, skipped: list[str]) -> str:
        pid = new_id()
        self._exec("""INSERT INTO relay_passes(pass_id,ball_id,from_robot,to_robot,skipped,started_at,outcome)
                      VALUES(?,?,?,?,?,?,'IN_PROGRESS')""",
                   (pid, ball_id, from_robot, to_robot, _dumps(skipped), time.time()))
        return pid

    def update_pass(self, pass_id: str, **fields: Any) -> None:
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            self._exec(f"UPDATE relay_passes SET {cols} WHERE pass_id=?", (*fields.values(), pass_id))

    def abort_open_passes(self, detail: str) -> int:
        cur = self._exec("UPDATE relay_passes SET outcome='ABORTED', detail=? WHERE outcome='IN_PROGRESS'", (detail,))
        return cur.rowcount

    def relay_passes(self, limit: int = 100) -> list[dict]:
        rows = self._rows("SELECT * FROM relay_passes ORDER BY started_at DESC LIMIT ?", (limit,))
        for r in rows:
            r["skipped"] = json.loads(r["skipped"])
        return rows

    # ------------------------------------------------------------------ faults
    def add_fault(self, robot_id: str, source: str, message: str, command_id: str | None = None) -> str:
        fid = new_id()
        self._exec("INSERT INTO faults(fault_id,robot_id,source,message,command_id,raised_at) VALUES(?,?,?,?,?,?)",
                   (fid, robot_id, source, message, command_id, time.time()))
        return fid

    def clear_faults(self, robot_id: str, by: str) -> int:
        cur = self._exec("UPDATE faults SET cleared_at=?, cleared_by=? WHERE robot_id=? AND cleared_at IS NULL",
                         (time.time(), by, robot_id))
        return cur.rowcount

    def faults(self, robot_id: str | None = None, open_only: bool = False, limit: int = 100) -> list[dict]:
        where, params = [], []
        if robot_id:
            where.append("robot_id=?")
            params.append(robot_id)
        if open_only:
            where.append("cleared_at IS NULL")
        sql = "SELECT * FROM faults" + (" WHERE " + " AND ".join(where) if where else "")
        return self._rows(sql + " ORDER BY raised_at DESC LIMIT ?", (*params, limit))

    # ------------------------------------------------------------------ log
    def add_log(self, event_id: str, seq: int, at: float, level: str, kind: str, robot_id: str | None,
                message: str, data: dict | None) -> None:
        self._exec("INSERT INTO log VALUES(?,?,?,?,?,?,?,?)",
                   (event_id, seq, at, level, kind, robot_id, message, _dumps(data)))

    def max_log_seq(self) -> int:
        return self._rows("SELECT COALESCE(MAX(seq),0) AS m FROM log")[0]["m"]

    def list_log(self, limit: int = 200, robot_id: str | None = None, level: str | None = None) -> list[dict]:
        where, params = [], []
        if robot_id:
            where.append("robot_id=?")
            params.append(robot_id)
        if level:
            where.append("level=?")
            params.append(level)
        sql = "SELECT * FROM log" + (" WHERE " + " AND ".join(where) if where else "")
        rows = self._rows(sql + " ORDER BY seq DESC LIMIT ?", (*params, limit))
        for r in rows:
            r["data"] = json.loads(r["data"]) if r["data"] else None
        return rows

    # ------------------------------------------------------------------ ECI frames (protocol analysis only)
    def add_eci_frame(self, text: str, keep: int) -> None:
        self._exec("INSERT INTO eci_frames(at,size,text) VALUES(?,?,?)", (time.time(), len(text), text[:65536]))
        self._exec("DELETE FROM eci_frames WHERE id <= (SELECT MAX(id) FROM eci_frames) - ?", (keep,))

    def eci_frames(self, limit: int = 20) -> list[dict]:
        return self._rows("SELECT * FROM eci_frames ORDER BY id DESC LIMIT ?", (limit,))
