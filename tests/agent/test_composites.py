"""Composite tools (optimized toolset): happy path, partial failures, checkpoint resume, strategy
comparison in verification, and grounding of passenger numbers. Real groq SDK via a mocked transport;
tools on the corridor fixture. The scripted "model" decides from the previous tool result."""
import datetime as dt
import json
import sys

import psycopg
import pytest

from conftest import make_zip
from railmind.agent.graph import build_graph, run_turn
from railmind.agent.llm import GroqClient
from railmind.agent.registry import TOOLSETS
from railmind.baseline import BaselineRequest, run_baseline
from railmind.config import PROJECT_ROOT
from railmind.ingest.loader import ingest
from railmind.tools.timetable import _load

sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "eval"))
from mock_provider import MockProvider, last_tool  # noqa: E402

pytestmark = pytest.mark.integration
D = dt.date(2027, 1, 7)
PROMPT = "The 07:23 train from Peine is delayed by 30 minutes. Find a recovery strategy for passengers to Wolfsburg."
CONTEXT = ("resolve_disruption_context", {"origin": "Peine", "departure_from": "07:23", "destination": "Wolfsburg",
                                          "kind": "delay", "delay_min": 30})
ANALYSE = ("analyse_disruption", {})
SIMULATE = ("simulate_recovery_strategies", {})


def submit_best(body):
    r = last_tool(body)
    return ("submit_recommendation", {"strategy": r["data"]["ranking"][0], "rationale": "Best ranked.",
                                      "simulation_result_id": r["result_id"]})


@pytest.fixture(scope="module")
def url(migrated_db, tmp_path_factory):
    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("TRUNCATE railmind.dataset_version, railmind.ingestion_run, railmind.active_dataset "
                     "RESTART IDENTITY CASCADE")
    _load.cache_clear()
    ingest(make_zip(tmp_path_factory.mktemp("z") / "c.zip"), migrated_db)
    yield migrated_db
    _load.cache_clear()


def run(url, items, tmp_path, prompt=PROMPT, graph=None, thread_id=None, prov=None):
    prov = prov or MockProvider(items)
    llm = GroqClient("mock-offline-key", "openai/gpt-oss-120b", client=prov.sdk, sleep=lambda s: None)
    graph = graph or build_graph(llm, url)
    ans = run_turn(graph, llm, url, prompt, service_date=D, thread_id=thread_id, log_path=tmp_path / "runs.jsonl")
    return ans, prov, graph


def test_composite_path_reaches_verified_recommendation_in_four_rounds(url, tmp_path):
    ans, prov, _ = run(url, [CONTEXT, ANALYSE, SIMULATE, submit_best], tmp_path)
    assert ans["final_status"] == "RECOMMENDED", ans.get("errors")
    rec = ans["recommendation"]
    assert rec["verification"]["verdict"] == "PASS"
    checks = {c["check"] for c in ans["verification"]["checks"]}
    assert {"strategies_compared", "best_ranked_strategy"} <= checks
    m = ans["metrics"]
    assert m["llm_calls"] == 4 and m["composite_calls"] == 3
    assert m["tool_operations"] == 4 + 2 + 1        # stations x2, departures, define | affected, routes | simulate
    offered = [t["function"]["name"] for t in prov.requests[0]["tools"]]
    assert offered == TOOLSETS["optimized"]
    # no degradation: same strategy and same journey as the deterministic baseline
    base = run_baseline(url, BaselineRequest(service_date=D, origin="Peine", destination="Wolfsburg",
                                             departure_time="07:23", disruption_kind="delay", delay_min=30))
    assert rec["strategy"] == base["recommendation"]["strategy"]
    assert rec["journey"]["arrival"] == base["recommendation"]["journey"]["arrival"]


def test_compact_responses_keep_detail_in_backend(url, tmp_path):
    ans, prov, graph = run(url, [CONTEXT, ANALYSE, SIMULATE, submit_best], tmp_path)
    tool_msgs = [m["content"] for m in prov.requests[-1]["messages"] if m["role"] == "tool"]
    sent = " ".join(tool_msgs)
    assert "_journeys" not in sent and '"groups"' not in sent and "board_platform_stop" not in sent
    analyse = json.loads(tool_msgs[1])
    assert analyse["data"]["routes"] and all(r["journey_id"].startswith("j_") for r in analyse["data"]["routes"])
    state = graph.get_state({"configurable": {"thread_id": ans["thread_id"]}}).values
    for r in analyse["data"]["routes"]:             # evidence ids resolve to full journeys in state
        assert state["candidate_routes"][r["journey_id"]]["legs"]
    sim_id = json.loads(tool_msgs[2])["result_id"]
    assert "_journeys" in json.dumps(state["simulation_results"][sim_id]["data"])    # kept for verification
    assert max(len(t) for t in tool_msgs) < 2500


def test_partial_failure_keeps_completed_steps(url, tmp_path):
    # routing finds nothing after the last service, but the affected connections are still stored
    items = [CONTEXT, ("analyse_disruption", {"earliest_departure": "29:00"}), SIMULATE, submit_best]
    ans, prov, graph = run(url, items, tmp_path)
    partial = json.loads([m for m in prov.requests[2]["messages"] if m["role"] == "tool"][-1]["content"])
    assert partial["status"] == "NO_RESULT"
    assert partial["data"]["steps"] == [["find_affected_connections", "OK"], ["find_alternative_routes", "NO_RESULT"]]
    assert partial["data"]["affected"]["count"] > 0
    state = graph.get_state({"configurable": {"thread_id": ans["thread_id"]}}).values
    assert state["affected_connections"]["missed_connections_count"] == partial["data"]["affected"]["count"]
    assert ans["final_status"] == "RECOMMENDED"        # the agent can still continue autonomously


def test_unknown_destination_name_is_reported_per_step(url, tmp_path):
    items = [("resolve_disruption_context", {**CONTEXT[1], "destination": "Atlantis Hbf"}),
             ("report_unknown", {"reason": "destination not found"})]
    ans, prov, _ = run(url, items, tmp_path)
    r = last_tool(prov.requests[1])
    assert r["status"] == "NOT_FOUND" and r["data"]["steps"] == [["resolve_station", "OK"],
                                                                 ["resolve_station", "NOT_FOUND"]]
    assert ans["final_status"] == "UNKNOWN" and ans["disruption"] is None


def test_invalid_station_id_through_composite_is_escalated_not_no_route(url, tmp_path):
    items = [CONTEXT, ("analyse_disruption", {"destination_station_id": "some_id_wolf"}),
             ("report_unknown", {"reason": "No route exists."})]
    ans, prov, _ = run(url, items, tmp_path)
    assert last_tool(prov.requests[2])["status"] == "UNKNOWN_STATION"
    assert ans["final_status"] == "ESCALATED_HUMAN_REVIEW"


def test_ambiguous_train_then_clarification_resumes_from_checkpoint(url, tmp_path):
    window = ("resolve_disruption_context", {"origin": "Peine", "departure_from": "07:00", "departure_to": "08:00",
                                             "destination": "Wolfsburg", "kind": "delay", "delay_min": 30})

    def ask(body):
        r = last_tool(body)
        assert r["status"] == "AMBIGUOUS" and len(r["data"]["trains"]) > 1
        return ("request_clarification", {"question": "Which train?", "missing_fields": ["departure_time"]})

    prov = MockProvider([window, ask, CONTEXT, ANALYSE, SIMULATE, submit_best])
    ans1, _, graph = run(url, None, tmp_path, prompt="A train from Peine is 30 minutes late; passengers to "
                                                     "Wolfsburg.", prov=prov)
    assert ans1["final_status"] == "NEEDS_CLARIFICATION" and ans1["disruption"] is None
    ans2, _, _ = run(url, None, tmp_path, prompt="The 07:23 one.", graph=graph, thread_id=ans1["thread_id"], prov=prov)
    assert ans2["final_status"] == "RECOMMENDED" and ans2["thread_id"] == ans1["thread_id"]
    resumed = prov.requests[2]["messages"]           # turn 2 starts from the checkpointed conversation
    assert any(m["role"] == "tool" and "AMBIGUOUS" in m["content"] for m in resumed)
    assert resumed[-1] == {"role": "user", "content": "The 07:23 one."}


def test_lower_ranked_strategy_is_rejected_then_replanned(url, tmp_path):
    def submit_second(body):
        r = last_tool(body)
        return ("submit_recommendation", {"strategy": r["data"]["ranking"][1], "rationale": "x",
                                          "simulation_result_id": r["result_id"]})

    def resubmit_best(body):
        assert "best_ranked_strategy" in body["messages"][-1]["content"]
        return ("submit_recommendation", {"strategy": "B", "rationale": "Best ranked."})

    ans, _, _ = run(url, [CONTEXT, ANALYSE, SIMULATE, submit_second, resubmit_best], tmp_path)
    assert ans["final_status"] == "RECOMMENDED" and ans["recommendation"]["strategy"] == "B"
    assert ans["metrics"]["replans"] == 1


def test_recommendation_without_full_comparison_is_rejected(url, tmp_path):
    items = [CONTEXT, ("simulate_strategy", {"strategies": ["B"], "origin_station_id": "e3z",
                                             "destination_station_id": "bui6"})] \
        + [("submit_recommendation", {"strategy": "B", "rationale": "x"})] * 3
    ans, _, _ = run(url, items, tmp_path)
    assert ans["final_status"] == "ESCALATED_HUMAN_REVIEW"
    assert any(c["check"] == "strategies_compared" and c["verdict"] == "FAIL" for c in ans["verification"]["checks"])


def test_invented_passenger_numbers_are_rejected(url, tmp_path):
    items = [CONTEXT, ("simulate_strategy", {"origin_station_id": "e3z", "destination_station_id": "bui6",
                                             "onboard_held_train": 1}),       # the live incident's invented value
             ("report_unknown", {"reason": "stop"})]
    ans, prov, _ = run(url, items, tmp_path)
    r = last_tool(prov.requests[2])
    assert r["status"] == "INVALID_INPUT" and "do not appear in the user's request" in r["message"]


def test_passenger_numbers_stated_by_the_user_are_accepted(url, tmp_path):
    items = [CONTEXT, ("simulate_strategy", {"origin_station_id": "e3z", "destination_station_id": "bui6",
                                             "onboard_held_train": 240}), ("report_unknown", {"reason": "stop"})]
    ans, prov, _ = run(url, items, tmp_path, prompt=PROMPT + " About 240 passengers are on board.")
    r = last_tool(prov.requests[2])
    assert r["status"] == "OK" and r["data"]["synthetic_demand"]["onboard_held_train"] == 240


def test_composite_simulation_takes_no_hold_or_demand_arguments(url, tmp_path):
    items = [CONTEXT, ("simulate_recovery_strategies", {"max_hold_min": 30}),
             ("simulate_recovery_strategies", {"onboard_held_train": 1}), ("report_unknown", {"reason": "stop"})]
    ans, prov, _ = run(url, items, tmp_path)
    assert "application policy" in last_tool(prov.requests[2])["message"]
    assert last_tool(prov.requests[3])["status"] == "INVALID_INPUT"        # unknown field: forbidden
    assert ans["metrics"]["invalid_tool_args"] == 2
