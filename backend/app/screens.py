"""Kiosk screen connections (pages on CPU A/B/C) and the CPU status derived from them."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from .config import Config


class Sender(Protocol):
    async def send_json(self, data: Any) -> None: ...


@dataclass
class ScreenClient:
    robot_id: str | None     # robot whose view this screen shows; None = not assigned
    ws: Sender
    address: str
    name: str = ""           # screen name from its page address (/screen/<name>)
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)


class ScreenHub:
    def __init__(self, config: Config):
        self.config = config
        self.clients: list[ScreenClient] = []
        self.previews: dict[str, set] = {}   # dashboard previews: receive messages, never count as screens

    def add_preview(self, robot_id: str, ws: Sender) -> None:
        self.previews.setdefault(robot_id, set()).add(ws)

    def remove_preview(self, robot_id: str, ws: Sender) -> None:
        self.previews.get(robot_id, set()).discard(ws)

    def add(self, robot_id: str | None, ws: Sender, address: str, name: str = "") -> ScreenClient:
        c = ScreenClient(robot_id, ws, address, name or (robot_id or "?"))
        self.clients.append(c)
        return c

    def remove(self, client: ScreenClient) -> None:
        if client in self.clients:
            self.clients.remove(client)

    def for_robot(self, robot_id: str) -> list[ScreenClient]:
        return [c for c in self.clients if c.robot_id == robot_id]

    def named(self, name: str) -> list[ScreenClient]:
        return [c for c in self.clients if c.name == name]

    async def send_client(self, c: ScreenClient, message: dict) -> bool:
        try:
            await c.ws.send_json(message)
            return True
        except Exception:
            self.remove(c)
            return False

    async def send(self, robot_id: str, message: dict) -> int:
        sent = 0
        for c in list(self.for_robot(robot_id)):
            try:
                await c.ws.send_json(message)
                sent += 1
            except Exception:
                self.remove(c)
        for ws in list(self.previews.get(robot_id, ())):
            try:
                await ws.send_json(message)
            except Exception:
                self.remove_preview(robot_id, ws)
        return sent

    async def broadcast(self, message: dict) -> None:
        for rid in {c.robot_id for c in self.clients if c.robot_id}:
            await self.send(rid, message)

    def cpu_status(self) -> list[dict]:
        out = []
        for cpu, robot_ids in self.config.cpus.items():
            screens = []
            for rid in robot_ids:
                cl = self.for_robot(rid)
                screens.append({
                    "robot": rid,
                    "connected": bool(cl),
                    "clients": len(cl),
                    "address": cl[0].address if cl else None,
                    "last_seen": max((c.last_seen for c in cl), default=None),
                })
            n = sum(1 for s in screens if s["connected"])
            status = "online" if n == len(screens) else ("partial" if n else "offline")
            addrs = sorted({s["address"] for s in screens if s["address"]})
            out.append({"cpu": cpu, "status": status, "screens": screens,
                        "connected": n, "expected": len(screens), "addresses": addrs})
        return out
