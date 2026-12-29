"""Shared helpers for the API tests (deliberately NOT a conftest.py: a second conftest module would
shadow `from conftest import ...` used by other test packages)."""
from __future__ import annotations

import time
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient

from conftest import make_zip
from railmind.api import create_app
from railmind.api.settings import ApiSettings
from railmind.ingest.loader import ingest
from railmind.tools.timetable import _load

KEY = "test-api-key-0123456789"
H = {"X-API-Key": KEY}


def event(**over) -> dict:
    e = {"event_id": "t-" + uuid.uuid4().hex[:12], "source": "simulator", "service_date": "2027-01-07",
         "origin": "Peine", "destination": "Wolfsburg", "departure_time": "07:23", "line": "RE60",
         "kind": "delay", "delay_min": 30}
    e.update(over)
    return e


@pytest.fixture(scope="module")
def corridor_url(migrated_db, tmp_path_factory):
    """Migrated test database with the corridor fixture as the active dataset."""
    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("TRUNCATE railmind.dataset_version, railmind.ingestion_run, railmind.active_dataset "
                     "RESTART IDENTITY CASCADE")
    _load.cache_clear()
    ingest(make_zip(tmp_path_factory.mktemp("z") / "c.zip"), migrated_db)
    yield migrated_db
    _load.cache_clear()


def settings(url, tmp_path, **over) -> ApiSettings:
    kw = dict(database_url=url, api_key=KEY, metrics_dir=None, tracing=False,
              run_log_path=tmp_path / "api_runs.jsonl", bootstrap_retry_s=0.2)
    kw.update(over)
    return ApiSettings(**kw)


def client(url, tmp_path, execute=None, **over) -> TestClient:
    return TestClient(create_app(settings(url, tmp_path, **over), execute=execute))


def wait_ready(c: TestClient, timeout: float = 30) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        r = c.get("/ready")
        if r.status_code == 200:
            return r.json()
        time.sleep(0.2)
    raise AssertionError(f"API not ready: {r.json()}")


def wait_run(c: TestClient, run_id: str, timeout: float = 90) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        run = c.get(f"/api/v1/runs/{run_id}", headers=H).json()
        if run["status"] in ("completed", "failed"):
            return run
        time.sleep(0.2)
    raise AssertionError(f"run {run_id} did not finish: {run}")
