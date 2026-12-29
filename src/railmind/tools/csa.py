"""Connection Scan Algorithm (Dibbelt, Pajor, Strasser, Wagner 2013), round-based.

Why CSA: it is exact for earliest-arrival queries on a timetable, handles
time-dependent transfers natively and runs in O(#connections) per round,
in ~100 lines without dependencies. A static graph (e.g. NetworkX shortest
path) ignores departure times and transfer feasibility.

Round k allows at most k transfers (k+1 trips), which bounds transfers and yields
the Pareto set over (arrival time, number of transfers).

Rules:
  - boarding at the origin: departure >= t0 (no transfer time)
  - transfer at a station: departure >= arrival + min_transfer_sec (station level)
  - staying on the same trip needs no transfer time
  - board only where pickup is allowed, alight only where drop-off is allowed
"""
from __future__ import annotations

from dataclasses import dataclass

from railmind.tools.contracts import Journey, Leg
from railmind.tools.timetable import Connection, Timetable

INF = float("inf")


@dataclass
class _Ptr:
    board: Connection        # first connection of the leg (where the trip was boarded)
    alight: Connection       # last connection of the leg
    prev_round: int          # round in which the boarding station was reached (-1 = origin)


def earliest_arrival(tt: Timetable, origin: str, destination: str, t0: int, *, max_transfers: int = 2,
                     min_transfer_sec: int = 180, first_trip_key: str | None = None,
                     exclude_trips: frozenset[str] = frozenset()) -> list[Journey]:
    """Return the Pareto-optimal journeys (one per number of transfers that improves arrival)."""
    conns = tt.connections()
    rounds_arr: list[dict[str, int]] = []
    rounds_ptr: list[dict[str, _Ptr]] = []
    for k in range(max_transfers + 1):
        prev = rounds_arr[k - 1] if k else {}
        arr: dict[str, int] = dict(prev)
        ptr: dict[str, _Ptr] = {}
        boarded: dict[str, tuple[Connection, int]] = {}      # trip_key -> (boarding conn, prev_round)
        for c in conns:
            if c.dep < t0 or c.trip_key in exclude_trips:
                continue
            if c.trip_key not in boarded and c.pickup_ok:
                if k == 0:
                    ok = c.dep_station == origin and (first_trip_key is None or c.trip_key == first_trip_key)
                    if ok:
                        boarded[c.trip_key] = (c, -1)
                elif c.dep_station in prev and c.dep_station != origin and \
                        c.dep >= prev[c.dep_station] + min_transfer_sec:
                    boarded[c.trip_key] = (c, k - 1)
            if c.trip_key in boarded and c.dropoff_ok and c.arr_station != origin:
                if c.arr < arr.get(c.arr_station, INF):
                    board, pr = boarded[c.trip_key]
                    arr[c.arr_station] = c.arr
                    ptr[c.arr_station] = _Ptr(board, c, pr)
        rounds_arr.append(arr)
        rounds_ptr.append(ptr)

    journeys, best = [], INF
    for k in range(max_transfers + 1):
        a = rounds_arr[k].get(destination, INF)
        if a < best and destination in rounds_ptr[k]:
            best = a
            journeys.append(_extract(tt, rounds_ptr, k, origin, destination))
    return journeys


def _extract(tt: Timetable, rounds_ptr, k: int, origin: str, destination: str) -> Journey:
    legs: list[Leg] = []
    station, rnd = destination, k
    while True:
        while station not in rounds_ptr[rnd]:     # reached in an earlier round
            rnd -= 1
        p = rounds_ptr[rnd][station]
        legs.append(_leg(tt, p.board, p.alight))
        if p.prev_round < 0:
            break
        station, rnd = p.board.dep_station, p.prev_round
    legs.reverse()
    return Journey(origin_station_id=origin, destination_station_id=destination, legs=legs)


def _leg(tt: Timetable, board: Connection, alight: Connection) -> Leg:
    return leg_between(tt, board.trip_key, board.dep_idx, alight.dep_idx + 1)


def leg_between(tt: Timetable, trip_key: str, i: int, j: int) -> Leg:
    """A leg on run trip_key from call index i to call index j (times taken from tt, i.e. with overlays)."""
    run = tt.trips[trip_key]
    b, a = run.calls[i], run.calls[j]
    return Leg(trip_id=run.trip_id, trip_service_date=run.service_date, line=run.line,
               board_stop_id=b.stop_id, board_station_id=b.station_id, board_station_name=b.station_name,
               board_seq=b.seq, alight_stop_id=a.stop_id, alight_station_id=a.station_id,
               alight_station_name=a.station_name, alight_seq=a.seq, dep_sec=b.dep, arr_sec=a.arr,
               intermediate_stations=[c.station_name for c in run.calls[i + 1: j]])


def alternatives(tt: Timetable, origin: str, destination: str, t0: int, *, max_transfers: int = 2,
                 max_results: int = 3, min_transfer_sec: int = 180,
                 exclude_trips: frozenset[str] = frozenset()) -> list[Journey]:
    """Up to max_results distinct journeys: Pareto sets from successively later departures."""
    found: dict[tuple, Journey] = {}
    t = t0
    for _ in range(max_results * 3):
        js = earliest_arrival(tt, origin, destination, t, max_transfers=max_transfers,
                              min_transfer_sec=min_transfer_sec, exclude_trips=exclude_trips)
        if not js:
            break
        for j in js:
            found.setdefault(tuple((l.trip_id, l.board_seq, l.alight_seq) for l in j.legs), j)
        if len(found) >= max_results:
            break
        t = min(j.dep_sec for j in js) + 1
    ranked = sorted(found.values(), key=lambda j: (j.arr_sec, j.transfers, j.dep_sec))
    return ranked[:max_results]
