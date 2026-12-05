"""Small media helpers (no external tools needed)."""
from __future__ import annotations

import struct


def mp4_duration_ms(path: str) -> int | None:
    """Duration of an MP4/MOV from its 'mvhd' box, or None if it cannot be read."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    i = data.find(b"mvhd")
    if i < 0:
        return None
    version = data[i + 4]
    try:
        if version == 1:
            timescale, duration = struct.unpack(">IQ", data[i + 24:i + 36])
        else:
            timescale, duration = struct.unpack(">II", data[i + 16:i + 24])
    except struct.error:
        return None
    if not timescale:
        return None
    return round(duration * 1000 / timescale)
