"""End-to-end mocked MVP workflow on the reference scenario (golden G01):

SIMULATED event "RE60 07:23 Peine +30 min, passengers to Wolfsburg" on 2027-01-07 -> POST -> validated and
persisted -> duplicate refused -> automatic agent run (mock LLM) -> affected connections -> alternatives ->
strategies A/B/C simulated -> recommendation verified -> independently re-checked against the deterministic
baseline (no LLM) -> operator approves -> audit record in ops.approval_decision."""
from __future__ import annotations

import psycopg
import pytest

from qa_support import (SERVICE_DATE, client, corridor_url, event, no_real_groq_key, post_event, uid,  # noqa: F401
                        wait_run)

pytestmark = pytest.mark.integration


def hhmm(t: str) -> str:
    return t[:5]


def test_peine_wolfsburg_end_to_end(client, corridor_url):
    from railmind.baseline import BaselineRequest, run_baseline

    ev = event(event_id=uid("qa-e2e-peine"))
    # 1-3: arrives, validated, persisted; duplicate does not start a second run
    r = post_event(client, ev)
    assert r.status_code == 202, r.text
    d = r.json()
    assert post_event(client, ev).json()["run_id"] == d["run_id"]
    with psycopg.connect(corridor_url) as conn:
        stored = conn.execute("SELECT payload, data_class FROM ops.disruption_event WHERE event_id = %s",
                              (ev["event_id"],)).fetchone()
    assert stored and stored[1] == "simulated" and stored[0]["origin"] == "Peine"

    # 4: triggered automatically (no further call needed)
    run = wait_run(client, d["run_id"])
    assert run["status"] == "completed" and run["final_status"] == "RECOMMENDED", run
    assert run["llm_mode"] == "mock" and run["approval_state"] == "pending"

    res = client.get(f"/api/v1/runs/{d['run_id']}/result").json()
    # 5: affected connections
    assert res["disruption"]["delay_min"] == 30 and res["disruption"]["from_station"].startswith("Peine")
    assert res["affected_connections"]["missed_connections_count"] >= 1
    # 6/7: alternatives and simulated strategies
    by = {s["strategy"]: s for s in res["strategies"]}
    assert set(by) == {"A", "B", "C"}
    assert res["routes"]["recommended"] and len(res["routes"]["recommended"]["stops"]) >= 2
    for stop in res["routes"]["recommended"]["stops"]:
        assert 51.5 < stop["lat"] < 53.0 and 9.5 < stop["lon"] < 11.5       # pilot corridor, REAL coordinates
    # 8: verified
    rec = res["recommendation"]
    assert rec["verification"]["verdict"] == "PASS"
    assert rec["verification"]["checks_passed"] == rec["verification"]["checks_total"] > 0
    assert res["verification"]["verdict"] == "PASS"
    assert all(c["verdict"] == "PASS" for c in res["verification"]["checks"])
    assert len(res["verification"]["checks"]) == rec["verification"]["checks_total"]
    best = min((s for s in res["strategies"] if s["applicable"]),
               key=lambda s: (s["stranded_passengers"], s["total_passenger_hours"]))
    assert rec["strategy"] == best["strategy"]
    assert rec["passenger_hours_saved_vs_A"] == pytest.approx(
        by["A"]["total_passenger_hours"] - by[rec["strategy"]]["total_passenger_hours"], abs=0.11)

    # independent re-check: deterministic baseline on the same dataset, no LLM involved
    base = run_baseline(corridor_url, BaselineRequest(service_date=SERVICE_DATE, origin="Peine",
                                                      destination="Wolfsburg", departure_time="07:23",
                                                      disruption_kind="delay", delay_min=30))
    assert base["final_status"] == "RECOMMENDED"
    brec = base["recommendation"]
    assert rec["strategy"] == brec["strategy"]
    assert hhmm(rec["journey"]["arrival"]) == hhmm(brec["journey"]["arrival"]) == "08:43"     # BUG-005 oracle
    assert [leg["trip_id"] for leg in rec["journey"]["legs"]] == [leg["trip_id"] for leg in brec["journey"]["legs"]]

    # 10/11: operator decision, persisted in the append-only audit history
    a = client.post(f"/api/v1/runs/{d['run_id']}/approve", json={"operator": "qa-dispatcher", "comment": "e2e"})
    assert a.status_code == 201, a.text
    with psycopg.connect(corridor_url) as conn:
        audit = conn.execute("SELECT decision, operator, comment, recommendation_sha256 FROM ops.approval_decision "
                             "WHERE run_id = %s", (d["run_id"],)).fetchall()
    assert audit == [("approved", "qa-dispatcher", "e2e", a.json()["recommendation_sha256"])]
    final = client.get(f"/api/v1/runs/{d['run_id']}").json()
    assert final["approval_state"] == "approved" and len(final["decisions"]) == 1
    assert client.get(f"/api/v1/disruptions/{d['id']}").json()["status"] == "processed"
