"""Structured event log.

Every entry has a unique event_id, a monotonic sequence number (continues across restarts),
a UNIX timestamp, level, kind and optional robot. Entries go to SQLite (queryable) and to a
JSONL file (append-only, for log shippers / offline analysis).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any

from .storage import Storage, new_id

_py_log = logging.getLogger("ballrobot")


class EventLog:
    def __init__(self, storage: Storage, jsonl_path: str | None = None):
        self.storage = storage
        self.jsonl_path = jsonl_path
        self._lock = threading.Lock()
        self._seq = storage.max_log_seq()

    def add(self, kind: str, message: str, robot: str | None = None, level: str = "info", **data: Any) -> dict:
        with self._lock:
            self._seq += 1
            entry = {"event_id": new_id(), "seq": self._seq, "t": time.time(), "level": level, "kind": kind,
                     "robot": robot, "message": message}
            if data:
                entry["data"] = data
        self.storage.add_log(entry["event_id"], entry["seq"], entry["t"], level, kind, robot, message, data or None)
        if self.jsonl_path:
            line = dict(entry, ts=datetime.fromtimestamp(entry["t"], timezone.utc).isoformat())
            try:
                with open(self.jsonl_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(line, default=str) + "\n")
            except OSError as exc:  # logging must never take the app down
                _py_log.warning("could not write %s: %s", self.jsonl_path, exc)
        getattr(_py_log, "error" if level == "error" else "warning" if level == "warn" else "info")(
            "%s %s %s", kind, robot or "-", message)
        return entry

    def list(self, limit: int = 200, robot: str | None = None, level: str | None = None) -> list[dict]:
        rows = self.storage.list_log(limit=limit, robot_id=robot, level=level)
        return [{"event_id": r["event_id"], "seq": r["seq"], "t": r["at"], "level": r["level"], "kind": r["kind"],
                 "robot": r["robot_id"], "message": r["message"], "data": r["data"]} for r in rows]
