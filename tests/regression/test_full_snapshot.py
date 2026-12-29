"""Full-snapshot regression: the database must reproduce the Phase 1 audit evidence exactly."""
import ast
import csv
import datetime as dt
import json
import statistics

import psycopg
import pytest

from conftest import RAW_ZIP, RAW_ZIP_SHA256, query_file, scalar
from railmind.config import PROJECT_ROOT
from railmind.ingest.loader import ingest
from railmind.ingest.zip_reader import sha256_file

pytestmark = pytest.mark.regression

AUDIT = PROJECT_ROOT / "data" / "interim" / "audit"
STATIONS = {"Hannover Hbf": "23r3", "Lehrte": "csdf", "Peine": "e3z",
            "Braunschweig Hbf": "4wxw", "Wolfsburg Hbf": "bui6"}
REF_DAY = dt.date(2027, 1, 7)


@pytest.fixture(scope="module")
def full(migrated_db):
    if not RAW_ZIP.exists():
        pytest.skip("raw snapshot not present")
    assert sha256_file(RAW_ZIP) == RAW_ZIP_SHA256
    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("""TRUNCATE railmind.dataset_version, railmind.ingestion_run,
                                 railmind.active_dataset RESTART IDENTITY CASCADE""")
    r = ingest(RAW_ZIP, migrated_db)
    print(f"\nfull snapshot ingest: {r.duration_s} s")
    yield migrated_db, r
    assert sha256_file(RAW_ZIP) == RAW_ZIP_SHA256   # raw file unchanged


def test_ingest_time_within_target(full):
    assert full[1].duration_s <= 300


def test_row_counts(full):
    assert {k: full[1].row_counts[k] for k in
            ["agency", "stops", "routes", "trips", "stop_times", "calendar", "calendar_dates"]} == \
        {"agency": 203, "stops": 24175, "routes": 898, "trips": 87796, "stop_times": 1343932,
         "calendar": 3792, "calendar_dates": 11219}


def test_times_over_24h(full):
    db, r = full
    assert scalar(db, """SELECT count(*) FROM gtfs.stop_times WHERE dataset_id = %s
                           AND (arrival_sec >= 86400 OR departure_sec >= 86400)""", (r.dataset_id,)) == 67620
    assert scalar(db, "SELECT gtfs.format_gtfs_time(max(departure_sec)) FROM gtfs.stop_times WHERE dataset_id = %s",
                  (r.dataset_id,)) == "30:02:00"


def test_trips_per_service_day_matches_audit(full):
    db, r = full
    expected = json.loads((AUDIT / "audit_results.json").read_text(encoding="utf-8"))["trips_per_service_day"]
    with psycopg.connect(db) as conn:
        got = {d.strftime("%Y%m%d"): n for d, n in conn.execute(
            """SELECT sd.service_date, count(*) FROM gtfs.service_day sd
                 JOIN gtfs.trips t ON t.dataset_id = sd.dataset_id AND t.service_id = sd.service_id
                WHERE sd.dataset_id = %s GROUP BY sd.service_date""", (r.dataset_id,))}
    assert got == expected


def test_direct_od_matrix_matches_audit(full):
    db, r = full
    with open(AUDIT / "direct_od_matrix_refday.csv", encoding="utf-8") as fh:
        expected = {(row["from"], row["to"]): row for row in csv.DictReader(fh)}
    hm = lambda s: "%02d:%02d" % (s // 3600, s % 3600 // 60)
    sql = query_file("direct_journeys.sql")
    with psycopg.connect(db) as conn:
        for a in STATIONS:
            for b in STATIONS:
                if a == b:
                    continue
                rows = conn.execute(sql, {"dataset_id": r.dataset_id, "from_station": STATIONS[a],
                                          "to_station": STATIONS[b], "service_date": REF_DAY}).fetchall()
                if (a, b) not in expected:
                    assert rows == [], (a, b)
                    continue
                e = expected[(a, b)]
                rt = [float(x[9]) for x in rows]
                got = {"direct_trips": len({x[0] for x in rows}), "first_dep": hm(min(x[5] for x in rows)),
                       "last_dep": hm(max(x[5] for x in rows)), "lines": sorted({x[1] for x in rows}),
                       "min": min(rt), "median": statistics.median(rt), "max": max(rt)}
                want = {"direct_trips": int(e["direct_trips"]), "first_dep": e["first_dep"],
                        "last_dep": e["last_dep"], "lines": ast.literal_eval(e["lines"]),
                        "min": float(e["min"]), "median": float(e["median"]), "max": float(e["max"])}
                assert got == want, (a, b)


def test_example_connection_found(full):
    db, r = full
    with psycopg.connect(db) as conn:
        rows = conn.execute(query_file("connections_one_change.sql"), {
            "dataset_id": r.dataset_id, "from_station": "e3z", "to_station": "bui6", "service_date": REF_DAY,
            "min_transfer_sec": 300, "max_wait_sec": 3600}).fetchall()
    assert any(x[2] == "107le" and x[10] == "7apr" and x[11] == "08:13:00" for x in rows)


def test_quality_flags_match_audit(full):
    q = full[1].row_counts  # total flags
    db, r = full
    summary = scalar(db, "SELECT quality_summary FROM railmind.dataset_version WHERE dataset_id = %s",
                     (r.dataset_id,))
    assert summary["same_day_duplicate"]["rows"] == 25
    assert summary["next_day_duplicate"]["trips"] == 36
    assert summary["long_dwell"]["rows"] == 65
    assert summary["repeated_stop"]["rows"] == 3
    assert q["trip_quality_flag"] == sum(v["rows"] for v in summary.values())
