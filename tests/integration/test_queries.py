"""Example queries on the real corridor fixture; expected values come from Phase 1."""
import datetime as dt

import psycopg
import pytest
from psycopg.rows import dict_row

from conftest import query_file
from railmind.ingest.loader import ingest

pytestmark = pytest.mark.integration


@pytest.fixture
def ds(db, fixture_zip):
    return ingest(fixture_zip, db).dataset_id


def run(db, name, **params):
    with psycopg.connect(db, row_factory=dict_row) as conn:
        return conn.execute(query_file(name), params).fetchall()


def test_station_departures_hannover(db, ds):
    rows = run(db, "station_departures.sql", dataset_id=ds, station_id="23r3", day=dt.date(2027, 1, 7))
    assert rows
    times = [r["departure_local"] for r in rows]
    assert times == sorted(times)
    assert all(dt.datetime(2027, 1, 7) <= t < dt.datetime(2027, 1, 8) for t in times)
    # Phase 1 sample: RE70 trip 15n2w departs Hannover Hbf 07:55 from child stop 8jb9 towards Braunschweig Hbf
    r = next(r for r in rows if r["trip_id"] == "15n2w")
    assert (r["departure_local"], r["line"], r["platform_stop_id"], r["destination"]) == \
        (dt.datetime(2027, 1, 7, 7, 55), "RE70", "8jb9", "Braunschweig Hbf")
    # after-midnight departures of the previous service day are on this calendar day's board
    late = [r for r in rows if r["service_date"] == dt.date(2027, 1, 6)]
    assert late and all(r["gtfs_departure_time"] >= "24:00:00" for r in late)


def test_direct_journeys_hannover_braunschweig(db, ds):
    rows = run(db, "direct_journeys.sql", dataset_id=ds, from_station="23r3", to_station="4wxw",
               service_date=dt.date(2027, 1, 7))
    rt = sorted(float(r["runtime_min"]) for r in rows)
    # Phase 1 OD matrix: 21 trips, RE60/RE70, runtime 51 / 52 / 53 min
    assert len({r["trip_id"] for r in rows}) == 21
    assert {r["line"] for r in rows} == {"RE60", "RE70"}
    assert (rt[0], rt[len(rt) // 2], rt[-1]) == (51.0, 52.0, 53.0)


def test_no_direct_peine_wolfsburg(db, ds):
    assert run(db, "direct_journeys.sql", dataset_id=ds, from_station="e3z", to_station="bui6",
               service_date=dt.date(2027, 1, 7)) == []


def test_connections_peine_wolfsburg(db, ds):
    rows = run(db, "connections_one_change.sql", dataset_id=ds, from_station="e3z", to_station="bui6",
               service_date=dt.date(2027, 1, 7), min_transfer_sec=300, max_wait_sec=3600)
    # Phase 1 example: RE60 107le 07:23 -> Braunschweig Hbf 07:47 / 07:54 -> RE50 7apr arr 08:13
    hit = [r for r in rows if r["trip_1"] == "107le" and r["trip_2"] == "7apr"]
    assert len(hit) == 1
    h = hit[0]
    assert (h["departure"], h["via_station_id"], h["arrive_via"], h["depart_via"], h["arrival"]) == \
        ("07:23:00", "4wxw", "07:47:00", "07:54:00", "08:13:00")
    assert all(float(r["transfer_min"]) >= 5 for r in rows)
