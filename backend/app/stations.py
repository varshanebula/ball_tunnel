"""Settings edited on the dashboard and kept across restarts (data_dir/ui-settings.json).

stations  per robot: the robot trigger (AS monitor terminal link, trigger signal, video, video length). The
          config file's [io_trigger] is the starting point; its `enabled` is the master switch for the feature.
          Robots without saved settings start from [io_trigger] (same signal / video), switched off, with the
          controller address from [[robots]].
screens   kiosk screen name → robot it shows. A screen page /screen/<name> shows the robot assigned here; a
          name equal to a robot id (R1 …) shows that robot until it is assigned elsewhere.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, replace
from pathlib import Path

from .config import Config, IoTriggerSettings, validate_io_trigger

STATION_FIELDS = ("enabled", "host", "port", "input", "output", "video", "video_length_s", "video_fit", "lead_ms")
SCREEN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")


class UiSettings:
    def __init__(self, config: Config):
        self.config = config
        self.path = Path(config.data_dir) / "ui-settings.json"
        self.data: dict = {"stations": {}, "screens": {}}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.data["stations"] = {k: v for k, v in (raw.get("stations") or {}).items() if isinstance(v, dict)}
                self.data["screens"] = {k: v for k, v in (raw.get("screens") or {}).items() if isinstance(v, str)}
                if isinstance(raw.get("loop"), dict):
                    self.data["loop"] = raw["loop"]
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # ------------------------------------------------------------------ robot triggers
    @property
    def triggers_enabled(self) -> bool:
        return self.config.io_trigger.enabled

    def _default(self, robot_id: str) -> IoTriggerSettings:
        base = self.config.io_trigger
        if base.robot == robot_id:
            return base
        r = self.config.robot(robot_id)
        return replace(base, robot=robot_id, enabled=False, host=(r.ip if r else "") or "", output=0, program="")

    def station(self, robot_id: str) -> IoTriggerSettings:
        saved = self.data["stations"].get(robot_id, {})
        s = self._default(robot_id)
        try:
            return replace(s, **{k: saved[k] for k in STATION_FIELDS if k in saved})
        except TypeError:
            return s

    def stations(self) -> list[IoTriggerSettings]:
        return [self.station(r.id) for r in self.config.robots]

    def update_station(self, robot_id: str, changes: dict) -> IoTriggerSettings:
        """Validates and stores the changed fields; returns the new settings (ValueError if invalid)."""
        if self.config.robot(robot_id) is None:
            raise ValueError(f"unknown robot {robot_id}")
        clean = {k: v for k, v in changes.items() if k in STATION_FIELDS and v is not None}
        if "host" in clean:
            clean["host"] = str(clean["host"]).strip()
        if "video" in clean:
            v = str(clean["video"]).strip().strip('"')
            if v and not Path(v).is_absolute():
                raise ValueError("video: give the full path of the MP4 file, e.g. D:\\videos\\ball.mp4")
            clean["video"] = str(Path(v).resolve()) if v else ""
        new = replace(self.station(robot_id), **clean)
        if new.enabled and not new.host:
            raise ValueError("enter the robot controller's IP address")
        validate_io_trigger(new, self.config, prefix="")
        saved = self.data["stations"].setdefault(robot_id, {})
        saved.update({k: asdict(new)[k] for k in STATION_FIELDS})
        self._save()
        return new

    # ------------------------------------------------------------------ kiosk screens
    def screen_robot(self, name: str) -> str | None:
        if name in self.data["screens"]:
            rid = self.data["screens"][name]
            return rid if self.config.robot(rid) else None
        up = name.upper()
        return up if self.config.robot(up) else None

    def assign_screen(self, name: str, robot_id: str | None) -> None:
        if not SCREEN_NAME.fullmatch(name):
            raise ValueError("screen names use letters, digits, - _ . (up to 32)")
        if robot_id and self.config.robot(robot_id) is None:
            raise ValueError(f"unknown robot {robot_id}")
        self.data["screens"][name] = robot_id or ""
        self._save()

    def forget_screen(self, name: str) -> None:
        if self.data["screens"].pop(name, None) is not None:
            self._save()

    def known_screens(self) -> dict[str, str]:
        return dict(self.data["screens"])
