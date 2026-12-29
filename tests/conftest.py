"""Shared test fixtures.

Fixture data: tests/fixtures/gtfs_corridor is a verbatim subset of the real
snapshot (see its PROVENANCE.md). Failure-injection tests derive *mutated*
copies from it at run time; those mutations are test inputs, not railway data.
"""
from __future__ import annotations

import csv
import io
import os
import re
import zipfile
from pathlib import Path

import pytest

from railmind.config import PROJECT_ROOT, load_settings

FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "gtfs_corridor"
RAW_ZIP = PROJECT_ROOT / "data" / "raw" / "gtfs" / "latest.zip"
RAW_ZIP_SHA256 = "e52ac8e958146bf4dd5aa8f213374943798c658bec0b167b207fc8bb632087e3"


def read_fixture(name: str) -> tuple[list[str], list[list[str]]]:
    with open(FIXTURE_DIR / name, encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    return rows[0], rows[1:]


def make_zip(path: Path, files: dict[str, tuple[list[str], list[list[str]]]] | None = None,
             *, drop: tuple[str, ...] = (), raw_members: dict[str, bytes] | None = None) -> Path:
    """Write a GTFS ZIP from the fixture, optionally replacing/dropping files."""
    contents = {f.name: read_fixture(f.name) for f in sorted(FIXTURE_DIR.glob("*.txt"))}
    contents.update(files or {})
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, (header, rows) in contents.items():
            if name in drop:
                continue
            buf = io.StringIO()
            w = csv.writer(buf, lineterminator="\n")
            w.writerow(header)
            w.writerows(rows)
            zf.writestr(name, buf.getvalue())
        for name, data in (raw_members or {}).items():
            zf.writestr(name, data)
    return path


@pytest.fixture
def fixture_zip(tmp_path: Path) -> Path:
    return make_zip(tmp_path / "corridor.zip")


@pytest.fixture(scope="session")
def test_db_url() -> str:
    url = load_settings().test_database_url
    if not url:
        pytest.fail("TEST_DATABASE_URL is not set (see .env.example)")
    # RAILMIND_TEST_DB_NAME selects another test database on the same server (parallel work streams
    # each use their own database, so integration tests never clobber each other).
    name = os.environ.get("RAILMIND_TEST_DB_NAME")
    if name:
        if not re.fullmatch(r"railmind_test[a-z0-9_]*", name):
            pytest.fail("RAILMIND_TEST_DB_NAME must start with railmind_test")
        url = url.rsplit("/", 1)[0] + "/" + name          # the URL has no query string (see .env)
    return url


@pytest.fixture(scope="session")
def migrated_db(test_db_url: str) -> str:
    """Drop and recreate the RailMind schemas in the test database once per session."""
    import psycopg

    from railmind.db.migrate import migrate

    with psycopg.connect(test_db_url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS ops CASCADE")          # API records (0005+)
        conn.execute("DROP SCHEMA IF EXISTS checkpoint CASCADE")   # LangGraph Postgres checkpoints
        conn.execute("DROP SCHEMA IF EXISTS gtfs CASCADE")
        conn.execute("DROP SCHEMA IF EXISTS railmind CASCADE")
    migrate(test_db_url)
    return test_db_url


@pytest.fixture
def db(migrated_db: str) -> str:
    """Empty data and run log before each test (schema stays)."""
    import psycopg

    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("""TRUNCATE railmind.dataset_version, railmind.ingestion_run,
                                 railmind.active_dataset RESTART IDENTITY CASCADE""")
    return migrated_db


def query_file(name: str) -> str:
    return (PROJECT_ROOT / "db" / "queries" / name).read_text(encoding="utf-8")


def scalar(url: str, sql: str, params=None):
    import psycopg

    with psycopg.connect(url) as conn:
        row = conn.execute(sql, params).fetchone()
    return row[0] if row else None
