"""validate_route: independent, deterministic check of a journey against the database.

Deliberately does NOT use the in-memory timetable or the router: every fact is
re-read from PostgreSQL, so a routing bug cannot verify itself.
"""
from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, Field

from railmind.tools.base import tool
from railmind.tools.context import RunContext
from railmind.tools.contracts import CheckResult, Disruption, Journey, Source, ToolResult, VerificationReport

_CALLS_SQL = """
SELECT st.stop_sequence, st.stop_id, COALESCE(s.parent_station, s.stop_id),
       st.arrival_sec, st.departure_sec, st.pickup_type, st.drop_off_type
  FROM gtfs.stop_times st
  JOIN gtfs.stops s ON s.dataset_id = st.dataset_id AND s.stop_id = st.stop_id
 WHERE st.dataset_id = %(ds)s AND st.trip_id = %(trip)s
 ORDER BY st.stop_sequence
"""
_RUNS_SQL = """
SELECT EXISTS (SELECT 1 FROM gtfs.trips t JOIN gtfs.service_day sd
                 ON sd.dataset_id = t.dataset_id AND sd.service_id = t.service_id
                WHERE t.dataset_id = %(ds)s AND t.trip_id = %(trip)s AND sd.service_date = %(d)s)
"""


class Hold(BaseModel):
    """HYPOTHETICAL: hold a trip at a station for some minutes (simulation only)."""
    trip_id: str
    station_id: str
    minutes: int = Field(ge=1, le=30)


def _shift_from(calls, station_id: str | None) -> int:
    if station_id is None:
        return calls[0][0]
    for seq, stop, st, *_ in calls:
        if station_id in (st, stop):
            return seq
    return 10 ** 9


def verify_journey(ctx: RunContext, journey: Journey, disruption: Disruption | None = None,
                   holds: list[Hold] = ()) -> VerificationReport:
    checks: list[CheckResult] = []
    add = lambda c, ok, detail="": checks.append(CheckResult(check=c, verdict="PASS" if ok else "FAIL",
                                                              detail=detail))
    if not journey.legs:
        return VerificationReport(verdict="FAIL", checks=[CheckResult(check="has_legs", verdict="FAIL")])
    add("endpoints", journey.legs[0].board_station_id == journey.origin_station_id
        and journey.legs[-1].alight_station_id == journey.destination_station_id,
        f"{journey.origin_station_id}->{journey.destination_station_id}")
    with ctx.connect() as conn:
        for n, leg in enumerate(journey.legs, 1):
            p = f"leg{n}:{leg.trip_id}"
            calls = conn.execute(_CALLS_SQL, {"ds": ctx.dataset_id, "trip": leg.trip_id}).fetchall()
            if not calls:
                add(f"{p}:trip_exists", False, "trip not in dataset")
                continue
            add(f"{p}:trip_exists", True)
            ok_date = leg.trip_service_date in (ctx.service_date, ctx.service_date - dt.timedelta(days=1))
            runs = conn.execute(_RUNS_SQL, {"ds": ctx.dataset_id, "trip": leg.trip_id,
                                            "d": leg.trip_service_date}).fetchone()[0]
            add(f"{p}:runs_on_service_date", ok_date and runs, f"{leg.trip_service_date}")
            by_seq = {c[0]: c for c in calls}
            b, a = by_seq.get(leg.board_seq), by_seq.get(leg.alight_seq)
            if b is None or a is None:
                add(f"{p}:calls_exist", False, "boarding/alighting sequence not in trip")
                continue
            add(f"{p}:stations_match", b[1] == leg.board_stop_id and a[1] == leg.alight_stop_id
                and b[2] == leg.board_station_id and a[2] == leg.alight_station_id)
            add(f"{p}:sequence_order", leg.board_seq < leg.alight_seq)
            add(f"{p}:boarding_allowed", b[5] != 1)
            add(f"{p}:alighting_allowed", a[6] != 1)

            base = -86400 if leg.trip_service_date < ctx.service_date else 0
            exp_dep, exp_arr = b[4] + base, a[3] + base
            if disruption is not None and disruption.trip_id == leg.trip_id:
                start = _shift_from(calls, disruption.from_station_id)
                if disruption.kind == "cancellation":
                    add(f"{p}:not_cancelled", leg.board_seq < start and leg.alight_seq <= start,
                        "leg uses the cancelled part of the trip" if not (leg.alight_seq <= start) else "")
                else:
                    d = disruption.delay_min * 60
                    exp_dep += d if leg.board_seq >= start else 0
                    exp_arr += d if leg.alight_seq > start else 0
            for h in holds:
                if h.trip_id == leg.trip_id:
                    start = _shift_from(calls, h.station_id)
                    exp_dep += h.minutes * 60 if leg.board_seq >= start else 0
                    exp_arr += h.minutes * 60 if leg.alight_seq > start else 0
            add(f"{p}:times_match_timetable", (leg.dep_sec, leg.arr_sec) == (exp_dep, exp_arr),
                f"leg {leg.dep_sec}/{leg.arr_sec} vs expected {exp_dep}/{exp_arr}")
            add(f"{p}:chronological", leg.dep_sec < leg.arr_sec)
    for n, (l1, l2) in enumerate(zip(journey.legs, journey.legs[1:]), 1):
        add(f"transfer{n}:same_station", l1.alight_station_id == l2.board_station_id)
        slack = l2.dep_sec - l1.arr_sec
        add(f"transfer{n}:min_transfer_time", slack >= ctx.min_transfer_sec,
            f"slack {slack / 60:.1f} min, required {ctx.min_transfer_sec / 60:.0f} min (assumption)")
    return VerificationReport.from_checks(checks)


@tool("validate_route")
def validate_route(ctx: RunContext, journey: Journey, disruption: Disruption | None = None,
                   holds: list[Hold] = ()) -> ToolResult:
    report = verify_journey(ctx, journey, disruption, list(holds))
    return ToolResult(tool="validate_route", status="OK", data=report.model_dump(),
                      sources=[Source(dataset_id=ctx.dataset_id, table="gtfs.stop_times", keys={"trip_id": l.trip_id})
                               for l in journey.legs],
                      assumptions=list(ctx.assumptions), data_class="derived")
