"""Synthetic passenger groups and passenger-delay arithmetic.

The GTFS feed contains NO passenger data. Every group here is SYNTHETIC and labelled so.
"""
from __future__ import annotations

from dataclasses import dataclass

from railmind.tools import csa
from railmind.tools.base import parse_hhmm, tool
from railmind.tools.context import RunContext
from railmind.tools.contracts import Disruption, Journey, SyntheticDemand, ToolResult
from railmind.tools.disruption import compute_affected, disruption_start
from railmind.tools.timetable import Timetable


@dataclass(frozen=True)
class PassengerGroup:
    group_id: str
    kind: str                 # "transfer" | "od"
    pax: int                  # SYNTHETIC
    origin_station_id: str
    destination_station_id: str
    planned: Journey          # on the undisrupted timetable
    description: str

    @property
    def lines(self) -> frozenset[str]:
        return frozenset(l.line for l in self.planned.legs if l.line)


def build_groups(tt: Timetable, d: Disruption, demand: SyntheticDemand, mct: int,
                 origin_station_id: str | None = None, destination_station_id: str | None = None
                 ) -> list[PassengerGroup]:
    """Transfer groups (one per broken planned connection) plus an optional requested OD group.

    ASSUMPTION: transfer passengers are on the disrupted train from the station where the
    disruption starts and continue on the connecting train to its last in-scope stop.
    """
    run, start = disruption_start(tt, d)
    groups: list[PassengerGroup] = []
    missed, _ = compute_affected(tt, d, mct)
    for n, m in enumerate(missed, 1):
        other = m.connecting
        dest_idx = next((k for k in range(len(other.calls) - 1, m.connecting_call_idx, -1)
                         if other.calls[k].in_box and other.calls[k].dropoff_ok), None)
        if dest_idx is None or start >= m.feeder_call_idx:
            continue
        legs = [csa.leg_between(tt, run.key, start, m.feeder_call_idx),
                csa.leg_between(tt, other.key, m.connecting_call_idx, dest_idx)]
        dest = other.calls[dest_idx]
        groups.append(PassengerGroup(
            f"T{n}", "transfer", demand.per_transfer_group, run.calls[start].station_id, dest.station_id,
            Journey(origin_station_id=run.calls[start].station_id, destination_station_id=dest.station_id,
                    legs=legs),
            f"{run.line} -> {other.line} at {m.station_name}, to {dest.station_name}"))
    if origin_station_id and destination_station_id:
        idx = next((i for i, c in enumerate(run.calls) if c.station_id == origin_station_id), None)
        if idx is None:
            raise ValueError(f"trip {d.trip_id} does not call at origin {origin_station_id}")
        js = csa.earliest_arrival(tt, origin_station_id, destination_station_id, run.calls[idx].dep,
                                  max_transfers=2, min_transfer_sec=mct, first_trip_key=run.key)
        if not js:
            raise ValueError("no planned journey from the origin to the destination starting on this train")
        best = min(js, key=lambda j: (j.arr_sec, j.transfers))
        groups.append(PassengerGroup("OD", "od", demand.requested_od_group, origin_station_id,
                                     destination_station_id, best,
                                     f"requested group {best.legs[0].board_station_name} -> "
                                     f"{best.legs[-1].alight_station_name}"))
    return groups


def passenger_delay(planned_arr_sec: int, actual_arr_sec: int | None, pax: int) -> dict:
    if actual_arr_sec is None:
        return {"delay_min": None, "passenger_hours": None, "stranded": True, "passengers": pax}
    delay = (actual_arr_sec - planned_arr_sec) / 60
    return {"delay_min": round(delay, 1), "passenger_hours": round(delay * pax / 60, 2),
            "stranded": False, "passengers": pax}


@tool("calculate_passenger_delay")
def calculate_passenger_delay(ctx: RunContext, planned_arrival: str, actual_arrival: str | None,
                              passengers: int) -> ToolResult:
    if not 0 <= passengers <= 100_000:
        raise ValueError("passengers must be 0..100000")
    actual = None if actual_arrival is None else parse_hhmm(actual_arrival)
    return ToolResult(tool="calculate_passenger_delay", status="OK",
                      data=passenger_delay(parse_hhmm(planned_arrival), actual, passengers),
                      assumptions=["passenger count is a SYNTHETIC input unless stated otherwise",
                                   "actual_arrival None = no feasible journey (stranded)"],
                      data_class="simulated")
