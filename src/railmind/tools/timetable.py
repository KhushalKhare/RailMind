"""In-memory timetable slice for one (dataset, service date, corridor) plus overlays.

Time base: seconds relative to the request's service date D. Trips of D keep
their GTFS seconds; trips of D-1 are shifted by -86400 so their after-midnight
calls (>= 24:00:00) land on D's timeline. This makes overnight journeys work.
(Wall-clock conversion ignores DST; the snapshot window Dec-Jan has no DST change.)

Overlays (delay / cancellation / hold) never mutate the cached slice; they return a copy.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Iterable

from railmind.tools.context import RunContext, ro_connect

_LOAD_SQL = """
WITH box_stops AS (
    SELECT stop_id FROM gtfs.stops
     WHERE dataset_id = %(ds)s AND location_type = 0
       AND stop_lat BETWEEN %(lat0)s AND %(lat1)s AND stop_lon BETWEEN %(lon0)s AND %(lon1)s
), box_trips AS (
    SELECT DISTINCT st.trip_id FROM gtfs.stop_times st
     WHERE st.dataset_id = %(ds)s AND st.stop_id IN (SELECT stop_id FROM box_stops)
)
SELECT t.trip_id, sd.service_date, st.stop_sequence, st.stop_id,
       COALESCE(s.parent_station, s.stop_id) AS station_id,
       COALESCE(p.stop_name, s.stop_name)     AS station_name,
       st.arrival_sec, st.departure_sec, st.pickup_type, st.drop_off_type,
       r.route_short_name, s.stop_lat, s.stop_lon
  FROM gtfs.service_day sd
  JOIN gtfs.trips t       ON t.dataset_id = sd.dataset_id AND t.service_id = sd.service_id
  JOIN gtfs.stop_times st ON st.dataset_id = t.dataset_id AND st.trip_id = t.trip_id
  JOIN gtfs.stops s       ON s.dataset_id = st.dataset_id AND s.stop_id = st.stop_id
  LEFT JOIN gtfs.stops p  ON p.dataset_id = s.dataset_id AND p.stop_id = s.parent_station
  JOIN gtfs.routes r      ON r.dataset_id = t.dataset_id AND r.route_id = t.route_id
 WHERE sd.dataset_id = %(ds)s
   AND sd.service_date IN (%(d)s, %(d)s - 1)
   AND t.trip_id IN (SELECT trip_id FROM box_trips)
 ORDER BY t.trip_id, sd.service_date, st.stop_sequence
"""


@dataclass(frozen=True)
class Call:
    seq: int
    stop_id: str
    station_id: str
    station_name: str
    arr: int
    dep: int
    pickup_ok: bool
    dropoff_ok: bool
    in_box: bool


@dataclass(frozen=True)
class TripRun:
    trip_id: str
    service_date: dt.date
    line: str | None
    calls: tuple[Call, ...]

    @property
    def key(self) -> str:
        return f"{self.trip_id}@{self.service_date.isoformat()}"


@dataclass(frozen=True)
class Connection:
    dep: int
    arr: int
    trip_key: str
    dep_idx: int            # index into TripRun.calls
    dep_station: str
    arr_station: str
    pickup_ok: bool         # boarding allowed at the departure call
    dropoff_ok: bool        # alighting allowed at the arrival call


class Timetable:
    def __init__(self, dataset_id: int, service_date: dt.date, trips: dict[str, TripRun],
                 overlays: tuple[str, ...] = ()):
        self.dataset_id = dataset_id
        self.service_date = service_date
        self.trips = trips
        self.overlays = overlays          # human-readable descriptions of applied overlays
        self._conns: list[Connection] | None = None

    # ------------------------------------------------------------------ queries
    def connections(self) -> list[Connection]:
        if self._conns is None:
            out = []
            for key, run in self.trips.items():
                c = run.calls
                for i in range(len(c) - 1):
                    out.append(Connection(c[i].dep, c[i + 1].arr, key, i, c[i].station_id, c[i + 1].station_id,
                                          c[i].pickup_ok, c[i + 1].dropoff_ok))
            out.sort(key=lambda x: (x.dep, x.arr))
            self._conns = out
        return self._conns

    def run_of(self, trip_id: str) -> TripRun | None:
        """The run of a trip on the service date D (preferred) or its after-midnight run from D-1."""
        own = self.trips.get(f"{trip_id}@{self.service_date.isoformat()}")
        if own:
            return own
        return self.trips.get(f"{trip_id}@{(self.service_date - dt.timedelta(days=1)).isoformat()}")

    def station_name(self, station_id: str) -> str:
        for run in self.trips.values():
            for c in run.calls:
                if c.station_id == station_id:
                    return c.station_name
        return station_id

    # ------------------------------------------------------------------ overlays
    def _with_run(self, key: str, new_run: TripRun | None, note: str) -> "Timetable":
        trips = dict(self.trips)
        if new_run is None:
            trips.pop(key, None)
        else:
            trips[key] = new_run
        return Timetable(self.dataset_id, self.service_date, trips, self.overlays + (note,))

    def with_delay(self, trip_id: str, from_station_id: str | None, minutes: int, *, kind: str = "delay"
                   ) -> "Timetable":
        """Shift the departure at from_station and every later call by +minutes (no recovery assumed)."""
        run = self.run_of(trip_id)
        if run is None:
            raise KeyError(f"trip {trip_id} does not run on {self.service_date}")
        start = _call_index(run, from_station_id)
        d = minutes * 60
        calls = list(run.calls)
        calls[start] = replace(calls[start], dep=calls[start].dep + d)
        for i in range(start + 1, len(calls)):
            calls[i] = replace(calls[i], arr=calls[i].arr + d, dep=calls[i].dep + d)
        return self._with_run(run.key, replace(run, calls=tuple(calls)),
                              f"{kind} {trip_id} +{minutes} min from {calls[start].station_name}")

    def with_hold(self, trip_id: str, at_station_id: str, minutes: int) -> "Timetable":
        return self.with_delay(trip_id, at_station_id, minutes, kind="HYPOTHETICAL hold")

    def with_cancellation(self, trip_id: str, from_station_id: str | None) -> "Timetable":
        """Trip runs only up to from_station (arrives there, no further service)."""
        run = self.run_of(trip_id)
        if run is None:
            raise KeyError(f"trip {trip_id} does not run on {self.service_date}")
        start = _call_index(run, from_station_id)
        if start == 0:
            return self._with_run(run.key, None, f"cancellation {trip_id} (whole trip)")
        calls = run.calls[: start + 1]
        return self._with_run(run.key, replace(run, calls=calls),
                              f"cancellation {trip_id} from {calls[-1].station_name}")

    def with_disruption(self, disruption) -> "Timetable":
        if disruption is None:
            return self
        if disruption.kind == "delay":
            return self.with_delay(disruption.trip_id, disruption.from_station_id, disruption.delay_min)
        return self.with_cancellation(disruption.trip_id, disruption.from_station_id)


def _call_index(run: TripRun, station_id: str | None) -> int:
    if station_id is None:
        return 0
    for i, c in enumerate(run.calls):
        if c.station_id == station_id or c.stop_id == station_id:
            return i
    raise KeyError(f"trip {run.trip_id} does not call at station {station_id}")


@lru_cache(maxsize=16)
def _load(url: str, dataset_id: int, service_date: dt.date, bbox: tuple) -> Timetable:
    lat0, lat1, lon0, lon1 = bbox
    rows: dict[str, list] = {}
    meta: dict[str, tuple] = {}
    with ro_connect(url) as conn:
        for (trip_id, sdate, seq, stop_id, station_id, station_name, arr, dep, pu, do, line,
             lat, lon) in conn.execute(_LOAD_SQL, {"ds": dataset_id, "d": service_date, "lat0": lat0,
                                                   "lat1": lat1, "lon0": lon0, "lon1": lon1}):
            shift = 0 if sdate == service_date else -86400
            key = f"{trip_id}@{sdate.isoformat()}"
            in_box = lat0 <= float(lat) <= lat1 and lon0 <= float(lon) <= lon1
            rows.setdefault(key, []).append(Call(seq, stop_id, station_id, station_name, arr + shift, dep + shift,
                                                 pu != 1, do != 1, in_box))
            meta[key] = (trip_id, sdate, line)
    trips = {}
    for key, calls in rows.items():
        trip_id, sdate, line = meta[key]
        if sdate != service_date and calls[-1].arr < 0:
            continue          # D-1 run that is finished before D begins: irrelevant
        trips[key] = TripRun(trip_id, sdate, line, tuple(calls))
    return Timetable(dataset_id, service_date, trips)


def load_timetable(ctx: RunContext) -> Timetable:
    return _load(ctx.url, ctx.dataset_id, ctx.service_date, ctx.bbox)


def runs_through(tt: Timetable, station_id: str) -> Iterable[tuple[TripRun, int]]:
    for run in tt.trips.values():
        for i, c in enumerate(run.calls):
            if c.station_id == station_id:
                yield run, i
