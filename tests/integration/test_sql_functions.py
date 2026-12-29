"""Pure SQL function tests (no GTFS data needed)."""
import psycopg
import pytest

from railmind.ingest.gtfs_time import parse_gtfs_time

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("text", ["08:27:00", "8:27:00", "24:00:00", "24:02:00", "30:02:00", "00:00:00"])
def test_sql_parse_matches_python(migrated_db, text):
    with psycopg.connect(migrated_db) as conn:
        sec, back = conn.execute("SELECT gtfs.parse_gtfs_time(%s), gtfs.format_gtfs_time(gtfs.parse_gtfs_time(%s))",
                                 (text, text)).fetchone()
    assert sec == parse_gtfs_time(text)
    assert parse_gtfs_time(back) == sec


@pytest.mark.parametrize("bad", ["25:61:00", "8:27", "", "08:27:60", "x"])
def test_sql_parse_rejects(migrated_db, bad):
    with psycopg.connect(migrated_db) as conn, pytest.raises(psycopg.errors.InvalidDatetimeFormat):
        conn.execute("SELECT gtfs.parse_gtfs_time(%s)", (bad,))


@pytest.mark.parametrize("bad", ["20261340", "2026-12-26", "2026122"])
def test_sql_parse_date_rejects(migrated_db, bad):
    with psycopg.connect(migrated_db) as conn, pytest.raises(psycopg.errors.DataError):
        conn.execute("SELECT gtfs.parse_gtfs_date(%s)", (bad,))


@pytest.mark.parametrize("service_date, sec, expected_utc", [
    ("2027-01-07", 7 * 3600 + 55 * 60, "2027-01-07 06:55:00+00"),   # 07:55 CET
    ("2027-01-07", 86520, "2027-01-07 23:02:00+00"),                 # 24:02 -> 00:02 CET next day
    ("2027-01-07", 108120, "2027-01-08 05:02:00+00"),                # 30:02 -> 06:02 CET next day
    # GTFS "noon minus 12h" rule on DST change days (Europe/Berlin):
    ("2027-03-28", 12 * 3600, "2027-03-28 10:00:00+00"),             # noon CEST
    ("2027-03-28", 0, "2027-03-27 22:00:00+00"),                     # noon CEST - 12h
    ("2027-10-31", 12 * 3600, "2027-10-31 11:00:00+00"),             # noon CET
    ("2027-10-31", 0, "2027-10-30 23:00:00+00"),
])
def test_service_ts(migrated_db, service_date, sec, expected_utc):
    with psycopg.connect(migrated_db) as conn:
        conn.execute("SET TIME ZONE 'UTC'")
        got = conn.execute("SELECT gtfs.service_ts(%s::date, %s)::text", (service_date, sec)).fetchone()[0]
    assert got == expected_utc
