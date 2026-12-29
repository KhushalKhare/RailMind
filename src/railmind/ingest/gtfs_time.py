"""GTFS time <-> seconds. Mirrors gtfs.parse_gtfs_time / gtfs.format_gtfs_time in SQL.

GTFS times are measured from "noon minus 12h" of the service date and may
exceed 24:00:00 (e.g. 30:02:00 for a trip continuing after midnight), so they
are kept as integer seconds and never as a wall-clock time type.
"""
from __future__ import annotations

import re

_TIME_RE = re.compile(r"^([0-9]{1,3}):([0-5][0-9]):([0-5][0-9])$")


def parse_gtfs_time(value: str) -> int:
    m = _TIME_RE.match(value)
    if not m:
        raise ValueError(f"invalid GTFS time: {value!r}")
    h, mi, s = (int(g) for g in m.groups())
    return h * 3600 + mi * 60 + s


def format_gtfs_time(seconds: int) -> str:
    if seconds < 0:
        raise ValueError("GTFS time cannot be negative")
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"
