"""Shared fixtures and helpers for the cross-cutting QA tests (tests/qa).

Deliberately NOT a conftest.py: the suite imports helpers with `from conftest import make_zip`, and a
second, directory-level conftest module would shadow tests/conftest.py for test modules collected after
it (tests/regression, tests/unit). Test modules import the fixtures below explicitly.

Rules (see docs/QA_REPORT.md):
- Offline only: the LLM is the API's labelled mock mode or the scripted MockProvider (real groq SDK over an
  httpx mock transport). No Groq key, no network, no cost.
- Own database: run with RAILMIND_TEST_DB_NAME=railmind_test_qa so these tests never touch `railmind` or
  another work stream's test database.
- No skips/xfails: a missing implementation fails with a clear ImportError/AssertionError, which the QA
  report classifies as "implementation not available yet" rather than a defect.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

import psycopg
import pytest

from railmind.config import PROJECT_ROOT

_spec = importlib.util.spec_from_file_location("railmind_tests_root_conftest", PROJECT_ROOT / "tests" / "conftest.py")
_root = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_root)
make_zip = _root.make_zip

sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "eval"))

API_KEY = "qa-test-key-0123456789abcdef"           # test-only value, never a real credential
SERVICE_DATE = dt.date(2027, 1, 7)
PEINE_EVENT = {                                     # the reference scenario (golden G01): SIMULATED disruption
    "event_id": "qa-sim-2027-01-07-peine-0723",       # suffixed per session by uid()
    "source": "simulator",
    "service_date": "2027-01-07",
    "origin": "Peine",
    "destination": "Wolfsburg",
    "departure_time": "07:23",
    "line": "RE60",
    "kind": "delay",
    "delay_min": 30,
}
TERMINAL_RUN = {"completed", "failed"}
ERROR_CODES = {"UNAUTHORIZED", "NOT_FOUND", "DUPLICATE_EVENT_CONFLICT", "INVALID_STATE_TRANSITION",
               "PAYLOAD_TOO_LARGE", "VALIDATION_ERROR", "TOO_MANY_RUNS", "NOT_READY", "INTERNAL"}


RUN_ID = uuid.uuid4().hex[:8]                       # unique event_ids per session: ops tables are never truncated
_TMP = Path(tempfile.mkdtemp(prefix="railmind-qa-"))


def uid(prefix: str) -> str:
    """Session-unique event_id (ops.approval_decision is append-only incl. TRUNCATE, so no table resets)."""
    return f"{prefix}-{RUN_ID}"


def event(**overrides) -> dict:
    """The Peine event with a session-unique event_id (tests pass uid(...) for their own ids)."""
    e = dict(PEINE_EVENT, event_id=uid(PEINE_EVENT["event_id"]))
    for k, v in overrides.items():
        if v is ...:
            e.pop(k, None)
        else:
            e[k] = v
    return e


def _qa_env(url: str, extra: dict | None = None) -> dict:
    return {
        "DATABASE_URL": url,
        "RAILMIND_API_KEY": API_KEY,
        "RAILMIND_LLM_MODE": "mock",              # labelled scripted LLM (contract: llm_mode "mock")
        "GROQ_API_KEY": "",                       # never a paid call
        "RAILMIND_API_METRICS_DIR": "off",        # never write into the shared persistent metrics store
        "RAILMIND_METRICS_DIR": "off",
        "RAILMIND_TRACING": "off",                # never export test spans to a running Jaeger
        "RAILMIND_API_RUN_LOG": str(_TMP / "api_runs.jsonl"),   # never append to logs/api_runs.jsonl
        **(extra or {}),
    }


@pytest.fixture(scope="module")
def corridor_url(migrated_db, tmp_path_factory):
    """Corridor fixture (verbatim subset of the real snapshot) ingested as the active dataset, as in
    tests/agent/test_composites.py::url. API records (schema ops) are kept; tests use unique event_ids."""
    from railmind.ingest.loader import ingest
    from railmind.tools.timetable import _load

    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("TRUNCATE railmind.dataset_version, railmind.ingestion_run, railmind.active_dataset "
                     "RESTART IDENTITY CASCADE")
    _load.cache_clear()
    ingest(make_zip(tmp_path_factory.mktemp("z") / "c.zip"), migrated_db)
    yield migrated_db
    _load.cache_clear()


def build_client(url: str, extra_env: dict | None = None):
    """FastAPI TestClient on the app factory, configured only through the environment (as deployed)."""
    from fastapi.testclient import TestClient

    from railmind.api import create_app              # ImportError here = backend not implemented yet

    mp = pytest.MonkeyPatch()
    for k, v in _qa_env(url, extra_env).items():
        mp.setenv(k, v)
    app = create_app()
    client = TestClient(app, headers={"X-API-Key": API_KEY}, raise_server_exceptions=False)
    return client, mp


@contextlib.contextmanager
def api_client(url: str, extra_env: dict | None = None):
    client, mp = build_client(url, extra_env)
    try:
        with client:                                   # runs the lifespan (pools, workers, checkpointer)
            yield client
    finally:
        mp.undo()


@pytest.fixture(scope="module")
def client(corridor_url):
    with api_client(corridor_url) as c:
        yield c


def wait_run(client, run_id: str, timeout_s: float = 90.0, statuses=TERMINAL_RUN) -> dict:
    deadline = time.monotonic() + timeout_s
    while True:
        r = client.get(f"/api/v1/runs/{run_id}")
        assert r.status_code == 200, r.text
        body = r.json()
        if body["status"] in statuses:
            return body
        if time.monotonic() > deadline:
            raise AssertionError(f"run {run_id} still {body['status']} after {timeout_s}s")
        time.sleep(0.2)


def assert_error(resp, status: int, code: str) -> dict:
    assert resp.status_code == status, (resp.status_code, resp.text)
    body = resp.json()
    assert set(body) == {"error"}, body
    err = body["error"]
    assert {"code", "message", "request_id", "details"} <= set(err), err
    assert err["code"] == code, err
    assert isinstance(err["message"], str) and isinstance(err["request_id"], str) and err["request_id"]
    assert err["details"] is None or isinstance(err["details"], list)
    assert "Traceback" not in resp.text
    return err


def post_event(client, ev: dict):
    return client.post("/api/v1/disruptions", json=ev)


def completed_run(client, ev: dict) -> tuple[dict, dict]:
    r = post_event(client, ev)
    assert r.status_code in (200, 202), r.text
    d = r.json()
    return d, wait_run(client, d["run_id"])


@pytest.fixture(autouse=True)
def no_real_groq_key(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "")
    assert not os.environ.get("GROQ_API_KEY")
