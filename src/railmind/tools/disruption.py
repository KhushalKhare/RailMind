"""find_affected_connections: transfers that were feasible in the timetable but break under a disruption."""
from __future__ import annotations

import math
from dataclasses import dataclass

from railmind.tools.base import tool
from railmind.tools.context import RunContext
from railmind.tools.contracts import Disruption, Source, ToolResult, gtfs_time
from railmind.tools.timetable import Timetable, TripRun, load_timetable, runs_through

CONNECTION_WINDOW_SEC = 60 * 60     # ASSUMPTION: a "planned connection" departs within 60 min after arrival


@dataclass
class AffectedConnection:
    station_id: str
    station_name: str
    feeder_call_idx: int
    feeder_planned_arr: int
    feeder_new_arr: int | None          # None = feeder no longer reaches the station
    connecting: TripRun
    connecting_call_idx: int
    connecting_dep: int

    @property
    def planned_slack_min(self) -> float:
        return (self.connecting_dep - self.feeder_planned_arr) / 60

    def new_slack_min(self) -> float | None:
        return None if self.feeder_new_arr is None else (self.connecting_dep - self.feeder_new_arr) / 60

    def hold_needed_min(self, mct: int) -> int | None:
        if self.feeder_new_arr is None:
            return None
        return max(0, math.ceil((self.feeder_new_arr + mct - self.connecting_dep) / 60))

    def as_dict(self, mct: int) -> dict:
        return {"station_id": self.station_id, "station": self.station_name,
                "feeder_arrival_planned": gtfs_time(self.feeder_planned_arr),
                "feeder_arrival_new": None if self.feeder_new_arr is None else gtfs_time(self.feeder_new_arr),
                "connecting_trip_id": self.connecting.trip_id, "connecting_line": self.connecting.line,
                "connecting_departure": gtfs_time(self.connecting_dep),
                "connecting_destination": self.connecting.calls[-1].station_name,
                "planned_slack_min": round(self.planned_slack_min, 1),
                "new_slack_min": None if self.new_slack_min() is None else round(self.new_slack_min(), 1),
                "hold_needed_min": self.hold_needed_min(mct)}


def disruption_start(tt: Timetable, d: Disruption) -> tuple[TripRun, int]:
    run = tt.run_of(d.trip_id)
    if run is None:
        raise ValueError(f"trip {d.trip_id} does not run on {tt.service_date}")
    if d.from_station_id is None:
        return run, 0
    for i, c in enumerate(run.calls):
        if d.from_station_id in (c.station_id, c.stop_id):
            return run, i
    raise ValueError(f"trip {d.trip_id} does not call at station {d.from_station_id}")


def compute_affected(tt: Timetable, d: Disruption, mct: int) -> tuple[list[AffectedConnection], int]:
    """Returns (missed connections, number of planned connections that still work)."""
    run, start = disruption_start(tt, d)
    disrupted = tt.with_disruption(d).trips.get(run.key)
    missed, still_ok, seen = [], 0, set()
    for i in range(start + 1, len(run.calls)):
        call = run.calls[i]
        if not (call.dropoff_ok and call.in_box):
            continue
        new_arr = disrupted.calls[i].arr if disrupted is not None and i < len(disrupted.calls) else None
        visited = {c.station_id for c in run.calls[:i]}
        cands = sorted(((other, j) for other, j in runs_through(tt, call.station_id)
                        if other.key != run.key and j < len(other.calls) - 1 and other.calls[j].pickup_ok
                        and other.calls[j + 1].station_id not in visited     # no backtracking transfers
                        and call.arr + mct <= other.calls[j].dep <= call.arr + CONNECTION_WINDOW_SEC),
                       key=lambda x: (x[0].calls[x[1]].dep, x[0].key))
        first_per_direction = set()
        for other, j in cands:
            oc = other.calls[j]
            direction = (other.line, other.calls[-1].station_id)
            if other.key in seen or direction in first_per_direction:
                continue        # ASSUMPTION: passengers plan the first train of each line+direction
            first_per_direction.add(direction)
            seen.add(other.key)
            if new_arr is None or oc.dep < new_arr + mct:
                missed.append(AffectedConnection(call.station_id, call.station_name, i, call.arr, new_arr,
                                                 other, j, oc.dep))
            else:
                still_ok += 1
    missed.sort(key=lambda a: (a.feeder_call_idx, a.connecting_dep))
    return missed, still_ok


@tool("find_affected_connections")
def find_affected_connections(ctx: RunContext, disruption: Disruption) -> ToolResult:
    tt = load_timetable(ctx)
    missed, ok = compute_affected(tt, disruption, ctx.min_transfer_sec)
    run, start = disruption_start(tt, disruption)
    return ToolResult(
        tool="find_affected_connections", status="OK" if missed else "NO_RESULT",
        data={"disrupted_trip": {"trip_id": run.trip_id, "line": run.line,
                                 "from_station": run.calls[start].station_name},
              "missed_connections_count": len(missed), "still_feasible_connections": ok,
              "missed_connections": [m.as_dict(ctx.min_transfer_sec) for m in missed[:25]]},
        message=None if missed else "no planned connection is broken by this disruption",
        sources=[Source(dataset_id=ctx.dataset_id, table="gtfs.stop_times",
                        keys={"trip_id": m.connecting.trip_id}) for m in missed[:25]],
        assumptions=list(ctx.assumptions) + [
            "planned connection = first departure of each line+direction within 60 min after "
            "scheduled arrival + minimum transfer time (ASSUMPTION)",
            "delay persists unchanged to the end of the trip (no recovery modelled)",
            "only stations inside the corridor scope are analysed"],
        data_class="simulated")


@tool("define_disruption")
def define_disruption(ctx: RunContext, kind: str, trip_id: str, from_station_id: str | None,
                      delay_min: int | None = None) -> ToolResult:
    """Declare the SIMULATED disruption after checking the trip runs on the date and calls at the station."""
    d = Disruption(kind=kind, trip_id=trip_id, from_station_id=from_station_id, delay_min=delay_min)
    run, i = disruption_start(load_timetable(ctx), d)
    return ToolResult(tool="define_disruption", status="OK", data_class="simulated",
                      data={"disruption": d.model_dump(), "line": run.line, "from_station": run.calls[i].station_name,
                            "scheduled_departure": gtfs_time(run.calls[i].dep), "_scheduled_sec": run.calls[i].dep},
                      assumptions=["the disruption is a SIMULATED scenario input, not observed data"])
