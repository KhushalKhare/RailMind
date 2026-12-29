"""RailMind API: contract, auth, validation, idempotency, automatic mocked agent runs, approval audit,
resume from the persistent checkpoint, crash recovery and bounded concurrency. Offline (mock LLM)."""
from __future__ import annotations

import concurrent.futures as cf
import json
import threading
import time

import psycopg
import pytest

from api_support import H, KEY, client, corridor_url, event, settings, wait_ready, wait_run  # noqa: F401
from railmind.api.repository import Repository
from railmind.api.settings import ApiSettings, SettingsError
from railmind.config import PROJECT_ROOT

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def api(corridor_url, tmp_path_factory):
    with client(corridor_url, tmp_path_factory.mktemp("api")) as c:
        wait_ready(c)
        yield c


# ---------------------------------------------------------------- contract and security
def test_health_ready_and_published_openapi(api):
    assert api.get("/health").json() == {"status": "ok"}
    ready = api.get("/ready").json()
    assert ready["status"] == "ready" and all(ready["checks"].values()) and ready["llm_mode"] == "mock"
    served = api.get("/openapi.json").json()
    published = json.loads((PROJECT_ROOT / "docs" / "openapi.json").read_text(encoding="utf-8"))
    assert served == published, "docs/openapi.json is stale: regenerate with scripts/api/export_openapi.py"
    paths = set(served["paths"])
    assert {"/api/v1/disruptions", "/api/v1/disruptions/{disruption_id}", "/api/v1/runs/{run_id}",
            "/api/v1/runs/{run_id}/result", "/api/v1/runs/{run_id}/resume", "/api/v1/runs/{run_id}/approve",
            "/api/v1/runs/{run_id}/reject", "/health", "/ready"} <= paths


def test_api_key_required_and_never_optional(api, corridor_url, tmp_path):
    for headers in ({}, {"X-API-Key": "wrong-key-wrong-key"}):
        r = api.get("/api/v1/disruptions", headers=headers)
        assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHORIZED"
        assert r.headers["x-request-id"] == r.json()["error"]["request_id"]
    with pytest.raises(SettingsError):
        settings(corridor_url, tmp_path, api_key="")
    with pytest.raises(SettingsError):
        ApiSettings(database_url=corridor_url, api_key="short")


def test_request_id_echo_and_404_envelopes(api):
    r = api.get("/api/v1/runs/not-a-uuid", headers={**H, "X-Request-ID": "client-req-1"})
    assert r.status_code == 404 and r.json()["error"] == {"code": "NOT_FOUND", "message": "not found",
                                                           "request_id": "client-req-1", "details": None}
    r = api.get("/api/v1/runs/00000000-0000-4000-8000-000000000000", headers=H)
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
    assert api.get("/nope", headers={"X-Request-ID": "bad id with spaces"}).headers["x-request-id"].startswith("rq_")


@pytest.mark.parametrize("bad", [
    {"departure_time": "7:23"}, {"departure_time": "48:00"}, {"kind": "cancellation"},
    {"delay_min": 0}, {"delay_min": 241}, {"source": "sensor"}, {"origin": "Peine; DROP TABLE"},
    {"event_id": "bad id"}, {"passengers": 500}, {"service_date": "2030-01-01"}])
def test_invalid_events_are_rejected_without_echo(api, bad):
    e = event(**bad)
    r = api.post("/api/v1/disruptions", headers=H, json=e)
    assert r.status_code == 422, r.text
    body = r.json()["error"]
    assert body["code"] == "VALIDATION_ERROR" and body["details"]
    for k, v in bad.items():                         # free-text input is never echoed back
        if k in ("origin", "event_id"):
            assert str(v) not in json.dumps(body["details"])
        assert all("input" not in d and "ctx" not in d for d in body["details"])
    listed = api.get("/api/v1/disruptions?limit=200", headers=H).json()["items"]
    assert e["event_id"] not in {d["event_id"] for d in listed}


def test_oversized_body_is_413(api):
    r = api.post("/api/v1/disruptions", headers={**H, "Content-Type": "application/json"},
                 content=b'{"event_id": "' + b"x" * 17000 + b'"}')
    assert r.status_code == 413 and r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


# ---------------------------------------------------------------- end-to-end mocked workflow
def test_event_triggers_verified_recommendation_and_audited_approval(api, corridor_url):
    e = event()
    r = api.post("/api/v1/disruptions", headers=H, json=e)
    assert r.status_code == 202, r.text
    d = r.json()
    assert d["data_class"] == "simulated" and d["status"] in ("accepted", "processing", "processed")
    again = api.post("/api/v1/disruptions", headers=H, json=e)              # idempotent replay
    assert again.status_code == 200 and again.json()["run_id"] == d["run_id"]
    conflict = api.post("/api/v1/disruptions", headers=H, json={**e, "delay_min": 31})
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "DUPLICATE_EVENT_CONFLICT"

    run = wait_run(api, d["run_id"])
    assert run["status"] == "completed" and run["final_status"] == "RECOMMENDED", run
    assert run["approval_state"] == "pending" and run["llm_mode"] == "mock"
    assert run["metrics"]["llm_calls"] == 4 and run["metrics"]["tokens_total"] == 0
    res = api.get(f"/api/v1/runs/{d['run_id']}/result", headers=H).json()
    rec = res["recommendation"]
    assert rec["verification"]["verdict"] == "PASS" and res["verification"]["verdict"] == "PASS"
    assert rec["verification"]["checks_passed"] == rec["verification"]["checks_total"] == len(res["verification"]["checks"])
    assert {s["strategy"] for s in res["strategies"]} == {"A", "B", "C"}
    assert [s["strategy"] for s in res["strategies"] if s["rank"] == 1] == [rec["strategy"]]
    assert rec["passenger_hours_saved_vs_A"] == next(s for s in res["strategies"]
                                                     if s["strategy"] == rec["strategy"])["improvement_vs_A_passenger_hours"]
    stops = res["routes"]["recommended"]["stops"]
    assert stops[0]["name"].startswith("Peine") and stops[-1]["name"].startswith("Wolfsburg")
    assert all(51.5 < s["lat"] < 53.5 and 9.0 < s["lon"] < 11.5 for s in stops)          # corridor coordinates
    assert res["routes"]["original"]["stops"] and res["disruption"]["delay_min"] == 30
    assert res["data_labels"]["synthetic"] and res["affected_connections"]["missed_connections_count"] >= 0

    ok = api.post(f"/api/v1/runs/{d['run_id']}/approve", headers=H, json={"operator": "dispatcher-1", "comment": "ok"})
    assert ok.status_code == 201, ok.text
    dec = ok.json()
    assert dec["decision"] == "approved" and "No railway operation was executed" in dec["note"]
    assert len(dec["recommendation_sha256"]) == 64
    for path in ("approve", "reject"):                                       # decisions are final
        r = api.post(f"/api/v1/runs/{d['run_id']}/{path}", headers=H, json={"operator": "dispatcher-2"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "INVALID_STATE_TRANSITION"
    run = api.get(f"/api/v1/runs/{d['run_id']}", headers=H).json()
    assert run["approval_state"] == "approved" and [x["decision"] for x in run["decisions"]] == ["approved"]
    with psycopg.connect(corridor_url) as conn:                             # audit history is append-only
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE ops.approval_decision SET operator = 'x' WHERE run_id = %s", (d["run_id"],))
    with psycopg.connect(corridor_url) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM ops.approval_decision WHERE run_id = %s", (d["run_id"],))


def test_result_is_409_until_completed_and_resume_only_after_clarification(api):
    d = api.post("/api/v1/disruptions", headers=H, json=event()).json()
    wait_run(api, d["run_id"])
    r = api.post(f"/api/v1/runs/{d['run_id']}/resume", headers=H, json={"answer": "07:23"})
    assert r.status_code == 409                                              # RECOMMENDED cannot be resumed


def test_clarification_resumes_from_persistent_checkpoint(api):
    d = api.post("/api/v1/disruptions", headers=H, json=event(departure_time="07:24")).json()
    run = wait_run(api, d["run_id"])
    assert run["final_status"] == "NEEDS_CLARIFICATION", run
    res = api.get(f"/api/v1/runs/{d['run_id']}/result", headers=H).json()
    assert res["clarification"]["question"]
    assert api.post(f"/api/v1/runs/{d['run_id']}/approve", headers=H, json={"operator": "op"}).status_code == 409
    r = api.post(f"/api/v1/runs/{d['run_id']}/resume", headers=H, json={"answer": "The 07:23 train."})
    assert r.status_code == 202 and r.json()["attempt"] == 2
    run = wait_run(api, d["run_id"])
    assert run["final_status"] == "RECOMMENDED" and run["attempt"] == 2 and run["thread_id"] == r.json()["thread_id"]


# ---------------------------------------------------------------- concurrency and recovery (stub execution)
def _stub(final_status="ESCALATED_HUMAN_REVIEW", delay=0.0, log=None):
    lock, active = threading.Lock(), [0]

    def execute(run, ev):
        with lock:
            active[0] += 1
            if log is not None:
                log.append(active[0])
        time.sleep(delay)
        with lock:
            active[0] -= 1
        result = {"run_id": str(run["id"]), "final_status": final_status, "llm_mode": "mock", "data_labels": {},
                  "disruption": None, "affected_connections": None, "strategies": [], "recommendation": None,
                  "verification": None, "routes": {"original": None, "recommended": None, "alternatives": []},
                  "clarification": None, "message": "stub"}
        return final_status, result, None, None
    return execute


def test_escalated_run_can_be_rejected_but_never_approved(corridor_url, tmp_path):
    with client(corridor_url, tmp_path, execute=_stub()) as c:
        wait_ready(c)
        d = c.post("/api/v1/disruptions", headers=H, json=event()).json()
        assert wait_run(c, d["run_id"])["approval_state"] == "pending"
        r = c.post(f"/api/v1/runs/{d['run_id']}/approve", headers=H, json={"operator": "op"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "INVALID_STATE_TRANSITION"
        r = c.post(f"/api/v1/runs/{d['run_id']}/reject", headers=H, json={"operator": "op", "comment": "unsafe"})
        assert r.status_code == 201 and r.json()["decision"] == "rejected"


def test_concurrent_identical_posts_create_exactly_one_run(corridor_url, tmp_path):
    with client(corridor_url, tmp_path, execute=_stub()) as c:
        wait_ready(c)
        e = event()
        with cf.ThreadPoolExecutor(8) as pool:
            codes = list(pool.map(lambda _: c.post("/api/v1/disruptions", headers=H, json=e), range(8)))
        assert sorted(r.status_code for r in codes) == [200] * 7 + [202]
        assert len({r.json()["run_id"] for r in codes}) == 1
        wait_run(c, codes[0].json()["run_id"])
    with psycopg.connect(corridor_url) as conn:
        n = conn.execute("SELECT count(*) FROM ops.agent_run r JOIN ops.disruption_event e ON e.id = r.disruption_id "
                         "WHERE e.event_id = %s", (e["event_id"],)).fetchone()[0]
    assert n == 1


def test_bounded_concurrency(corridor_url, tmp_path):
    seen: list[int] = []
    with client(corridor_url, tmp_path, execute=_stub(delay=0.4, log=seen), max_concurrent_runs=2) as c:
        wait_ready(c)
        ids = [c.post("/api/v1/disruptions", headers=H, json=event()).json()["run_id"] for _ in range(6)]
        assert c.get("/health").status_code == 200                           # API stays responsive
        assert all(wait_run(c, i)["status"] == "completed" for i in ids)
        assert c.app.state.runner.max_running_seen <= 2 and max(seen) <= 2 and len(seen) == 6


def test_crash_recovery_requeues_interrupted_runs(corridor_url, tmp_path):
    repo = Repository(corridor_url)
    repo.open()
    try:
        _, d = repo.create_event_and_run(event(), llm_mode="mock",
                                         input_text="The 07:23 train from Peine is delayed by 30 minutes. "
                                                    "Find a recovery strategy for passengers travelling to Wolfsburg.")
        assert repo.claim_run(d["run_id"])["status"] == "running"           # the process "died" here
    finally:
        repo.close()
    with client(corridor_url, tmp_path) as c:                                # restart: recovery on startup
        wait_ready(c)
        run = wait_run(c, d["run_id"])
    assert run["status"] == "completed" and run["final_status"] == "RECOMMENDED"
