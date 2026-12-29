"""Shared helpers for tool implementations."""
from __future__ import annotations

import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

import psycopg

from railmind.tools.contracts import ToolResult

_HHMM = re.compile(r"^([0-9]{1,2}):([0-5][0-9])(?::([0-5][0-9]))?$")


def parse_hhmm(value: str) -> int:
    """'07:23' / '25:10' / '07:23:00' -> seconds of the service day."""
    m = _HHMM.match(value.strip())
    if not m:
        raise ValueError(f"time must be HH:MM (GTFS hours may exceed 24), got {value!r}")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3) or 0)


class UnknownStation(ValueError):
    """A supplied station id does not exist as a station in the pinned dataset."""


_raise_connection_errors: ContextVar[bool] = ContextVar("raise_connection_errors", default=False)


@contextmanager
def connection_errors_raised():
    """Inside this block a lost database connection interrupts the run instead of becoming an ERROR tool result,
    so a caller with persistent checkpoints can repeat the step (API runner, BUG-018)."""
    token = _raise_connection_errors.set(True)
    try:
        yield
    finally:
        _raise_connection_errors.reset(token)


def tool(name: str):
    """Time a tool call and turn unexpected exceptions into ERROR results (never into data)."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs) -> ToolResult:
            t0 = time.perf_counter()
            try:
                res = fn(*args, **kwargs)
            except UnknownStation as exc:
                res = ToolResult(tool=name, status="UNKNOWN_STATION", message=str(exc))
            except (KeyError, ValueError) as exc:
                res = ToolResult(tool=name, status="INVALID_INPUT", message=str(exc).strip("'\""))
            except Exception as exc:  # DB down, timeout, bug: report, do not fabricate
                if _raise_connection_errors.get() and isinstance(exc, psycopg.OperationalError) \
                        and not isinstance(exc, psycopg.errors.QueryCanceled):     # a slow query stays an ERROR
                    raise
                res = ToolResult(tool=name, status="ERROR", message=f"{type(exc).__name__}: {exc}")
            res.tool = name
            res.elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            return res
        return wrapper
    return deco
