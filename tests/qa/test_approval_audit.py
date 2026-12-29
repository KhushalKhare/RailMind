"""Human approval / rejection, append-only audit history and invalid state transitions."""
from __future__ import annotations

import psycopg
import pytest

from qa_support import (assert_error, client, completed_run, corridor_url, event, no_real_groq_key,  # noqa: F401
                        uid)

pytestmark = pytest.mark.integration
NOTE = "Decision recorded only. No railway operation was executed."
DECISION_FIELDS = {"id", "run_id", "decision", "operator", "comment", "recommendation_sha256", "decided_at", "note"}


def _recommended(client, name: str) -> dict:
    _, run = completed_run(client, event(event_id=uid(name)))
    assert run["final_status"] == "RECOMMENDED", run
    assert run["approval_state"] == "pending", run
    return run


def test_approve_records_decision_and_is_final(client):
    run = _recommended(client, "qa-appr-1")
    r = client.post(f"/api/v1/runs/{run['id']}/approve", json={"operator": "dispatcher-1", "comment": "ok"})
    assert r.status_code == 201, r.text
    d = r.json()
    assert set(d) == DECISION_FIELDS
    assert d["decision"] == "approved" and d["operator"] == "dispatcher-1" and d["comment"] == "ok"
    assert d["run_id"] == run["id"] and d["note"] == NOTE
    assert len(d["recommendation_sha256"]) == 64 and int(d["recommendation_sha256"], 16) >= 0
    after = client.get(f"/api/v1/runs/{run['id']}").json()
    assert after["approval_state"] == "approved" and [x["id"] for x in after["decisions"]] == [d["id"]]
    # both decisions are final
    assert_error(client.post(f"/api/v1/runs/{run['id']}/approve", json={"operator": "dispatcher-2"}), 409,
                 "INVALID_STATE_TRANSITION")
    assert_error(client.post(f"/api/v1/runs/{run['id']}/reject", json={"operator": "dispatcher-2"}), 409,
                 "INVALID_STATE_TRANSITION")
    assert_error(client.post(f"/api/v1/runs/{run['id']}/resume", json={"answer": "07:23"}), 409,
                 "INVALID_STATE_TRANSITION")
    assert len(client.get(f"/api/v1/runs/{run['id']}").json()["decisions"]) == 1


def test_reject_records_decision_and_blocks_approval(client):
    run = _recommended(client, "qa-rej-1")
    r = client.post(f"/api/v1/runs/{run['id']}/reject", json={"operator": "dispatcher-1", "comment": "no"})
    assert r.status_code == 201, r.text
    assert r.json()["decision"] == "rejected" and r.json()["note"] == NOTE
    assert client.get(f"/api/v1/runs/{run['id']}").json()["approval_state"] == "rejected"
    assert_error(client.post(f"/api/v1/runs/{run['id']}/approve", json={"operator": "dispatcher-1"}), 409,
                 "INVALID_STATE_TRANSITION")


def test_resume_is_only_for_needs_clarification(client):
    run = _recommended(client, "qa-resume-bad")
    assert_error(client.post(f"/api/v1/runs/{run['id']}/resume", json={"answer": "x"}), 409,
                 "INVALID_STATE_TRANSITION")


@pytest.mark.parametrize("body", [{}, {"operator": ""}, {"operator": "x" * 65}, {"operator": "op;drop"},
                                  {"operator": "op", "comment": "c" * 501}, {"operator": "op", "extra": 1}])
def test_invalid_approval_bodies_are_422(client, body):
    run = _recommended(client, f"qa-appr-body-{abs(hash(str(body))) % 10_000}")
    assert_error(client.post(f"/api/v1/runs/{run['id']}/approve", json=body), 422, "VALIDATION_ERROR")
    assert client.get(f"/api/v1/runs/{run['id']}").json()["approval_state"] == "pending"


def test_audit_history_is_append_only_in_the_database(client, corridor_url):
    run = _recommended(client, "qa-audit-db")
    assert client.post(f"/api/v1/runs/{run['id']}/approve", json={"operator": "auditor"}).status_code == 201
    with psycopg.connect(corridor_url, autocommit=True) as conn:
        row = conn.execute("SELECT decision, operator FROM ops.approval_decision WHERE run_id = %s",
                           (run["id"],)).fetchone()
        assert row == ("approved", "auditor")
        for sql in ("UPDATE ops.approval_decision SET decision = 'rejected' WHERE run_id = %s",
                    "DELETE FROM ops.approval_decision WHERE run_id = %s"):
            with pytest.raises(psycopg.Error):
                conn.execute(sql, (run["id"],))
        with pytest.raises(psycopg.Error):
            conn.execute("TRUNCATE ops.approval_decision")
        with pytest.raises(psycopg.Error):        # at most one decision per run, even bypassing the API
            conn.execute("INSERT INTO ops.approval_decision (id, run_id, decision, operator, recommendation_sha256) "
                         "VALUES (gen_random_uuid(), %s, 'rejected', 'x', repeat('0', 64))", (run["id"],))
        assert conn.execute("SELECT decision FROM ops.approval_decision WHERE run_id = %s",
                            (run["id"],)).fetchone() == ("approved",)
