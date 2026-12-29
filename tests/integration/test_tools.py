"""Deterministic tools on the real corridor fixture (expected values: Phase 1 audit / raw timetable)."""
import datetime as dt

import psycopg
import pytest

from conftest import make_zip, query_file
from railmind.ingest.loader import ingest
from railmind.tools import csa
from railmind.tools.context import InvalidServiceDate, RunContext, ro_connect
from railmind.tools.contracts import Disruption, Journey
from railmind.tools.disruption import find_affected_connections
from railmind.tools.routing import find_alternative_routes
from railmind.tools.schedule import find_departures, get_train_schedule
from railmind.tools.simulation import simulate_strategy
from railmind.tools.stations import resolve_station
from railmind.tools.timetable import _load, load_timetable
from railmind.tools.validation import Hold, validate_route, verify_journey

pytestmark = pytest.mark.integration
D = dt.date(2027, 1, 7)
PILOTS = ["23r3", "csdf", "e3z", "4wxw", "bui6"]
DELAY30 = Disruption(kind="delay", trip_id="107le", from_station_id="e3z", delay_min=30)
DELAY5 = Disruption(kind="delay", trip_id="107le", from_station_id="e3z", delay_min=5)
CANCEL = Disruption(kind="cancellation", trip_id="107le", from_station_id="e3z")


@pytest.fixture(scope="module")
def url(migrated_db, tmp_path_factory):
    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("TRUNCATE railmind.dataset_version, railmind.ingestion_run, railmind.active_dataset "
                     "RESTART IDENTITY CASCADE")
    _load.cache_clear()
    ingest(make_zip(tmp_path_factory.mktemp("z") / "c.zip"), migrated_db)
    yield migrated_db
    _load.cache_clear()


@pytest.fixture(scope="module")
def ctx(url):
    return RunContext.create(url, D)


def legs(j: Journey):
    return [(l.trip_id, l.board_station_id, l.alight_station_id) for l in j.legs]


# ---------------------------------------------------------------- context / safety
def test_service_date_outside_validity(url):
    with pytest.raises(InvalidServiceDate, match="2026-12-26"):
        RunContext.create(url, dt.date(2027, 3, 1))


def test_tool_sessions_are_read_only(url):
    with ro_connect(url) as conn, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        conn.execute("DELETE FROM gtfs.stop_times")


# ---------------------------------------------------------------- stations / schedule
def test_resolve_station(ctx):
    assert resolve_station(ctx, "Peine").data["station"]["station_id"] == "e3z"
    r = resolve_station(ctx, "Braunschweig Hauptbahnhof")
    assert r.status == "OK" and r.data["station"]["station_id"] == "4wxw"
    assert resolve_station(ctx, "Xyzzyville").status == "NOT_FOUND"


def test_find_departures_peine(ctx):
    r = find_departures(ctx, "e3z", "07:15", "07:30")
    assert r.status == "OK"
    assert [(d["trip_id"], d["line"], d["departure"]) for d in r.data["departures"]] == [("107le", "RE60", "07:23:00")]


def test_get_train_schedule(ctx):
    r = get_train_schedule(ctx, "107le")
    calls = {c["station_id"]: c for c in r.data["calls"]}
    assert r.status == "OK" and r.data["line"] == "RE60"
    assert calls["e3z"]["departure"] == "07:23:00" and calls["4wxw"]["arrival"] == "07:47:00"
    seqs = [c["seq"] for c in r.data["calls"]]
    assert seqs == sorted(seqs)
    assert get_train_schedule(ctx, "no_such_trip").status == "NOT_FOUND"


# ---------------------------------------------------------------- routing correctness
def test_csa_direct_equals_sql_direct_journeys_for_all_pilot_pairs(ctx, url):
    """0-transfer CSA must reproduce db/queries/direct_journeys.sql for all 20 OD pairs."""
    tt = load_timetable(ctx)
    sql = query_file("direct_journeys.sql")
    checked = 0
    with psycopg.connect(url) as conn:
        for o in PILOTS:
            for d in PILOTS:
                if o == d:
                    continue
                rows = conn.execute(sql, {"dataset_id": ctx.dataset_id, "from_station": o, "to_station": d,
                                          "service_date": D}).fetchall()
                deps = sorted({r[5] for r in rows if r[5] >= 4 * 3600})   # skip early-morning D-1 overlap
                for t in deps:
                    expected = min(r[6] for r in rows if r[5] >= t)
                    js = csa.earliest_arrival(tt, o, d, t, max_transfers=0, min_transfer_sec=180)
                    assert js and js[0].arr_sec == expected, (o, d, t)
                    checked += 1
                if not rows:
                    assert csa.earliest_arrival(tt, o, d, 0, max_transfers=0) == [], (o, d)
    assert checked > 200


def test_phase1_connection_peine_wolfsburg(ctx):
    js = csa.earliest_arrival(load_timetable(ctx), "e3z", "bui6", 7 * 3600 + 23 * 60, min_transfer_sec=180)
    best = min(js, key=lambda j: j.arr_sec)
    assert legs(best) == [("107le", "e3z", "4wxw"), ("7apr", "4wxw", "bui6")]
    assert best.arr_sec == 8 * 3600 + 13 * 60


def test_find_alternative_routes_under_30_min_delay(ctx):
    r = find_alternative_routes(ctx, "e3z", "bui6", "07:23", disruption=DELAY30)
    assert r.status == "OK" and r.data_class == "simulated"
    first = Journey(**r.data["_journeys"][0])
    assert legs(first) == [("iek0", "e3z", "csdf"), ("q5qv", "csdf", "bui6")]
    assert (first.dep_sec, first.arr_sec) == (7 * 3600 + 38 * 60, 8 * 3600 + 43 * 60)
    assert all(verify_journey(ctx, Journey(**j), DELAY30).verdict == "PASS" for j in r.data["_journeys"])


def test_routing_invalid_input(ctx):
    assert find_alternative_routes(ctx, "e3z", "e3z", "07:00").status == "INVALID_INPUT"
    assert find_alternative_routes(ctx, "e3z", "bui6", "7 o'clock").status == "INVALID_INPUT"


def test_no_route_after_last_service(ctx):
    r = find_alternative_routes(ctx, "e3z", "bui6", "29:00")
    assert r.status == "NO_RESULT" and r.data is None


def test_overnight_trip_from_previous_service_day(ctx, url):
    with psycopg.connect(url) as conn:
        row = conn.execute("""
            SELECT st.trip_id, s.parent_station, st.departure_sec FROM gtfs.stop_times st
              JOIN gtfs.stops s USING (dataset_id, stop_id)
              JOIN gtfs.trips t USING (dataset_id, trip_id)
              JOIN gtfs.service_day sd ON sd.dataset_id = t.dataset_id AND sd.service_id = t.service_id
             WHERE st.dataset_id = %s AND sd.service_date = %s AND st.departure_sec >= 86400
               AND s.parent_station = ANY(%s) AND st.pickup_type <> 1
               AND st.stop_sequence < (SELECT max(stop_sequence) FROM gtfs.stop_times x
                                        WHERE x.dataset_id = st.dataset_id AND x.trip_id = st.trip_id)
             ORDER BY st.departure_sec LIMIT 1""", (ctx.dataset_id, D - dt.timedelta(days=1), PILOTS)).fetchone()
    assert row, "fixture has no after-midnight departure at a pilot station"
    trip, station, dep = row
    tt = load_timetable(ctx)
    run = tt.trips[f"{trip}@{D - dt.timedelta(days=1)}"]           # the D-1 run, shifted onto D's timeline
    i = next(i for i, c in enumerate(run.calls) if c.station_id == station and c.dep == dep - 86400)
    j = csa.leg_between(tt, run.key, i, len(run.calls) - 1)
    assert j.trip_service_date == D - dt.timedelta(days=1) and 0 <= j.dep_sec < 6 * 3600
    journey = Journey(origin_station_id=station, destination_station_id=j.alight_station_id, legs=[j])
    assert verify_journey(ctx, journey).verdict == "PASS"
    bad = Journey(**{**journey.model_dump(), "legs": [{**j.model_dump(), "dep_sec": dep}]})   # unshifted time
    assert verify_journey(ctx, bad).verdict == "FAIL"


# ---------------------------------------------------------------- affected connections
def test_affected_connections_delay_30(ctx):
    r = find_affected_connections(ctx, DELAY30)
    m = {x["connecting_trip_id"]: x for x in r.data["missed_connections"]}
    assert r.status == "OK" and "7apr" in m
    assert (m["7apr"]["feeder_arrival_planned"], m["7apr"]["feeder_arrival_new"],
            m["7apr"]["connecting_departure"], m["7apr"]["hold_needed_min"]) == \
        ("07:47:00", "08:17:00", "07:54:00", 26)


def test_affected_connections_delay_5_needs_1_min_hold(ctx):
    m = {x["connecting_trip_id"]: x for x in find_affected_connections(ctx, DELAY5).data["missed_connections"]}
    assert m["7apr"]["new_slack_min"] == 2.0 and m["7apr"]["hold_needed_min"] == 1


def test_affected_connections_unknown_trip(ctx):
    r = find_affected_connections(ctx, Disruption(kind="delay", trip_id="nope", delay_min=5))
    assert r.status == "INVALID_INPUT"


# ---------------------------------------------------------------- verification catches bad routes
@pytest.fixture(scope="module")
def good(ctx):
    js = csa.earliest_arrival(load_timetable(ctx), "e3z", "bui6", 7 * 3600 + 23 * 60, min_transfer_sec=180)
    return min(js, key=lambda j: j.arr_sec)


def mutate(j: Journey, n: int, **kw) -> Journey:
    data = j.model_dump()
    data["legs"][n].update(kw)
    return Journey(**data)


def test_validate_route_pass(ctx, good):
    r = validate_route(ctx, good)
    assert r.status == "OK" and r.data["verdict"] == "PASS"


@pytest.mark.parametrize("name, change, failing", [
    ("short transfer", dict(n=1, dep_sec=8 * 3600 - 13 * 60 + 60), "min_transfer_time"),
    ("fake times", dict(n=0, arr_sec=7 * 3600 + 40 * 60), "times_match_timetable"),
    ("unknown trip", dict(n=1, trip_id="ghost"), "trip_exists"),
    ("wrong date", dict(n=0, trip_service_date=dt.date(2027, 1, 3)), "runs_on_service_date"),
    ("wrong platform", dict(n=0, board_stop_id="xxxx"), "stations_match"),
    ("reversed", dict(n=0, board_seq=999), "calls_exist"),
])
def test_validate_route_detects_invalid(ctx, good, name, change, failing):
    n = change.pop("n")
    rep = verify_journey(ctx, mutate(good, n, **change))
    assert rep.verdict == "FAIL", name
    assert any(c.verdict == "FAIL" and failing in c.check for c in rep.checks), (name, rep)


def test_validate_route_rejects_planned_route_under_disruption(ctx, good):
    # the undisrupted route is not feasible if 107le is cancelled or 30 min late
    assert verify_journey(ctx, good, CANCEL).verdict == "FAIL"
    assert verify_journey(ctx, good, DELAY30).verdict == "FAIL"


# ---------------------------------------------------------------- simulation
def _strip(data):
    return {s: {k: v for k, v in r.items() if k != "_journeys"} for s, r in data["strategies"].items()}


def test_simulation_delay_5(ctx):
    r = simulate_strategy(ctx, DELAY5, origin_station_id="e3z", destination_station_id="bui6")
    assert r.status == "OK" and r.data_class == "simulated"
    s = r.data["strategies"]
    assert {h["trip_id"]: h["minutes"] for h in s["C"]["holds"]}["7apr"] == 1
    od = {g["group_id"]: g for g in s["C"]["groups"]}["OD"]
    assert (od["planned_arrival"], od["actual_arrival"]) == ("08:13:00", "08:14:00")
    assert {g["group_id"]: g for g in s["B"]["groups"]}["OD"]["actual_arrival"] == "08:43:00"
    for strat in s.values():                    # every simulated itinerary passes independent verification
        holds = [Hold(trip_id=h["trip_id"], station_id=h["station_id"], minutes=h["minutes"])
                 for h in strat.get("holds", [])]
        for j in strat["_journeys"].values():
            assert verify_journey(ctx, Journey(**j), DELAY5, holds).verdict == "PASS"


def test_simulation_is_deterministic(ctx):
    a = simulate_strategy(ctx, DELAY30, origin_station_id="e3z", destination_station_id="bui6")
    b = simulate_strategy(ctx, DELAY30, origin_station_id="e3z", destination_station_id="bui6")
    assert _strip(a.data) == _strip(b.data)
    assert a.data["strategies"]["A"]["improvement_vs_A_passenger_hours"] == 0.0


def test_simulation_cancellation_hold_not_applicable(ctx):
    r = simulate_strategy(ctx, CANCEL)
    assert r.data["strategies"]["C"]["applicable"] is False
    assert r.data["strategies"]["B"]["total_passenger_hours"] <= r.data["strategies"]["A"]["total_passenger_hours"]


def test_simulation_invalid_strategy(ctx):
    assert simulate_strategy(ctx, DELAY5, strategies=["Z"]).status == "INVALID_INPUT"


# ---------------------------------------------------------------- pinning (runs last: changes the active dataset)
def test_dataset_pinned_per_request(url, ctx, tmp_path):
    v2 = ingest(make_zip(tmp_path / "v2.zip", raw_members={"notes.txt": b"second version"}), url)
    assert v2.dataset_id != ctx.dataset_id
    assert RunContext.create(url, D).dataset_id == v2.dataset_id
    r = find_departures(ctx, "e3z", "07:15", "07:30")
    assert {s.dataset_id for s in r.sources} == {ctx.dataset_id}


# ---------------------------------------------------------------- BUG-008: semantic station-id validation
def test_hallucinated_station_id_is_unknown_station_not_no_route(ctx):
    r = find_alternative_routes(ctx, "e3z", "some_id_wolf", "07:53", DELAY30)   # live req_8502fa66
    assert r.status == "UNKNOWN_STATION"
    assert "destination_station_id='some_id_wolf'" in r.message and "resolve_station" in r.message
    assert r.data is None and r.sources == []


def test_valid_station_ids_still_route(ctx):
    r = find_alternative_routes(ctx, "e3z", "bui6", "07:53", DELAY30)
    assert r.status == "OK" and r.data["journeys"]


def test_platform_stop_id_points_to_its_station(ctx):
    with ctx.connect() as conn:
        plat = conn.execute("SELECT stop_id FROM gtfs.stops WHERE dataset_id=%s AND parent_station='bui6' LIMIT 1",
                            (ctx.dataset_id,)).fetchone()[0]
    r = find_alternative_routes(ctx, "e3z", plat, "07:53")
    assert r.status == "UNKNOWN_STATION" and "use station_id 'bui6'" in r.message


def test_legitimate_no_route_keeps_no_result(ctx):
    r = find_alternative_routes(ctx, "e3z", "bui6", "29:00")
    assert r.status == "NO_RESULT" and "valid stations" in r.message


@pytest.mark.parametrize("kwargs", [dict(station_id="bogus"),
                                    dict(station_id="e3z", towards_station_id="bogus")])
def test_find_departures_rejects_unknown_station(ctx, kwargs):
    r = find_departures(ctx, time_from="07:20", time_to="07:30", **kwargs)
    assert r.status == "UNKNOWN_STATION" and "bogus" in r.message


def test_simulate_strategy_rejects_unknown_od_station(ctx):
    r = simulate_strategy(ctx, DELAY30, origin_station_id="e3z", destination_station_id="bogus")
    assert r.status == "UNKNOWN_STATION" and "destination_station_id='bogus'" in r.message
