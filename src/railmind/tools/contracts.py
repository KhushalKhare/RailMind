"""Pydantic contracts shared by the deterministic tools, the baseline and the agent.

Data classes (CLAUDE.md section 5):
  real      - copied from the GTFS timetable
  derived   - computed deterministically from real data only
  synthetic - invented inputs (passenger demand, capacities)
  simulated - outputs that depend on synthetic or hypothetical inputs (disruptions, strategies)
"""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

DataClass = Literal["real", "derived", "synthetic", "simulated"]
# UNKNOWN_STATION: a supplied station id is not a station of the pinned dataset (BUG-008); never NO_RESULT
Status = Literal["OK", "NOT_FOUND", "AMBIGUOUS", "INVALID_INPUT", "UNKNOWN_STATION", "NO_RESULT", "ERROR"]
Verdict = Literal["PASS", "FAIL", "UNKNOWN"]


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def gtfs_time(sec: int) -> str:
    """Seconds relative to the service day -> GTFS 'HH:MM:SS' (negative = previous day)."""
    sign = "-" if sec < 0 else ""
    sec = abs(sec)
    return f"{sign}{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def local_time(service_date: dt.date, sec: int) -> str:
    """Local wall-clock time. Valid inside the snapshot window, which has no DST change."""
    return (dt.datetime.combine(service_date, dt.time()) + dt.timedelta(seconds=sec)).strftime("%Y-%m-%d %H:%M")


class Source(BaseModel):
    dataset_id: int
    table: str
    keys: dict[str, Any]


class ToolResult(BaseModel):
    result_id: str = Field(default_factory=lambda: new_id("r"))
    tool: str
    status: Status
    data: Any = None
    message: str | None = None
    sources: list[Source] = []
    assumptions: list[str] = []
    data_class: DataClass = "real"
    elapsed_ms: float = 0.0


class Disruption(BaseModel):
    """A HYPOTHETICAL disruption scenario (simulated input, never observed data)."""
    kind: Literal["delay", "cancellation"]
    trip_id: str = Field(min_length=1, max_length=20)
    from_station_id: str | None = Field(
        None, description="Station (parent stop_id) where the delay/cancellation starts; default: first stop")
    delay_min: int | None = Field(None, ge=1, le=600)
    data_class: Literal["simulated"] = "simulated"

    @model_validator(mode="after")
    def _check(self) -> "Disruption":
        if self.kind == "delay" and self.delay_min is None:
            raise ValueError("delay_min is required for a delay")
        if self.kind == "cancellation" and self.delay_min is not None:
            raise ValueError("delay_min must be empty for a cancellation")
        return self


class Leg(BaseModel):
    trip_id: str
    trip_service_date: dt.date
    line: str | None
    board_stop_id: str
    board_station_id: str
    board_station_name: str
    board_seq: int
    alight_stop_id: str
    alight_station_id: str
    alight_station_name: str
    alight_seq: int
    dep_sec: int            # relative to the request's service date (may be >= 86400 or < 0)
    arr_sec: int
    intermediate_stations: list[str] = []


class Journey(BaseModel):
    journey_id: str = Field(default_factory=lambda: new_id("j"))
    origin_station_id: str
    destination_station_id: str
    legs: list[Leg]

    @property
    def dep_sec(self) -> int:
        return self.legs[0].dep_sec

    @property
    def arr_sec(self) -> int:
        return self.legs[-1].arr_sec

    @property
    def transfers(self) -> int:
        return len(self.legs) - 1

    def summary(self, service_date: dt.date) -> dict:
        return {
            "journey_id": self.journey_id,
            "departure": gtfs_time(self.dep_sec), "arrival": gtfs_time(self.arr_sec),
            "arrival_local": local_time(service_date, self.arr_sec),
            "duration_min": round((self.arr_sec - self.dep_sec) / 60, 1),
            "transfers": self.transfers,
            "legs": [{"trip_id": l.trip_id, "line": l.line, "from": l.board_station_name,
                      "dep": gtfs_time(l.dep_sec), "to": l.alight_station_name, "arr": gtfs_time(l.arr_sec),
                      "board_platform_stop": l.board_stop_id, "alight_platform_stop": l.alight_stop_id}
                     for l in self.legs],
        }


class SyntheticDemand(BaseModel):
    """SYNTHETIC passenger numbers. The dataset contains no demand data."""
    per_transfer_group: int = Field(20, ge=0, le=10_000)
    onboard_held_train: int = Field(150, ge=0, le=10_000)
    requested_od_group: int = Field(50, ge=0, le=10_000)
    data_class: Literal["synthetic"] = "synthetic"


class CheckResult(BaseModel):
    check: str
    verdict: Verdict
    detail: str = ""


class VerificationReport(BaseModel):
    verdict: Verdict
    checks: list[CheckResult]

    @classmethod
    def from_checks(cls, checks: list[CheckResult]) -> "VerificationReport":
        if any(c.verdict == "FAIL" for c in checks):
            v: Verdict = "FAIL"
        elif any(c.verdict == "UNKNOWN" for c in checks) or not checks:
            v = "UNKNOWN"
        else:
            v = "PASS"
        return cls(verdict=v, checks=checks)
