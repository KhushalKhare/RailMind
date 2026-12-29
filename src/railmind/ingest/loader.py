"""Transactional, idempotent GTFS ingestion.

One ZIP -> one immutable dataset_version, loaded in a single transaction:
advisory lock -> SHA-256 lookup -> COPY into temp staging -> typed inserts ->
validation -> quality flags -> metadata -> (activate) -> COMMIT.
Any error rolls everything back; readers never see a partial dataset.
Every attempt is logged in railmind.ingestion_run on a separate autocommit
connection, so failures remain visible after the rollback.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

import psycopg
from psycopg import sql

from railmind import __version__
from railmind.ingest.zip_reader import LOADED_FILES, GtfsZipInfo, inspect_zip, sha256_file

INGEST_LOCK_KEY = 7_201_002          # arbitrary constant: one ingestion at a time
STALE_RUN_AFTER = "1 hour"
COPY_CHUNK = 1 << 20


class IngestValidationError(RuntimeError):
    """Loaded data failed a post-load integrity check; the transaction was rolled back."""


@dataclass
class IngestResult:
    outcome: str                      # 'published' | 'already_ingested'
    dataset_id: int
    sha256: str
    run_id: int
    duration_s: float
    row_counts: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


# file -> typed INSERT ... SELECT from its staging table (FK-safe order).
# NULLIF(x, '') turns empty CSV fields into NULL so NOT NULL constraints catch them.
_TYPED_INSERTS: list[tuple[str, str]] = [
    ("agency", """
        INSERT INTO gtfs.agency (dataset_id, agency_id, agency_name, agency_url, agency_timezone, agency_lang)
        SELECT %(ds)s, NULLIF(agency_id, ''), NULLIF(agency_name, ''), NULLIF(agency_url, ''),
               NULLIF(agency_timezone, ''), NULLIF(agency_lang, '')
          FROM stg_agency"""),
    ("stops", """
        INSERT INTO gtfs.stops (dataset_id, stop_id, stop_name, stop_lat, stop_lon, location_type, parent_station)
        SELECT %(ds)s, NULLIF(stop_id, ''), NULLIF(stop_name, ''),
               NULLIF(stop_lat, '')::numeric, NULLIF(stop_lon, '')::numeric,
               COALESCE(NULLIF(location_type, '')::smallint, 0), NULLIF(parent_station, '')
          FROM stg_stops"""),
    ("routes", """
        INSERT INTO gtfs.routes (dataset_id, route_id, agency_id, route_short_name, route_long_name, route_type)
        SELECT %(ds)s, NULLIF(route_id, ''), NULLIF(agency_id, ''), NULLIF(route_short_name, ''),
               NULLIF(route_long_name, ''), NULLIF(route_type, '')::smallint
          FROM stg_routes"""),
    ("service", """
        INSERT INTO gtfs.service (dataset_id, service_id)
        SELECT DISTINCT %(ds)s, sid FROM (
            SELECT NULLIF(service_id, '') AS sid FROM stg_calendar
            UNION SELECT NULLIF(service_id, '') FROM stg_calendar_dates) s"""),
    ("calendar", """
        INSERT INTO gtfs.calendar (dataset_id, service_id, monday, tuesday, wednesday, thursday,
                                   friday, saturday, sunday, start_date, end_date)
        SELECT %(ds)s, NULLIF(service_id, ''),
               gtfs.parse_gtfs_flag(monday), gtfs.parse_gtfs_flag(tuesday), gtfs.parse_gtfs_flag(wednesday),
               gtfs.parse_gtfs_flag(thursday), gtfs.parse_gtfs_flag(friday), gtfs.parse_gtfs_flag(saturday),
               gtfs.parse_gtfs_flag(sunday),
               gtfs.parse_gtfs_date(start_date), gtfs.parse_gtfs_date(end_date)
          FROM stg_calendar"""),
    ("calendar_dates", """
        INSERT INTO gtfs.calendar_dates (dataset_id, service_id, date, exception_type)
        SELECT %(ds)s, NULLIF(service_id, ''), gtfs.parse_gtfs_date(date), NULLIF(exception_type, '')::smallint
          FROM stg_calendar_dates"""),
    ("service_day", """
        INSERT INTO gtfs.service_day (dataset_id, service_date, service_id)
        SELECT %(ds)s, d::date, c.service_id
          FROM gtfs.calendar c
         CROSS JOIN LATERAL generate_series(c.start_date, c.end_date, interval '1 day') AS d
         WHERE c.dataset_id = %(ds)s
           AND CASE extract(isodow FROM d)
                 WHEN 1 THEN c.monday WHEN 2 THEN c.tuesday WHEN 3 THEN c.wednesday
                 WHEN 4 THEN c.thursday WHEN 5 THEN c.friday WHEN 6 THEN c.saturday
                 ELSE c.sunday END
           AND NOT EXISTS (SELECT 1 FROM gtfs.calendar_dates x
                            WHERE x.dataset_id = c.dataset_id AND x.service_id = c.service_id
                              AND x.date = d::date AND x.exception_type = 2)
        UNION
        SELECT %(ds)s, x.date, x.service_id
          FROM gtfs.calendar_dates x
         WHERE x.dataset_id = %(ds)s AND x.exception_type = 1"""),
    ("trips", """
        INSERT INTO gtfs.trips (dataset_id, trip_id, route_id, service_id)
        SELECT %(ds)s, NULLIF(trip_id, ''), NULLIF(route_id, ''), NULLIF(service_id, '')
          FROM stg_trips"""),
    ("stop_times", """
        INSERT INTO gtfs.stop_times (dataset_id, trip_id, stop_sequence, stop_id, arrival_sec,
                                     departure_sec, pickup_type, drop_off_type)
        SELECT %(ds)s, NULLIF(trip_id, ''), NULLIF(stop_sequence, '')::integer, NULLIF(stop_id, ''),
               gtfs.parse_gtfs_time(NULLIF(arrival_time, '')), gtfs.parse_gtfs_time(NULLIF(departure_time, '')),
               COALESCE(NULLIF(pickup_type, '')::smallint, 0), COALESCE(NULLIF(drop_off_type, '')::smallint, 0)
          FROM stg_stop_times"""),
    ("feed_info", """
        INSERT INTO gtfs.feed_info (dataset_id, feed_publisher_name, feed_publisher_url, feed_lang,
                                    feed_version, feed_contact_email, feed_contact_url,
                                    feed_start_date, feed_end_date)
        SELECT %(ds)s, NULLIF(feed_publisher_name, ''), NULLIF(feed_publisher_url, ''), NULLIF(feed_lang, ''),
               NULLIF(feed_version, ''), NULLIF(feed_contact_email, ''), NULLIF(feed_contact_url, ''),
               gtfs.parse_gtfs_date(NULLIF(feed_start_date, '')), gtfs.parse_gtfs_date(NULLIF(feed_end_date, ''))
          FROM stg_feed_info"""),
    ("attributions", """
        INSERT INTO gtfs.attributions (dataset_id, attribution_id, organization_name, is_producer,
                                       attribution_url, attribution_email)
        SELECT %(ds)s, NULLIF(attribution_id, ''), NULLIF(organization_name, ''),
               NULLIF(is_producer, '')::smallint, NULLIF(attribution_url, ''), NULLIF(attribution_email, '')
          FROM stg_attributions"""),
]
_COUNTED_TABLES = ["agency", "stops", "routes", "service", "calendar", "calendar_dates", "service_day",
                   "trips", "stop_times", "feed_info", "attributions", "trip_quality_flag"]


def _sql_resource(name: str) -> str:
    return resources.files("railmind.ingest").joinpath(name).read_text(encoding="utf-8")


def _statements(script: str) -> list[str]:
    """Split a ';'-separated script into statements. Whole-line '--' comments are
    removed first; the scripts must not contain ';' inside string literals."""
    code = "\n".join(l for l in script.splitlines() if not l.strip().startswith("--"))
    return [s for s in code.split(";") if s.strip()]


def _fault_point(name: str) -> None:
    """Test-only fault injection: RAILMIND_FAULT_PAUSE='<point>:<seconds>' sleeps at that point."""
    spec = os.environ.get("RAILMIND_FAULT_PAUSE", "")
    if spec.partition(":")[0] == name:
        time.sleep(float(spec.partition(":")[2] or 0))


def _stage(cur: psycopg.Cursor, zf, info: GtfsZipInfo) -> dict[str, int]:
    """COPY each loaded file into an all-text TEMP staging table. Returns staged row counts."""
    staged: dict[str, int] = {}
    for fname, (required, optional) in LOADED_FILES.items():
        table = sql.Identifier("stg_" + fname.removesuffix(".txt"))
        header = info.headers.get(fname, [])
        cols = list(dict.fromkeys([*required, *optional, *header]))
        cur.execute(sql.SQL("CREATE TEMP TABLE {} ({}) ON COMMIT DROP").format(
            table, sql.SQL(", ").join(sql.SQL("{} text").format(sql.Identifier(c)) for c in cols)))
        if fname in info.headers:
            stmt = sql.SQL("COPY {} ({}) FROM STDIN WITH (FORMAT csv, HEADER true, ENCODING 'UTF8')").format(
                table, sql.SQL(", ").join(sql.Identifier(c) for c in header))
            with zf.open(fname) as src, cur.copy(stmt) as copy:
                while chunk := src.read(COPY_CHUNK):
                    copy.write(chunk)
        staged[fname.removesuffix(".txt")] = cur.execute(
            sql.SQL("SELECT count(*) FROM {}").format(table)).fetchone()[0]
    return staged


def _load(conn: psycopg.Connection, info: GtfsZipInfo, source_filename: str,
          timings: dict[str, float]) -> tuple[int, dict[str, int]]:
    import zipfile

    t0 = [time.monotonic()]

    def _lap() -> float:
        now = time.monotonic()
        elapsed, t0[0] = round(now - t0[0], 2), now
        return elapsed

    cur = conn.cursor()
    ds = cur.execute(
        """INSERT INTO railmind.dataset_version (sha256, source_filename, file_size_bytes, ingester_version)
           VALUES (%s, %s, %s, %s) RETURNING dataset_id""",
        (info.sha256, source_filename, info.size_bytes, __version__),
    ).fetchone()[0]

    with zipfile.ZipFile(info.path) as zf:
        staged = _stage(cur, zf, info)
    timings["copy_to_staging"] = _lap()
    _fault_point("after_copy")

    params = {"ds": ds}
    for _, stmt in _TYPED_INSERTS:
        cur.execute(stmt, params)
    timings["typed_inserts"] = _lap()

    # Rows inserted in this (uncommitted) transaction are invisible to autovacuum;
    # refresh planner statistics so validation/flag queries get sane plans.
    for t in ("stops", "service_day", "trips", "stop_times"):
        cur.execute(sql.SQL("ANALYZE {}").format(sql.Identifier("gtfs", t)))
    timings["analyze"] = _lap()

    counts = {t: cur.execute(sql.SQL("SELECT count(*) FROM {} WHERE dataset_id = %s").format(
        sql.Identifier("gtfs", t)), (ds,)).fetchone()[0] for t in _COUNTED_TABLES}
    mismatched = {f: (n, counts[f]) for f, n in staged.items() if counts[f] != n}
    if mismatched:
        raise IngestValidationError(f"staged vs loaded row counts differ: {mismatched}")

    cur.execute(_sql_resource("validate.sql"), params)
    names = [d.name for d in cur.description]
    violations = {n: v for n, v in zip(names, cur.fetchone()) if v}
    if violations:
        raise IngestValidationError(f"integrity checks failed: {violations}")
    timings["validation"] = _lap()

    for stmt in _statements(_sql_resource("quality_flags.sql")):
        cur.execute(stmt, params)
    timings["quality_flags"] = _lap()
    quality = {flag: {"rows": rows, "trips": trips} for flag, rows, trips in cur.execute(
        """SELECT flag, count(*), count(DISTINCT trip_id) FROM gtfs.trip_quality_flag
           WHERE dataset_id = %s GROUP BY flag ORDER BY flag""", (ds,)).fetchall()}
    counts["trip_quality_flag"] = sum(q["rows"] for q in quality.values())

    cur.execute(
        """UPDATE railmind.dataset_version v
              SET row_counts = %(rc)s, quality_summary = %(qs)s,
                  feed_version = fi.feed_version, feed_publisher_name = fi.feed_publisher_name,
                  validity_start = sd.lo, validity_end = sd.hi
             FROM (SELECT min(service_date) lo, max(service_date) hi
                     FROM gtfs.service_day WHERE dataset_id = %(ds)s) sd
             LEFT JOIN gtfs.feed_info fi ON fi.dataset_id = %(ds)s
            WHERE v.dataset_id = %(ds)s""",
        {"ds": ds, "rc": json.dumps(counts), "qs": json.dumps(quality)},
    )
    _fault_point("after_load")
    return ds, counts


def _set_active(conn: psycopg.Connection, dataset_id: int) -> None:
    conn.execute(
        """INSERT INTO railmind.active_dataset (singleton, dataset_id, activated_at)
           VALUES (true, %s, now())
           ON CONFLICT (singleton) DO UPDATE SET dataset_id = EXCLUDED.dataset_id, activated_at = now()""",
        (dataset_id,),
    )


def activate(conninfo: str, dataset_id: int) -> None:
    """Atomically point active_dataset at an existing dataset version."""
    with psycopg.connect(conninfo) as conn, conn.transaction():
        if conn.execute("SELECT 1 FROM railmind.dataset_version WHERE dataset_id = %s",
                        (dataset_id,)).fetchone() is None:
            raise ValueError(f"dataset_id {dataset_id} does not exist")
        _set_active(conn, dataset_id)


def ingest(zip_path: Path, conninfo: str, *, activate_dataset: bool = True) -> IngestResult:
    zip_path = Path(zip_path)
    started = time.monotonic()
    sha = sha256_file(zip_path)
    warnings: list[str] = []

    with psycopg.connect(conninfo, autocommit=True) as log:
        log.execute(
            """UPDATE railmind.ingestion_run
                  SET outcome = 'failed', finished_at = now(),
                      error = 'stale: process ended without finishing the run'
                WHERE outcome = 'running' AND started_at < now() - %s::interval""",
            (STALE_RUN_AFTER,),
        )
        run_id = log.execute(
            "INSERT INTO railmind.ingestion_run (sha256, source_filename) VALUES (%s, %s) RETURNING run_id",
            (sha, zip_path.name),
        ).fetchone()[0]

        def finish(outcome: str, dataset_id: int | None, error: str | None, notes: dict) -> None:
            log.execute(
                """UPDATE railmind.ingestion_run
                      SET outcome = %s, dataset_id = %s, error = %s, notes = %s,
                          finished_at = now(), duration_ms = %s
                    WHERE run_id = %s""",
                (outcome, dataset_id, error, json.dumps(notes),
                 int((time.monotonic() - started) * 1000), run_id),
            )

        notes: dict = {}
        try:
            info = inspect_zip(zip_path)
            if info.sha256 != sha:
                raise RuntimeError("ZIP changed while being ingested")
            notes = {"ignored_files": info.ignored_files, "extra_columns": info.extra_columns}

            with psycopg.connect(conninfo) as conn:
                with conn.transaction():
                    conn.execute("SELECT pg_advisory_xact_lock(%s)", (INGEST_LOCK_KEY,))
                    _fault_point("after_lock")
                    row = conn.execute("SELECT dataset_id FROM railmind.dataset_version WHERE sha256 = %s",
                                       (sha,)).fetchone()
                    if row is not None:
                        outcome, dataset_id, counts = "already_ingested", row[0], {}
                    else:
                        timings: dict[str, float] = {}
                        notes["timings_s"] = timings
                        dataset_id, counts = _load(conn, info, zip_path.name, timings)
                        fv = conn.execute("SELECT feed_version FROM railmind.dataset_version WHERE dataset_id = %s",
                                          (dataset_id,)).fetchone()[0]
                        clash = conn.execute(
                            """SELECT dataset_id FROM railmind.dataset_version
                                WHERE feed_version = %s AND dataset_id <> %s""", (fv, dataset_id)).fetchall()
                        if clash:
                            warnings.append(f"feed_version {fv!r} already ingested with different content "
                                            f"(dataset_id {[c[0] for c in clash]})")
                        if activate_dataset:
                            _set_active(conn, dataset_id)
                        outcome = "published"
            notes["warnings"] = warnings
        except BaseException as exc:
            finish("failed", None, f"{type(exc).__name__}: {exc}", notes)
            raise
        finish(outcome, dataset_id, None, notes)

    return IngestResult(outcome=outcome, dataset_id=dataset_id, sha256=sha, run_id=run_id,
                        duration_s=round(time.monotonic() - started, 2), row_counts=counts, warnings=warnings)
