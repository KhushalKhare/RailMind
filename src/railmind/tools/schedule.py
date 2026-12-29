"""find_departures and get_train_schedule (real timetable data)."""
from __future__ import annotations

import datetime as dt

from railmind.tools.base import parse_hhmm, tool
from railmind.tools.context import RunContext
from railmind.tools.contracts import Source, ToolResult, gtfs_time, local_time
from railmind.tools.stations import check_station_ids
from railmind.tools.timetable import load_timetable, runs_through

_SCHEDULE_SQL = """
SELECT st.stop_sequence, st.stop_id, COALESCE(s.parent_station, s.stop_id), COALESCE(p.stop_name, s.stop_name),
       st.arrival_sec, st.departure_sec, st.pickup_type, st.drop_off_type
  FROM gtfs.stop_times st
  JOIN gtfs.stops s ON s.dataset_id = st.dataset_id AND s.stop_id = st.stop_id
  LEFT JOIN gtfs.stops p ON p.dataset_id = s.dataset_id AND p.stop_id = s.parent_station
 WHERE st.dataset_id = %(ds)s AND st.trip_id = %(trip)s
 ORDER BY st.stop_sequence
"""
_TRIP_SQL = """
SELECT r.route_short_name, a.agency_name,
       array(SELECT sd.service_date FROM gtfs.service_day sd
              WHERE sd.dataset_id = t.dataset_id AND sd.service_id = t.service_id
                AND sd.service_date IN (%(d)s, %(d)s - 1) ORDER BY sd.service_date)
  FROM gtfs.trips t
  JOIN gtfs.routes r ON r.dataset_id = t.dataset_id AND r.route_id = t.route_id
  JOIN gtfs.agency a ON a.dataset_id = r.dataset_id AND a.agency_id = r.agency_id
 WHERE t.dataset_id = %(ds)s AND t.trip_id = %(trip)s
"""


@tool("find_departures")
def find_departures(ctx: RunContext, station_id: str, time_from: str, time_to: str,
                    line: str | None = None, towards_station_id: str | None = None) -> ToolResult:
    t0, t1 = parse_hhmm(time_from), parse_hhmm(time_to)
    if t1 < t0 or t1 - t0 > 6 * 3600:
        raise ValueError("time window must be ordered and at most 6 hours")
    check_station_ids(ctx, station_id=station_id, towards_station_id=towards_station_id)
    tt = load_timetable(ctx)
    out = []
    for run, i in runs_through(tt, station_id):
        c = run.calls[i]
        if not (c.pickup_ok and i < len(run.calls) - 1 and t0 <= c.dep <= t1):
            continue
        if line and (run.line or "").lower() != line.lower():
            continue
        later = [x.station_id for x in run.calls[i + 1:] if x.dropoff_ok]
        if towards_station_id and towards_station_id not in later:
            continue
        out.append({"trip_id": run.trip_id, "line": run.line, "departure": gtfs_time(c.dep),
                    "departure_local": local_time(ctx.service_date, c.dep), "platform_stop_id": c.stop_id,
                    "destination": run.calls[-1].station_name,
                    "trip_service_date": run.service_date.isoformat(), "_sec": c.dep})
    out.sort(key=lambda d: (d["_sec"], d["line"] or ""))
    for d in out:
        d.pop("_sec")
    src = [Source(dataset_id=ctx.dataset_id, table="gtfs.stop_times", keys={"trip_id": d["trip_id"]})
           for d in out]
    if not out:
        return ToolResult(tool="find_departures", status="NO_RESULT",
                          message="no departures match (station id, window, line, direction)")
    return ToolResult(tool="find_departures", status="OK", data={"departures": out[:30], "count": len(out)},
                      sources=src[:30],
                      message=None if len(out) == 1 else f"{len(out)} trains match; identify one before analysing")


@tool("get_train_schedule")
def get_train_schedule(ctx: RunContext, trip_id: str) -> ToolResult:
    with ctx.connect() as conn:
        trip = conn.execute(_TRIP_SQL, {"ds": ctx.dataset_id, "trip": trip_id, "d": ctx.service_date}).fetchone()
        if trip is None:
            return ToolResult(tool="get_train_schedule", status="NOT_FOUND",
                              message=f"trip {trip_id!r} does not exist in dataset {ctx.dataset_id}")
        rows = conn.execute(_SCHEDULE_SQL, {"ds": ctx.dataset_id, "trip": trip_id}).fetchall()
    line, agency, dates = trip
    d = ctx.service_date
    if d in dates:
        shift, run_date = 0, d
    elif (d - dt.timedelta(days=1)) in dates and rows[-1][4] >= 86400:
        shift, run_date = -86400, d - dt.timedelta(days=1)       # previous day's run, continuing after midnight
    else:
        return ToolResult(tool="get_train_schedule", status="INVALID_INPUT",
                          message=f"trip {trip_id} ({line}) does not run on {d}",
                          sources=[Source(dataset_id=ctx.dataset_id, table="gtfs.trips", keys={"trip_id": trip_id})])
    calls = [{"seq": seq, "station_id": sid, "station": name, "platform_stop_id": stop,
              "arrival": gtfs_time(arr + shift), "departure": gtfs_time(dep + shift),
              "arrival_local": local_time(d, arr + shift),
              "boarding_allowed": pu != 1, "alighting_allowed": do != 1}
             for seq, stop, sid, name, arr, dep, pu, do in rows]
    return ToolResult(tool="get_train_schedule", status="OK",
                      data={"trip_id": trip_id, "line": line, "operator": agency,
                            "trip_service_date": run_date.isoformat(), "runs_on_service_date": True,
                            "calls": calls},
                      sources=[Source(dataset_id=ctx.dataset_id, table="gtfs.stop_times", keys={"trip_id": trip_id})])
