"""CSA and timetable overlays on small hand-built timetables (test inputs, not railway data)."""
import datetime as dt

import pytest

from railmind.tools import csa
from railmind.tools.timetable import Call, Timetable, TripRun

D = dt.date(2027, 1, 7)
H = 3600
M = 60


def run(trip, calls, line="X", date=D):
    """calls: (station, arr, dep[, pickup_ok, dropoff_ok])"""
    cs = []
    for n, c in enumerate(calls):
        st, arr, dep, *flags = c
        pu, do = flags if flags else (True, True)
        cs.append(Call(n + 1, f"{st}_p", st, st.upper(), arr, dep, pu, do, True))
    return TripRun(trip, date, line, tuple(cs))


def tt(*runs):
    return Timetable(1, D, {r.key: r for r in runs})


def ea(t, o, d, t0, **kw):
    kw.setdefault("min_transfer_sec", 3 * M)
    return csa.earliest_arrival(t, o, d, t0, **kw)


def test_direct_trip():
    t = tt(run("t1", [("a", 8 * H, 8 * H), ("b", 8 * H + 20 * M, 8 * H + 21 * M), ("c", 9 * H, 9 * H)]))
    js = ea(t, "a", "c", 7 * H)
    assert len(js) == 1 and js[0].arr_sec == 9 * H and js[0].transfers == 0
    assert js[0].legs[0].intermediate_stations == ["B"]


def test_departure_before_t0_not_used():
    t = tt(run("t1", [("a", 8 * H, 8 * H), ("c", 9 * H, 9 * H)]))
    assert ea(t, "a", "c", 8 * H + 1) == []


@pytest.mark.parametrize("slack_min, feasible", [(2, False), (3, True), (4, True)])
def test_min_transfer_time(slack_min, feasible):
    t = tt(run("t1", [("a", 8 * H, 8 * H), ("b", 8 * H + 30 * M, 8 * H + 30 * M)]),
           run("t2", [("b", 8 * H + (30 + slack_min) * M, 8 * H + (30 + slack_min) * M), ("c", 9 * H, 9 * H)]))
    js = ea(t, "a", "c", 7 * H)
    assert bool(js) is feasible
    if feasible:
        assert [l.trip_id for l in js[0].legs] == ["t1", "t2"]


def test_staying_on_same_trip_needs_no_transfer_time():
    t = tt(run("t1", [("a", 8 * H, 8 * H), ("b", 8 * H + 30 * M, 8 * H + 31 * M), ("c", 9 * H, 9 * H)]))
    js = ea(t, "a", "c", 7 * H, min_transfer_sec=10 * M)
    assert js and js[0].transfers == 0


def test_pickup_and_dropoff_restrictions():
    no_pickup = tt(run("t1", [("a", 8 * H, 8 * H, False, True), ("c", 9 * H, 9 * H)]))
    assert ea(no_pickup, "a", "c", 7 * H) == []
    no_dropoff = tt(run("t1", [("a", 8 * H, 8 * H), ("c", 9 * H, 9 * H, True, False)]))
    assert ea(no_dropoff, "a", "c", 7 * H) == []


def test_transfer_bound_and_pareto():
    legs3 = [run("t1", [("a", 8 * H, 8 * H), ("b", 8 * H + 10 * M, 8 * H + 10 * M)]),
             run("t2", [("b", 8 * H + 15 * M, 8 * H + 15 * M), ("c", 8 * H + 25 * M, 8 * H + 25 * M)]),
             run("t3", [("c", 8 * H + 30 * M, 8 * H + 30 * M), ("d", 8 * H + 40 * M, 8 * H + 40 * M)])]
    slow_direct = run("t4", [("a", 8 * H, 8 * H), ("d", 10 * H, 10 * H)])
    t = tt(*legs3, slow_direct)
    assert [j.transfers for j in ea(t, "a", "d", 7 * H, max_transfers=0)] == [0]
    js = ea(t, "a", "d", 7 * H, max_transfers=2)
    assert [(j.transfers, j.arr_sec) for j in js] == [(0, 10 * H), (2, 8 * H + 40 * M)]
    assert [j.transfers for j in ea(t, "a", "d", 7 * H, max_transfers=1)] == [0]


def test_overnight_previous_day_run():
    # trip of D-1 running 23:50 -> 24:20 is shifted by -86400 onto D's timeline
    prev = run("n1", [("a", -10 * M, -10 * M), ("b", 20 * M, 20 * M)], date=D - dt.timedelta(days=1))
    t = tt(prev)
    js = ea(t, "a", "b", -H)
    assert js and js[0].legs[0].trip_service_date == D - dt.timedelta(days=1) and js[0].arr_sec == 20 * M
    assert t.run_of("n1") is prev


def test_alternatives_distinct_and_sorted():
    t = tt(*(run(f"t{k}", [("a", (8 + k) * H, (8 + k) * H), ("b", (8 + k) * H + 30 * M, (8 + k) * H + 30 * M)])
             for k in range(4)))
    js = csa.alternatives(t, "a", "b", 7 * H, max_results=3)
    assert [j.legs[0].trip_id for j in js] == ["t0", "t1", "t2"]


def test_delay_overlay_shifts_from_station_and_keeps_cache_untouched():
    base = tt(run("t1", [("a", 8 * H, 8 * H), ("b", 8 * H + 30 * M, 8 * H + 31 * M), ("c", 9 * H, 9 * H)]))
    d = base.with_delay("t1", "b", 10)
    c = d.run_of("t1").calls
    assert (c[0].dep, c[1].arr, c[1].dep, c[2].arr) == (8 * H, 8 * H + 30 * M, 8 * H + 41 * M, 9 * H + 10 * M)
    assert base.run_of("t1").calls[2].arr == 9 * H
    assert d.overlays and not base.overlays


def test_cancellation_overlay():
    base = tt(run("t1", [("a", 8 * H, 8 * H), ("b", 8 * H + 30 * M, 8 * H + 31 * M), ("c", 9 * H, 9 * H)]))
    part = base.with_cancellation("t1", "b")
    assert [c.station_id for c in part.run_of("t1").calls] == ["a", "b"]
    assert ea(part, "a", "c", 7 * H) == [] and ea(part, "a", "b", 7 * H)
    assert base.with_cancellation("t1", None).run_of("t1") is None
    with pytest.raises(KeyError):
        base.with_delay("t1", "zz", 5)
