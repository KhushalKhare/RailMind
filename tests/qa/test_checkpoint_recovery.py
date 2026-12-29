"""Persistent checkpointing: resume after NEEDS_CLARIFICATION across a simulated process restart (graph level,
real PostgresSaver), and API restart recovery (no run is left queued/running forever)."""
from __future__ import annotations

import psycopg
import pytest
from psycopg.rows import dict_row

from qa_support import (SERVICE_DATE, TERMINAL_RUN, api_client, corridor_url, event, no_real_groq_key,  # noqa: F401
                        post_event, uid, wait_run)

pytestmark = pytest.mark.integration
SCHEMA = "qa_checkpoint"          # own schema in the QA database only
CONTEXT = ("resolve_disruption_context", {"origin": "Peine", "departure_from": "07:23", "destination": "Wolfsburg",
                                          "kind": "delay", "delay_min": 30})
WINDOW = ("resolve_disruption_context", {"origin": "Peine", "departure_from": "07:00", "departure_to": "08:00",
                                         "destination": "Wolfsburg", "kind": "delay", "delay_min": 30})


def _saver_conn(url):
    return psycopg.connect(url, autocommit=True, prepare_threshold=0, row_factory=dict_row,
                           options=f"-c search_path={SCHEMA}")


def _graph(url, items, conn):
    from langgraph.checkpoint.postgres import PostgresSaver
    from mock_provider import MockProvider

    from railmind.agent.graph import build_graph
    from railmind.agent.llm import GroqClient

    prov = MockProvider(items)
    llm = GroqClient("mock-offline-key", "openai/gpt-oss-120b", client=prov.sdk, sleep=lambda s: None)
    return build_graph(llm, url, checkpointer=PostgresSaver(conn)), llm, prov


def test_clarification_resumes_from_postgres_checkpoint_after_restart(corridor_url, tmp_path):
    from langgraph.checkpoint.postgres import PostgresSaver
    from mock_provider import last_tool

    from railmind.agent.graph import run_turn

    with psycopg.connect(corridor_url, autocommit=True) as c:
        c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        c.execute(f"CREATE SCHEMA {SCHEMA}")
    with _saver_conn(corridor_url) as conn:
        PostgresSaver(conn).setup()

    def ask(body):
        assert last_tool(body)["status"] == "AMBIGUOUS"
        return ("request_clarification", {"question": "Which train?", "missing_fields": ["departure_time"]})

    def submit_best(body):
        r = last_tool(body)
        return ("submit_recommendation", {"strategy": r["data"]["ranking"][0], "rationale": "Best ranked.",
                                          "simulation_result_id": r["result_id"]})

    # process 1: ambiguous request -> NEEDS_CLARIFICATION, state persisted
    with _saver_conn(corridor_url) as conn:
        graph, llm, _ = _graph(corridor_url, [WINDOW, ask], conn)
        ans1 = run_turn(graph, llm, corridor_url, "A train from Peine is 30 minutes late; passengers to Wolfsburg.",
                        service_date=SERVICE_DATE, log_path=tmp_path / "runs.jsonl")
    assert ans1["final_status"] == "NEEDS_CLARIFICATION"
    with psycopg.connect(corridor_url) as c:
        n = c.execute(f"SELECT count(*) FROM {SCHEMA}.checkpoints WHERE thread_id = %s",
                      (ans1["thread_id"],)).fetchone()[0]
    assert n >= 1, "no persistent checkpoint written"

    # process 2 (restart): new connection, new saver, new graph, same thread id
    with _saver_conn(corridor_url) as conn:
        graph, llm, prov = _graph(corridor_url, [CONTEXT, ("analyse_disruption", {}),
                                                 ("simulate_recovery_strategies", {}), submit_best], conn)
        ans2 = run_turn(graph, llm, corridor_url, "The 07:23 one.", service_date=SERVICE_DATE,
                        thread_id=ans1["thread_id"], log_path=tmp_path / "runs.jsonl")
    assert ans2["final_status"] == "RECOMMENDED", ans2.get("errors")
    assert ans2["thread_id"] == ans1["thread_id"]
    assert ans2["recommendation"]["verification"]["verdict"] == "PASS"
    first = prov.requests[0]["messages"]                      # the restarted process saw the earlier turn
    assert any(m["role"] == "tool" and "AMBIGUOUS" in m["content"] for m in first)
    assert first[-1] == {"role": "user", "content": "The 07:23 one."}


def test_api_restart_leaves_no_run_stuck(corridor_url):
    """Post an event and shut the API down immediately; a new API process must bring the run to a terminal
    state (finish it, or mark it failed), never leave it queued/running forever."""
    ev = event(event_id=uid("qa-restart"))
    with api_client(corridor_url) as c1:
        r = post_event(c1, ev)
        assert r.status_code == 202, r.text
        run_id = r.json()["run_id"]
    with api_client(corridor_url) as c2:
        run = wait_run(c2, run_id, timeout_s=90)
        assert run["status"] in TERMINAL_RUN
        if run["status"] == "completed":
            assert run["final_status"] == "RECOMMENDED", run
        else:
            assert run["error"] and run["error"]["code"], run


def test_api_resume_after_clarification_continues_same_thread(corridor_url):
    """An event whose departure matches no train ends NEEDS_CLARIFICATION (approval not applicable); resume with
    the operator's answer continues the same thread from the persistent checkpoint and reaches RECOMMENDED."""
    with api_client(corridor_url) as c:
        r = post_event(c, event(event_id=uid("qa-clarify"), departure_time="03:07"))
        assert r.status_code == 202, r.text
        run = wait_run(c, r.json()["run_id"])
        assert run["final_status"] == "NEEDS_CLARIFICATION", run
        assert run["approval_state"] == "not_applicable"
        res = c.get(f"/api/v1/runs/{run['id']}/result").json()
        assert res["clarification"] and res["clarification"]["question"] and res["recommendation"] is None
        rr = c.post(f"/api/v1/runs/{run['id']}/approve", json={"operator": "qa"})
        assert rr.status_code == 409 and rr.json()["error"]["code"] == "INVALID_STATE_TRANSITION"
        resumed = c.post(f"/api/v1/runs/{run['id']}/resume", json={"answer": "The 07:23 train."})
        assert resumed.status_code == 202, resumed.text
        assert resumed.json()["thread_id"] == run["thread_id"] and resumed.json()["attempt"] == 2
        done = wait_run(c, run["id"])
        assert done["final_status"] == "RECOMMENDED" and done["thread_id"] == run["thread_id"], done
        assert done["approval_state"] == "pending"
        again = c.post(f"/api/v1/runs/{run['id']}/resume", json={"answer": "07:23"})
        assert again.status_code == 409 and again.json()["error"]["code"] == "INVALID_STATE_TRANSITION"
