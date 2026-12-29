"""Ingestion integration tests against the local PostgreSQL test database.

Input is the real corridor fixture. Failure tests use *mutated copies* of it,
created here; the mutations are deliberate test inputs, not railway data.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
import time

import psycopg
import pytest

from conftest import make_zip, read_fixture, scalar
from railmind.ingest.gtfs_time import parse_gtfs_time
from railmind.ingest.loader import activate, ingest
from railmind.ingest.zip_reader import GtfsValidationError

pytestmark = pytest.mark.integration

# Phase 1 station resolution (docs/DATA_AUDIT.md section 6.1): parent -> number of child stops
PHASE1_STATIONS = {"23r3": 18, "csdf": 7, "e3z": 2, "4wxw": 12, "bui6": 5}


def fixture_counts() -> dict[str, int]:
    names = ["agency", "stops", "routes", "trips", "stop_times", "calendar", "calendar_dates",
             "feed_info", "attributions"]
    return {n: len(read_fixture(n + ".txt")[1]) for n in names}


def counts(url: str, ds: int) -> dict[str, int]:
    with psycopg.connect(url) as conn:
        return {t: conn.execute(f"SELECT count(*) FROM gtfs.{t} WHERE dataset_id = %s", (ds,)).fetchone()[0]
                for t in fixture_counts()}


def cli(url: str, *args: str, env_extra: dict | None = None) -> subprocess.Popen:
    env = {**os.environ, **(env_extra or {})}
    return subprocess.Popen([sys.executable, "-m", "railmind.ingest", "--database-url", url, *args],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def wait_for(predicate, timeout=30.0, interval=0.2):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(interval)
    return False


# --------------------------------------------------------------------------- happy path
def test_fixture_ingest_counts_and_metadata(db, fixture_zip):
    r = ingest(fixture_zip, db)
    assert r.outcome == "published"
    assert counts(db, r.dataset_id) == fixture_counts()
    with psycopg.connect(db) as conn:
        fv, lo, hi, sha = conn.execute(
            "SELECT feed_version, validity_start, validity_end, sha256 FROM railmind.dataset_version").fetchone()
        active = conn.execute("SELECT dataset_id FROM railmind.active_dataset").fetchone()[0]
        run = conn.execute("SELECT outcome, dataset_id, error FROM railmind.ingestion_run").fetchone()
    assert (fv, lo, hi) == ("latest-free-20261226", dt.date(2026, 12, 26), dt.date(2027, 1, 25))
    assert sha == r.sha256 and active == r.dataset_id
    assert run == ("published", r.dataset_id, None)


def test_station_platform_hierarchy_matches_phase1(db, fixture_zip):
    ds = ingest(fixture_zip, db).dataset_id
    with psycopg.connect(db) as conn:
        for parent, n_children in PHASE1_STATIONS.items():
            lt = conn.execute("SELECT location_type FROM gtfs.stops WHERE dataset_id=%s AND stop_id=%s",
                              (ds, parent)).fetchone()[0]
            n = conn.execute("SELECT count(*) FROM gtfs.stops WHERE dataset_id=%s AND parent_station=%s",
                             (ds, parent)).fetchone()[0]
            assert (lt, n) == (1, n_children), parent


def test_times_and_sequences_are_lossless(db, fixture_zip):
    """Every stop_time round-trips exactly, incl. times >= 24:00:00 and empty pickup/drop-off."""
    ds = ingest(fixture_zip, db).dataset_id
    header, rows = read_fixture("stop_times.txt")
    i = {c: header.index(c) for c in header}
    expected = {(r[i["trip_id"]], int(r[i["stop_sequence"]])):
                (r[i["stop_id"]], parse_gtfs_time(r[i["arrival_time"]]), parse_gtfs_time(r[i["departure_time"]]),
                 int(r[i["pickup_type"]] or 0), int(r[i["drop_off_type"]] or 0)) for r in rows}
    with psycopg.connect(db) as conn:
        got = {(t, s): rest for t, s, *rest in conn.execute(
            """SELECT trip_id, stop_sequence, stop_id, arrival_sec, departure_sec, pickup_type, drop_off_type
                 FROM gtfs.stop_times WHERE dataset_id = %s""", (ds,)).fetchall()}
    assert {k: tuple(v) for k, v in got.items()} == expected
    assert max(v[2] for v in expected.values()) >= 86400   # fixture really contains > 24:00 times


def test_service_day_expansion_matches_independent_computation(db, fixture_zip):
    ds = ingest(fixture_zip, db).dataset_id
    ch, crows = read_fixture("calendar.txt")
    dh, drows = read_fixture("calendar_dates.txt")
    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    expected = set()
    for r in crows:
        c = dict(zip(ch, r))
        d = dt.datetime.strptime(c["start_date"], "%Y%m%d").date()
        end = dt.datetime.strptime(c["end_date"], "%Y%m%d").date()
        while d <= end:
            if c[days[d.weekday()]] == "1":
                expected.add((d, c["service_id"]))
            d += dt.timedelta(days=1)
    for r in drows:
        x = dict(zip(dh, r))
        key = (dt.datetime.strptime(x["date"], "%Y%m%d").date(), x["service_id"])
        (expected.add if x["exception_type"] == "1" else expected.discard)(key)
    with psycopg.connect(db) as conn:
        got = set(conn.execute("SELECT service_date, service_id FROM gtfs.service_day WHERE dataset_id=%s",
                               (ds,)).fetchall())
    assert got == expected


# --------------------------------------------------------------------------- idempotency
def test_reingest_same_zip_is_noop(db, fixture_zip):
    first = ingest(fixture_zip, db)
    before = counts(db, first.dataset_id)
    second = ingest(fixture_zip, db)
    assert second.outcome == "already_ingested" and second.dataset_id == first.dataset_id
    assert scalar(db, "SELECT count(*) FROM railmind.dataset_version") == 1
    assert counts(db, first.dataset_id) == before
    with psycopg.connect(db) as conn:
        outcomes = [r[0] for r in conn.execute("SELECT outcome FROM railmind.ingestion_run ORDER BY run_id")]
    assert outcomes == ["published", "already_ingested"]


def test_concurrent_duplicate_ingestion_yields_one_version(db, fixture_zip):
    # A holds the ingestion lock (paused after loading, before commit); B must wait, then no-op.
    a = cli(db, "ingest", str(fixture_zip), env_extra={"RAILMIND_FAULT_PAUSE": "after_load:4"})
    assert wait_for(lambda: scalar(db, "SELECT count(*) FROM railmind.ingestion_run") == 1)
    b = cli(db, "ingest", str(fixture_zip))
    waiting = wait_for(lambda: scalar(
        db, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted") == 1, timeout=10)
    out_a, out_b = a.communicate(timeout=120), b.communicate(timeout=120)
    assert waiting, "second ingestion never waited on the advisory lock"
    assert (a.returncode, b.returncode) == (0, 0), (out_a, out_b)
    assert scalar(db, "SELECT count(*) FROM railmind.dataset_version") == 1
    with psycopg.connect(db) as conn:
        outcomes = sorted(r[0] for r in conn.execute("SELECT outcome FROM railmind.ingestion_run"))
    assert outcomes == ["already_ingested", "published"]


# --------------------------------------------------------------------------- failures roll back
def _mutate(file: str, fn):
    header, rows = read_fixture(file)
    return {file: (header, fn(header, [list(r) for r in rows]))}


def _set_first(col: str, value: str):
    def fn(header, rows):
        rows[0][header.index(col)] = value
        return rows
    return fn


def _set_second_stop_time(value: str):
    """Second call of the first trip gets an earlier time than the first call's departure."""
    def fn(header, rows):
        assert rows[0][header.index("trip_id")] == rows[1][header.index("trip_id")]
        rows[1][header.index("arrival_time")] = rows[1][header.index("departure_time")] = value
        return rows
    return fn


FAILURES = {
    "unknown_stop_id": (_mutate("stop_times.txt", _set_first("stop_id", "zzzz")), (), "ForeignKeyViolation"),
    "bad_time": (_mutate("stop_times.txt", _set_first("departure_time", "25:61:00")), (), "invalid GTFS time"),
    "impossible_date": (_mutate("calendar.txt", _set_first("start_date", "20261340")), (), "DatetimeFieldOverflow|date"),
    "duplicate_trip_id": (_mutate("trips.txt", lambda h, r: r + [r[0]]), (), "UniqueViolation"),
    "arrival_after_departure": (_mutate("stop_times.txt", _set_first("arrival_time", "23:59:00")), (),
                                "CheckViolation"),
    "time_goes_backwards": (_mutate("stop_times.txt", _set_second_stop_time("00:00:01")), (), "time_decreases"),
    "missing_stops_file": ({}, ("stops.txt",), "missing required file"),
}


@pytest.mark.parametrize("case", FAILURES)
def test_failed_ingest_leaves_previous_version_untouched(db, fixture_zip, tmp_path, case):
    good = ingest(fixture_zip, db)
    before = counts(db, good.dataset_id)
    files, drop, err = FAILURES[case]
    bad_zip = make_zip(tmp_path / f"{case}.zip", files, drop=drop)

    with pytest.raises((psycopg.Error, GtfsValidationError, RuntimeError)):
        ingest(bad_zip, db)

    assert scalar(db, "SELECT count(*) FROM railmind.dataset_version") == 1
    assert scalar(db, "SELECT dataset_id FROM railmind.active_dataset") == good.dataset_id
    assert counts(db, good.dataset_id) == before
    assert scalar(db, "SELECT count(*) FROM gtfs.stop_times") == before["stop_times"]   # 0 partial rows
    with psycopg.connect(db) as conn:
        outcome, error = conn.execute(
            "SELECT outcome, error FROM railmind.ingestion_run ORDER BY run_id DESC LIMIT 1").fetchone()
    assert outcome == "failed"
    assert re.search(err, error), error


def test_killed_process_leaves_no_partial_rows(db, fixture_zip):
    proc = cli(db, "ingest", str(fixture_zip), env_extra={"RAILMIND_FAULT_PAUSE": "after_copy:60"})
    # wait until the loader sits inside its open transaction (dataset_version row inserted, data staged)
    assert wait_for(lambda: scalar(db, """SELECT count(*) FROM pg_stat_activity
                                           WHERE datname = current_database() AND state = 'idle in transaction'""") == 1)
    proc.kill()
    proc.wait(timeout=30)
    # the server notices the dropped connection and rolls back
    assert wait_for(lambda: scalar(db, """SELECT count(*) FROM pg_stat_activity
                                           WHERE datname = current_database() AND state = 'idle in transaction'""") == 0)
    assert scalar(db, "SELECT count(*) FROM railmind.dataset_version") == 0
    assert scalar(db, "SELECT count(*) FROM gtfs.stop_times") == 0
    assert scalar(db, "SELECT outcome FROM railmind.ingestion_run") == "running"   # process could not log

    # a later run marks the orphaned run as failed (stale) and can take the lock and publish
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("UPDATE railmind.ingestion_run SET started_at = now() - interval '2 hours'")
    assert ingest(fixture_zip, db).outcome == "published"
    with psycopg.connect(db) as conn:
        rows = conn.execute("SELECT outcome, error FROM railmind.ingestion_run ORDER BY run_id").fetchall()
    assert rows[0][0] == "failed" and rows[0][1].startswith("stale")
    assert rows[1] == ("published", None)


# --------------------------------------------------------------------------- versions + activation
def test_two_versions_are_kept_and_activation_switches(db, fixture_zip, tmp_path):
    v1 = ingest(fixture_zip, db).dataset_id
    # version 2: the same real fixture without trip 15n2w (RE70 Bielefeld -> Braunschweig, 07:55 at Hannover)
    drop = lambda h, rows: [r for r in rows if r[h.index("trip_id")] != "15n2w"]
    v2_zip = make_zip(tmp_path / "v2.zip", {**_mutate("trips.txt", drop), **_mutate("stop_times.txt", drop)})
    v2 = ingest(v2_zip, db).dataset_id
    assert v2 != v1

    def n_trips(ds):
        return scalar(db, "SELECT count(*) FROM gtfs.trips WHERE dataset_id = %s", (ds,))

    assert (n_trips(v1), n_trips(v2)) == (1664, 1663)
    assert scalar(db, "SELECT dataset_id FROM railmind.active_dataset") == v2

    activate(db, v1)
    assert scalar(db, "SELECT dataset_id FROM railmind.active_dataset") == v1
    with pytest.raises(ValueError):
        activate(db, 999)
    assert scalar(db, "SELECT dataset_id FROM railmind.active_dataset") == v1

    # warning: same feed_version, different content
    with psycopg.connect(db) as conn:
        notes = conn.execute("SELECT notes FROM railmind.ingestion_run WHERE dataset_id = %s", (v2,)).fetchone()[0]
    assert any("already ingested with different content" in w for w in notes["warnings"])


def test_dataset_deletion_cascades(db, fixture_zip):
    ds = ingest(fixture_zip, db).dataset_id
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("DELETE FROM railmind.active_dataset")
        conn.execute("DELETE FROM railmind.dataset_version WHERE dataset_id = %s", (ds,))
    assert all(v == 0 for v in counts(db, ds).values())
