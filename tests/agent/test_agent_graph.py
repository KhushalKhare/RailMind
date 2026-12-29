"""Agent control flow with a scripted fake LLM (same interface as GroqClient) on the real corridor fixture."""
import datetime as dt
import json
import re

import groq
import httpx
import psycopg
import pytest

from conftest import make_zip
from railmind.agent.graph import Limits, build_graph, run_turn
from railmind.agent.llm import GroqClient, LLMError, LLMResponse
from railmind.ingest.loader import ingest
from railmind.tools.timetable import _load

pytestmark = pytest.mark.integration
D = dt.date(2027, 1, 7)
SECRET = "gsk_TEST_SECRET_never_logged"


@pytest.fixture(scope="module")
def url(migrated_db, tmp_path_factory):
    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("TRUNCATE railmind.dataset_version, railmind.ingestion_run, railmind.active_dataset "
                     "RESTART IDENTITY CASCADE")
    _load.cache_clear()
    ingest(make_zip(tmp_path_factory.mktemp("z") / "c.zip"), migrated_db)
    yield migrated_db
    _load.cache_clear()


def call(name, **args):
    return LLMResponse(content=None, tool_calls=[{"id": f"c_{name}", "name": name, "arguments": json.dumps(args)}],
                       input_tokens=100, output_tokens=20, latency_ms=5.0)


def text(t):
    return LLMResponse(content=t, input_tokens=50, output_tokens=10, latency_ms=5.0)


class FakeLLM:
    model = "openai/gpt-oss-120b"

    def __init__(self, script):
        self.script, self.seen = list(script), []

    def chat(self, messages, tools, **kw):          # kw: deadline (ignored by the fake)
        self.seen.append(messages)
        step = self.script.pop(0)
        return step(messages) if callable(step) else step


def last_tool(messages):
    return json.loads(next(m["content"] for m in reversed(messages) if m["role"] == "tool"))


def run(url, script, tmp_path, *, thread_id=None, graph=None, prompt="RE60 from Peine is 30 min late", **kw):
    llm = FakeLLM(script)
    g = graph or build_graph(llm, url, **kw)
    ans = run_turn(g, llm, url, prompt, service_date=D, thread_id=thread_id, secrets=[SECRET],
                   log_path=tmp_path / "runs.jsonl")
    return ans, g, llm


DELAY30 = [call("resolve_station", query="Peine"),
           call("find_departures", station_id="e3z", time_from="07:20", time_to="07:25"),
           call("define_disruption", kind="delay", trip_id="107le", from_station_id="e3z", delay_min=30)]
SIM = call("simulate_strategy", origin_station_id="e3z", destination_station_id="bui6")


def test_dynamic_tool_path_to_verified_recommendation(url, tmp_path):
    script = DELAY30 + [call("find_affected_connections"), SIM,
                        call("submit_recommendation", strategy="B",
                             rationale="Rerouting via Lehrte arrives at 06:00, the best option.")]
    ans, _, llm = run(url, script, tmp_path)
    assert ans["final_status"] == "RECOMMENDED"
    rec = ans["recommendation"]
    assert rec["strategy"] == "B" and rec["verification"]["verdict"] == "PASS"
    # numbers come from tool results, not from the LLM text ("06:00" is ignored)
    assert rec["journey"]["arrival"] == "08:43:00" and rec["od_group"]["actual_arrival"] == "08:43:00"
    assert "06:00" in rec["agent_rationale_unverified"] and "06:00" not in json.dumps(rec["journey"])
    m = ans["metrics"]
    assert m["tools_called"] == ["resolve_station", "find_departures", "define_disruption",
                                 "find_affected_connections", "simulate_strategy", "submit_recommendation"]
    assert m["llm_calls"] == 6 and m["token_usage"] == {"input": 600, "output": 120, "total": 720}
    assert m["estimated_cost"]["status"] == "ESTIMATED" and m["estimated_cost"]["usd"] > 0
    log = (tmp_path / "runs.jsonl").read_text(encoding="utf-8")
    rec_log = json.loads(log.splitlines()[-1])
    assert {"request_id", "thread_id", "dataset_id", "model", "token_usage", "latency_ms"} <= set(rec_log)
    assert SECRET not in log and SECRET not in json.dumps(llm.seen)
    assert ans["data_labels"]["synthetic"] and ans["strategies"]["A"]["applicable"]


def test_other_path_routes_then_validates_by_journey_id(url, tmp_path):
    def validate_first(messages):
        jid = last_tool(messages)["data"]["journeys"][0]["journey_id"]
        return call("validate_route", journey_id=jid)

    script = DELAY30 + [call("find_alternative_routes", origin_station_id="e3z", destination_station_id="bui6",
                             earliest_departure="07:23"),
                        validate_first,
                        call("report_unknown", reason="user only asked for options")]
    ans, _, llm = run(url, script, tmp_path)
    assert ans["final_status"] == "UNKNOWN"
    assert last_tool(llm.seen[-1])["data"]["verdict"] == "PASS"
    assert "recommendation" not in ans


def test_clarification_then_resume_same_thread(url, tmp_path):
    turn1 = [call("resolve_station", query="Hannover"),
             call("find_departures", station_id="23r3", time_from="07:00", time_to="08:00"),
             call("request_clarification", question="Which train from Hannover?", missing_fields=["train"])]
    ans1, g, llm = run(url, turn1, tmp_path, prompt="A train from Hannover is delayed by 10 minutes")
    assert ans1["final_status"] == "NEEDS_CLARIFICATION" and "Which train" in ans1["clarification"]["question"]
    llm.script = DELAY30 + [SIM, call("submit_recommendation", strategy="B", rationale="ok")]
    thread = ans1["thread_id"]
    ans2 = run_turn(g, llm, url, "Sorry: the RE60 from Peine at 07:23, 30 min late, to Wolfsburg",
                    service_date=D, thread_id=thread, log_path=tmp_path / "runs.jsonl")
    assert ans2["final_status"] == "RECOMMENDED" and ans2["thread_id"] == thread
    assert any("A train from Hannover" in m.get("content", "") for m in llm.seen[-1])   # history kept


def test_invalid_tool_arguments_are_returned_to_the_llm(url, tmp_path):
    script = [call("find_departures", station_id="e3z", time_from="7 o'clock", time_to="08:00"),
              call("report_unknown", reason="cannot parse")]
    ans, _, llm = run(url, script, tmp_path)
    assert last_tool(llm.seen[-1])["status"] == "INVALID_INPUT"
    assert ans["final_status"] == "UNKNOWN" and ans["metrics"]["invalid_tool_args"] == 1


def test_too_many_invalid_arguments_stops_with_error(url, tmp_path):
    ans, _, _ = run(url, [call("get_train_schedule")] * 4, tmp_path)
    assert ans["final_status"] == "ERROR" and "too many invalid tool calls" in ans["errors"]


def test_tool_needing_disruption_before_definition_is_an_input_error(url, tmp_path):
    ans, _, llm = run(url, [call("find_affected_connections"), call("report_unknown", reason="x")], tmp_path)
    assert last_tool(llm.seen[-1])["status"] == "INVALID_INPUT"


def test_groq_failure_retries_then_error(url, tmp_path):
    class Down:
        class chat:
            class completions:
                calls = 0

                @classmethod
                def create(cls, **kw):
                    cls.calls += 1
                    resp = httpx.Response(503, request=httpx.Request("POST", "https://api.example/x"))
                    raise groq.InternalServerError("unavailable", response=resp, body=None)

    llm = GroqClient(SECRET, "openai/gpt-oss-120b", client=Down, sleep=lambda s: None)
    g = build_graph(llm, url)
    ans = run_turn(g, llm, url, "x", service_date=D, secrets=[SECRET], log_path=tmp_path / "runs.jsonl")
    assert ans["final_status"] == "ERROR" and ans["metrics"]["llm_retries"] == 3
    assert Down.chat.completions.calls == 4
    assert "recommendation" not in ans and SECRET not in (tmp_path / "runs.jsonl").read_text(encoding="utf-8")


def test_execution_limit(url, tmp_path):
    ans, _, _ = run(url, [call("resolve_station", query="Peine")] * 20, tmp_path)
    assert ans["final_status"] == "LIMIT_REACHED" and ans["metrics"]["llm_calls"] == Limits().max_llm_calls


def test_time_limit(url, tmp_path):
    ans, _, _ = run(url, [call("resolve_station", query="Peine")] * 5, tmp_path,
                    limits=Limits(max_seconds=0.0))
    assert ans["final_status"] == "LIMIT_REACHED" and ans["metrics"]["llm_calls"] == 0


def test_verification_fail_replans_then_escalates(url, tmp_path):
    cancel = [call("resolve_station", query="Peine"),
              call("define_disruption", kind="cancellation", trip_id="107le", from_station_id="e3z"), SIM]
    submit_c = call("submit_recommendation", strategy="C", rationale="hold the connection")
    ans, _, llm = run(url, cancel + [submit_c] * 3, tmp_path)
    assert ans["final_status"] == "ESCALATED_HUMAN_REVIEW"
    assert ans["metrics"]["replans"] == 2 and "recommendation" not in ans
    assert ans["verification"]["verdict"] == "FAIL"
    assert sum("Verification FAILED" in m.get("content", "") for m in llm.seen[-1]) == 2


def test_submit_before_simulation_fails_verification_then_recovers(url, tmp_path):
    script = DELAY30 + [call("submit_recommendation", strategy="B", rationale="guess"), SIM,
                        call("submit_recommendation", strategy="B", rationale="now simulated")]
    ans, _, llm = run(url, script, tmp_path)
    assert ans["final_status"] == "RECOMMENDED" and ans["metrics"]["replans"] == 1
    assert any(re.search("simulation_available", m.get("content", "")) for m in llm.seen[-1])


def test_plain_text_is_nudged_then_unknown(url, tmp_path):
    ans, _, llm = run(url, [text("The train will be fine."), text("Really.")], tmp_path)
    assert ans["final_status"] == "UNKNOWN" and ans["metrics"]["llm_calls"] == 2
    ans, _, _ = run(url, [text("Let me think."), call("report_unknown", reason="no data")], tmp_path)
    assert ans["final_status"] == "UNKNOWN" and ans["metrics"]["tools_called"] == ["report_unknown"]


def test_invalid_service_date_needs_no_llm(url, tmp_path):
    llm = FakeLLM([])
    ans = run_turn(build_graph(llm, url), llm, url, "x", service_date=dt.date(2027, 6, 1),
                   log_path=tmp_path / "runs.jsonl")
    assert ans["final_status"] == "INVALID_INPUT" and llm.seen == []


# ---- BUG-006 regression: live failure sequence of day2-live-002 (req_3260a6fb) ---------------------
def test_out_of_range_hold_is_returned_to_llm_and_run_recovers(url, tmp_path):
    """Local path: a max_hold_min argument that reaches the tools node is rejected with INVALID_INPUT
    (hold is application policy, hard limit 15) and the corrected call leads to a verified
    recommendation. The provider-side 400 path is covered in test_provider_recovery.py."""
    def corrected(messages):
        err = last_tool(messages)
        assert err["status"] == "INVALID_INPUT" and "15" in err["message"]
        return SIM

    script = DELAY30 + [call("find_affected_connections"),
                        call("find_alternative_routes", origin_station_id="e3z", destination_station_id="bui6",
                             earliest_departure="07:53"),
                        call("simulate_strategy", origin_station_id="e3z", destination_station_id="bui6",
                             max_hold_min=30, strategies=["A", "B", "C"]),
                        corrected,
                        call("submit_recommendation", strategy="B", rationale="Rerouting.")]
    ans, _, _ = run(url, script, tmp_path)
    assert ans["final_status"] == "RECOMMENDED", ans.get("errors")
    assert ans["recommendation"]["verification"]["verdict"] == "PASS"
    m = ans["metrics"]
    assert m["invalid_tool_args"] == 1 and m["tools_called"].count("simulate_strategy") == 2
    rec_log = json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    bad = [t for t in rec_log["tool_trace"] if t["status"] == "INVALID_ARGS"]
    assert bad == [{"tool": "simulate_strategy", "status": "INVALID_ARGS",
                    "args": {"origin_station_id": "e3z", "destination_station_id": "bui6",
                             "max_hold_min": 30, "strategies": ["A", "B", "C"]}}]
    assert rec_log["llm_retry_reasons"] == [] and SECRET not in json.dumps(rec_log)


def test_provider_tool_validation_error_is_terminal_but_identifiable(url, tmp_path):
    """Fallback path: if the provider still rejects a tool call, the run ends in ERROR (never fabricated)
    and the error and retry reasons are recorded."""
    def provider_reject(messages):
        raise LLMError("PROVIDER_TOOL_VALIDATION: BadRequestError: ...", retryable=False, retries=1,
                       retry_reasons=["RateLimitError:429"])

    ans, _, _ = run(url, DELAY30 + [provider_reject], tmp_path)
    assert ans["final_status"] == "ERROR"
    assert any(e.startswith("LLM: PROVIDER_TOOL_VALIDATION") for e in ans["metrics"]["errors"])
    assert ans["metrics"]["llm_retry_reasons"] == ["RateLimitError:429"] and ans["metrics"]["llm_retries"] == 1


# ---- BUG-008 regression: invented station id (live req_8502fa66) ----------------------------------
def test_agent_corrects_after_unknown_station(url, tmp_path):
    def resolve_after_feedback(messages):
        res = last_tool(messages)
        assert res["status"] == "UNKNOWN_STATION" and "resolve_station" in res["message"]
        return call("resolve_station", query="Wolfsburg")

    def route_with_resolved_id(messages):
        sid = last_tool(messages)["data"]["station"]["station_id"]
        return call("find_alternative_routes", origin_station_id="e3z", destination_station_id=sid,
                    earliest_departure="07:53")

    script = DELAY30 + [call("find_affected_connections"),
                        call("find_alternative_routes", origin_station_id="e3z",
                             destination_station_id="some_id_wolf", earliest_departure="07:53"),
                        resolve_after_feedback, route_with_resolved_id, SIM,
                        call("submit_recommendation", strategy="B", rationale="Rerouting.")]
    ans, _, _ = run(url, script, tmp_path)
    assert ans["final_status"] == "RECOMMENDED" and ans["recommendation"]["verification"]["verdict"] == "PASS"
    rec_log = json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    routes = [t for t in rec_log["tool_trace"] if t["tool"] == "find_alternative_routes"]
    assert [t["status"] for t in routes] == ["UNKNOWN_STATION", "OK"]
    assert routes[1]["args"]["destination_station_id"] == "bui6"
    assert any("UNKNOWN_STATION" in e for e in ans["metrics"]["errors"])


def test_no_route_conclusion_on_unresolved_unknown_station_is_escalated(url, tmp_path):
    script = DELAY30 + [call("find_alternative_routes", origin_station_id="e3z",
                             destination_station_id="some_id_wolf", earliest_departure="07:53"),
                        call("report_unknown", reason="No alternative route to Wolfsburg exists.")]
    ans, _, _ = run(url, script, tmp_path)
    assert ans["final_status"] == "ESCALATED_HUMAN_REVIEW"
    assert any("unresolved UNKNOWN_STATION in find_alternative_routes" in e for e in ans["errors"])
    assert "recommendation" not in ans


def test_genuine_no_route_may_still_end_unknown(url, tmp_path):
    script = DELAY30 + [call("find_alternative_routes", origin_station_id="e3z", destination_station_id="bui6",
                             earliest_departure="29:00"),
                        call("report_unknown", reason="No journey after the last service.")]
    ans, _, _ = run(url, script, tmp_path)
    assert ans["final_status"] == "UNKNOWN"
