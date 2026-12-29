"""API contract conformance (docs/API_CONTRACT.md) and event validation, through the FastAPI app factory.

Offline: mock LLM mode, own test database (RAILMIND_TEST_DB_NAME=railmind_test_qa)."""
from __future__ import annotations

import json
import re
import uuid

import pytest

from qa_support import (API_KEY, ERROR_CODES, PROJECT_ROOT, assert_error, build_client, client, corridor_url,  # noqa: F401
                        event, no_real_groq_key, post_event, uid, wait_run)

pytestmark = pytest.mark.integration

CONTRACT_PATHS = {
    ("post", "/api/v1/disruptions"), ("get", "/api/v1/disruptions"), ("get", "/api/v1/disruptions/{id}"),
    ("get", "/api/v1/runs/{id}"), ("get", "/api/v1/runs/{id}/result"), ("post", "/api/v1/runs/{id}/resume"),
    ("post", "/api/v1/runs/{id}/approve"), ("post", "/api/v1/runs/{id}/reject"), ("get", "/health"),
    ("get", "/ready"),
}
DISRUPTION_FIELDS = {"id", "event_id", "source", "data_class", "event", "status", "run_id", "created_at"}
RUN_FIELDS = {"id", "disruption_id", "thread_id", "status", "final_status", "approval_state", "llm_mode",
              "trace_id", "attempt", "metrics", "error", "decisions", "created_at", "started_at", "finished_at"}
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def _paths(spec: dict) -> set[tuple[str, str]]:
    norm = lambda p: re.sub(r"\{[^}]+\}", "{id}", p)                       # noqa: E731
    return {(m, norm(p)) for p, ops in spec["paths"].items() for m in ops if m in {"get", "post"}}


# ------------------------------------------------------------------ open endpoints and OpenAPI
def test_health_is_open_and_minimal(client):
    r = client.get("/health", headers={"X-API-Key": ""})
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_ready_reports_all_contract_checks_in_mock_mode(client):
    """503 NOT_READY is correct while the background bootstrap (checkpointer setup) runs; it must become ready."""
    import time

    deadline = time.monotonic() + 30
    while True:
        r = client.get("/ready", headers={"X-API-Key": ""})
        body = r.json()
        if r.status_code == 200 or time.monotonic() > deadline:
            break
        assert r.status_code == 503 and body["status"] == "not_ready" and body["error"]["code"] == "NOT_READY"
        time.sleep(0.2)
    assert r.status_code == 200, body
    assert body["status"] == "ready" and body["llm_mode"] == "mock"
    assert set(body["checks"]) == {"database", "migrations", "checkpointer", "dataset"}
    assert all(v is True for v in body["checks"].values())


def test_served_openapi_covers_contract_and_matches_published_file(client):
    served = client.get("/openapi.json", headers={"X-API-Key": ""})
    assert served.status_code == 200
    spec = served.json()
    assert CONTRACT_PATHS <= _paths(spec), CONTRACT_PATHS - _paths(spec)
    published = PROJECT_ROOT / "docs" / "openapi.json"
    assert published.is_file(), "docs/openapi.json is not published"
    assert _paths(json.loads(published.read_text(encoding="utf-8"))) == _paths(spec), \
        "docs/openapi.json is out of date with the served schema"


# ------------------------------------------------------------------ authentication and envelopes
@pytest.mark.parametrize("headers", [{"X-API-Key": ""}, {"X-API-Key": "wrong-key"}, {"X-API-Key": API_KEY + "x"}])
@pytest.mark.parametrize("method,path", [("get", "/api/v1/disruptions"), ("post", "/api/v1/disruptions"),
                                         ("get", f"/api/v1/runs/{uuid.uuid4()}")])
def test_api_requires_the_key(client, headers, method, path):
    r = client.request(method, path, headers=headers, json=event() if method == "post" else None)
    assert_error(r, 401, "UNAUTHORIZED")


def test_app_refuses_to_start_without_a_key(corridor_url):
    import railmind.api  # noqa: F401  (an ImportError must fail this test, not satisfy pytest.raises)

    with pytest.raises(Exception):
        c, mp = build_client(corridor_url, {"RAILMIND_API_KEY": ""})
        try:
            with c:
                pass
        finally:
            mp.undo()


def test_unknown_ids_are_404_envelopes(client):
    rid = str(uuid.uuid4())
    for path in (f"/api/v1/runs/{rid}", f"/api/v1/runs/{rid}/result", f"/api/v1/disruptions/{rid}"):
        assert_error(client.get(path), 404, "NOT_FOUND")
    assert_error(client.post(f"/api/v1/runs/{rid}/approve", json={"operator": "qa"}), 404, "NOT_FOUND")


def test_request_id_is_echoed_when_valid_and_generated_otherwise(client):
    r = client.get("/health", headers={"X-Request-ID": "qa-req-123"})
    assert r.headers.get("X-Request-ID") == "qa-req-123"
    r = client.get("/health", headers={"X-Request-ID": "bad id\twith spaces" + "x" * 300})
    assert r.headers.get("X-Request-ID") and r.headers["X-Request-ID"] != "bad id\twith spaces" + "x" * 300
    err = assert_error(client.get(f"/api/v1/runs/{uuid.uuid4()}", headers={"X-Request-ID": "qa-req-404"}),
                       404, "NOT_FOUND")
    assert err["request_id"] == "qa-req-404"


def test_oversized_body_is_413(client):
    big = event(event_id="qa-big", origin="P" * 20_000)
    assert_error(client.post("/api/v1/disruptions", content=json.dumps(big),
                             headers={"Content-Type": "application/json"}), 413, "PAYLOAD_TOO_LARGE")


# ------------------------------------------------------------------ event validation
INVALID_EVENTS = {
    "extra_field": event(event_id="qa-v1", passengers=200),
    "bad_event_id_chars": event(event_id="qa v1/<script>"),
    "event_id_too_long": event(event_id="q" * 65),
    "empty_event_id": event(event_id=""),
    "bad_source": event(event_id="qa-v2", source="twitter"),
    "bad_kind": event(event_id="qa-v3", kind="strike"),
    "delay_zero": event(event_id="qa-v4", delay_min=0),
    "delay_too_large": event(event_id="qa-v5", delay_min=241),
    "delay_missing_for_delay": event(event_id="qa-v6", delay_min=...),
    "delay_given_for_cancellation": event(event_id="qa-v7", kind="cancellation", delay_min=30),
    "bad_time": event(event_id="qa-v8", departure_time="7:23pm"),
    "hour_48": event(event_id="qa-v9", departure_time="48:00"),
    "minute_60": event(event_id="qa-v10", departure_time="07:60"),
    "empty_origin": event(event_id="qa-v11", origin=""),
    "origin_too_long": event(event_id="qa-v12", origin="P" * 81),
    "bad_line_chars": event(event_id="qa-v13", line="RE60;DROP"),
    "line_too_long": event(event_id="qa-v14", line="R" * 17),
    "bad_date": event(event_id="qa-v15", service_date="2027-13-01"),
    "date_not_in_dataset": event(event_id="qa-v16", service_date="2031-01-07"),
    "missing_destination": event(event_id="qa-v18", destination=...),
}


@pytest.mark.parametrize("name", sorted(INVALID_EVENTS))
def test_invalid_events_are_422_without_echoing_input(client, name):
    ev = INVALID_EVENTS[name]
    r = post_event(client, ev)
    err = assert_error(r, 422, "VALIDATION_ERROR")
    for d in err["details"] or []:
        assert "input" not in d, d                       # pydantic errors without the input values
    assert "<script>" not in r.text and "DROP" not in r.text


def test_rejected_event_creates_no_record(client):
    post_event(client, INVALID_EVENTS["delay_too_large"])
    listed = client.get("/api/v1/disruptions", params={"limit": 200}).json()
    assert all(d["event_id"] != "qa-v5" for d in listed["items"])


def test_numeric_string_is_coerced_not_stored_as_string(client):
    """The contract does not require strict JSON types; lax coercion ("30" -> 30) is accepted, but the stored
    and echoed event must carry the integer (docs/QA_REPORT.md finding Q1 recommends strict mode)."""
    r = post_event(client, event(event_id=uid("qa-v17"), delay_min="30"))
    assert r.status_code in (202, 422), r.text
    if r.status_code == 202:
        assert r.json()["event"]["delay_min"] == 30


@pytest.mark.parametrize("limit", [0, 201, -1])
def test_list_limit_bounds(client, limit):
    assert_error(client.get("/api/v1/disruptions", params={"limit": limit}), 422, "VALIDATION_ERROR")


def test_non_uuid_path_id_is_rejected_cleanly(client):
    r = client.get("/api/v1/runs/not-a-uuid")
    assert r.status_code in (404, 422), r.text
    assert r.json()["error"]["code"] in ERROR_CODES


# ------------------------------------------------------------------ response shapes
def test_accepted_event_and_run_have_contract_shapes(client):
    ev = event(event_id=uid("qa-shape-1"))
    r = post_event(client, ev)
    assert r.status_code == 202, r.text
    d = r.json()
    assert set(d) == DISRUPTION_FIELDS
    assert d["data_class"] == "simulated" and d["event_id"] == uid("qa-shape-1") and d["source"] == "simulator"
    assert UUID.match(d["id"]) and UUID.match(d["run_id"])
    assert d["event"] == ev and d["status"] in {"accepted", "processing", "processed", "failed"}
    assert client.get(f"/api/v1/disruptions/{d['id']}").json()["id"] == d["id"]
    run = wait_run(client, d["run_id"])
    assert set(run) == RUN_FIELDS
    assert run["disruption_id"] == d["id"] and run["llm_mode"] == "mock" and run["attempt"] == 1
    assert run["thread_id"].startswith("thr_")
    assert run["status"] == "completed", run
    assert run["metrics"] is not None and {"llm_calls", "tool_calls", "tokens_total", "latency_ms",
                                           "estimated_cost_usd"} <= set(run["metrics"])
    assert run["created_at"] and run["started_at"] and run["finished_at"]
    listed = client.get("/api/v1/disruptions").json()
    assert set(listed) == {"items", "total"} and listed["total"] >= 1
    assert listed["items"][0]["id"] == d["id"]                                  # newest first
    assert client.get(f"/api/v1/disruptions/{d['id']}").json()["status"] == "processed"


def test_result_is_409_until_completed_then_has_data_labels(client):
    r = post_event(client, event(event_id=uid("qa-shape-2")))
    run_id = r.json()["run_id"]
    first = client.get(f"/api/v1/runs/{run_id}/result")
    if first.status_code != 200:                       # still queued/running: contract says 409
        assert_error(first, 409, "INVALID_STATE_TRANSITION")
    wait_run(client, run_id)
    res = client.get(f"/api/v1/runs/{run_id}/result").json()
    assert set(res["data_labels"]) == {"real", "derived", "synthetic", "simulated"}
    assert res["run_id"] == run_id and res["final_status"] == "RECOMMENDED"
    assert {"disruption", "affected_connections", "strategies", "recommendation", "verification", "routes",
            "clarification", "message"} <= set(res)


def test_internal_errors_hide_details(client, monkeypatch):
    """A failure inside a handler is a 500 INTERNAL envelope, never a stack trace or exception text."""
    import psycopg

    boom = "qa-secret-detail-should-not-leak"

    def broken(*a, **k):
        raise RuntimeError(boom)

    monkeypatch.setattr(psycopg.Cursor, "execute", broken)
    monkeypatch.setattr(psycopg.AsyncCursor, "execute", broken)
    r = client.get("/api/v1/disruptions")
    monkeypatch.undo()
    err = assert_error(r, 500, "INTERNAL")
    assert boom not in r.text and "RuntimeError" not in r.text and err["details"] in (None, [])
