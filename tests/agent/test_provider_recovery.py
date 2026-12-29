"""BUG-006 (reopened): provider-side tool-argument rejection, rate limits and deadlines.

Unlike test_agent_graph.py (fake LLM object), these tests drive the REAL groq SDK and GroqClient through
an httpx.MockTransport, so the exact HTTP responses of the live incident (req_e1817d9b) are reproduced
on the wire. No network access, no API key, no cost. Tools run on the corridor fixture (test database).
"""
import datetime as dt
import json
import sys

import groq
import psycopg
import pytest

from conftest import make_zip
from railmind.config import PROJECT_ROOT
from railmind.agent import metrics
from railmind.agent.graph import Limits, build_graph, run_turn
from railmind.agent.llm import GroqClient
from railmind.agent.registry import REGISTRY, tool_schemas
from railmind.cli import render
from railmind.ingest.loader import ingest
from railmind.tools.simulation import HOLD_LIMIT_MAX_MIN, HOLD_POLICY_MIN
from railmind.tools.timetable import _load

sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "eval"))
from mock_provider import MockProvider as _MockProvider, http  # noqa: E402

pytestmark = pytest.mark.integration
D = dt.date(2027, 1, 7)
SECRET = "gsk_TEST_SECRET_never_logged"

# Exact provider error body of the live incident req_e1817d9b (logs/agent_runs.jsonl, 2026-12-29).
INCIDENT_400 = {"error": {
    "message": "Tool call validation failed: tool call validation failed: parameters for tool simulate_strategy "
               "did not match schema: errors: [`/max_hold_min`: maximum: got 30, want 15]",
    "type": "invalid_request_error", "code": "tool_use_failed",
    "failed_generation": '{"name": "simulate_strategy", "arguments": {"origin_station_id":"e3z",'
                         '"destination_station_id":"bui6","max_hold_min":30,"strategies":["C"],'
                         '"onboard_held_train":1}}'}}

# The six tool calls that succeeded before the rejection, with the incident's exact arguments.
INCIDENT_PREFIX = [
    ("resolve_station", {"query": "Peine"}),
    ("find_departures", {"line": "RE60", "station_id": "e3z", "time_from": "07:00", "time_to": "08:00",
                         "towards_station_id": None}),
    ("resolve_station", {"query": "Wolfsburg Hbf"}),
    ("define_disruption", {"delay_min": 30, "from_station_id": "e3z", "kind": "delay", "trip_id": "107le"}),
    ("find_affected_connections", {}),
    ("find_alternative_routes", {"destination_station_id": "bui6", "earliest_departure": "07:23", "max_results": 5,
                                 "max_transfers": 2, "origin_station_id": "e3z"}),
]
SIM_OK = ("simulate_strategy", {"origin_station_id": "e3z", "destination_station_id": "bui6"})
SUBMIT_B = ("submit_recommendation", {"strategy": "B", "rationale": "Rerouting."})
RATE_LIMIT_HEADERS = {"retry-after": "2", "x-ratelimit-remaining-tokens": "0", "x-ratelimit-reset-tokens": "7.6s"}


def MockProvider(items):
    return _MockProvider(items, api_key=SECRET)


@pytest.fixture(scope="module")
def url(migrated_db, tmp_path_factory):
    with psycopg.connect(migrated_db, autocommit=True) as conn:
        conn.execute("TRUNCATE railmind.dataset_version, railmind.ingestion_run, railmind.active_dataset "
                     "RESTART IDENTITY CASCADE")
    _load.cache_clear()
    ingest(make_zip(tmp_path_factory.mktemp("z") / "c.zip"), migrated_db)
    yield migrated_db
    _load.cache_clear()


def run(url, items, tmp_path, limits=Limits(), toolset="granular"):
    """toolset "granular" = the architecture of the live incident (simulate_strategy offered to the model)."""
    prov, sleeps = MockProvider(items), []
    llm = GroqClient(SECRET, "openai/gpt-oss-120b", client=prov.sdk, sleep=sleeps.append)
    ans = run_turn(build_graph(llm, url, limits, toolset=toolset), llm, url, "RE60 from Peine is 30 min late, passengers to Wolfsburg",
                   service_date=D, secrets=[SECRET], log_path=tmp_path / "runs.jsonl")
    return ans, prov, sleeps


def sample(name, **labels):
    return metrics.REGISTRY.get_sample_value(name, labels) or 0.0


def test_mock_reproduces_the_exact_provider_exception():
    prov = MockProvider([http(400, INCIDENT_400)])
    with pytest.raises(groq.BadRequestError) as ei:
        prov.sdk.chat.completions.create(model="m", messages=[], disable_tool_validation=True)
    assert ei.value.status_code == 400 and ei.value.body["error"]["code"] == "tool_use_failed"


def test_exact_incident_recovers_to_verified_recommendation(url, tmp_path):
    att0 = sample("railmind_agent_tool_validation_recovery_total", outcome="attempted")
    ok0 = sample("railmind_agent_tool_validation_recovery_total", outcome="succeeded")
    err0 = sample("railmind_llm_provider_errors_total", kind="tool_use_failed")
    ans, prov, _ = run(url, INCIDENT_PREFIX + [http(400, INCIDENT_400), SIM_OK, SUBMIT_B], tmp_path)

    assert ans["final_status"] == "RECOMMENDED", ans.get("errors")
    assert ans["recommendation"]["verification"]["verdict"] == "PASS"          # independent verification ran
    m = ans["metrics"]
    assert m["provider_tool_rejections"] == 1 and m["tools_called"].count("simulate_strategy") == 1
    assert len(prov.requests) == 9                                               # one HTTP request per step
    feedback = prov.requests[7]["messages"][-1]
    assert feedback["role"] == "user" and "rejected by schema validation" in feedback["content"]
    assert "tool simulate_strategy" in feedback["content"] and "/max_hold_min: maximum: got 30, want 15" \
        in feedback["content"]
    assert "failed_generation" not in feedback["content"] and "onboard_held_train" not in feedback["content"]
    for body in prov.requests:          # the hold allowance is never offered to the model
        sim = next(t for t in body["tools"] if t["function"]["name"] == "simulate_strategy")
        assert "max_hold_min" not in sim["function"]["parameters"]["properties"]
        assert body["disable_tool_validation"] is True
    assert any(e.startswith("LLM: PROVIDER_TOOL_VALIDATION") for e in m["errors"])
    assert not any("failed_generation" in e for e in m["errors"])
    assert sample("railmind_agent_tool_validation_recovery_total", outcome="attempted") == att0 + 1
    assert sample("railmind_agent_tool_validation_recovery_total", outcome="succeeded") == ok0 + 1
    assert sample("railmind_llm_provider_errors_total", kind="tool_use_failed") == err0 + 1
    log = (tmp_path / "runs.jsonl").read_text(encoding="utf-8")
    assert SECRET not in log and "failed_generation" not in log


def test_429_then_400_honours_retry_after_and_recovers(url, tmp_path):
    rl0 = sample("railmind_llm_provider_errors_total", kind="rate_limited")
    items = INCIDENT_PREFIX + [http(429, {"error": {"message": "Rate limit reached", "type": "tokens",
                                                     "code": "rate_limit_exceeded"}}, RATE_LIMIT_HEADERS),
                               http(400, INCIDENT_400), SIM_OK, SUBMIT_B]
    ans, prov, sleeps = run(url, items, tmp_path)
    assert ans["final_status"] == "RECOMMENDED"
    assert len(prov.requests) == 10                    # no hidden SDK retries: exactly one request per item
    assert len(sleeps) == 1 and 2.0 <= sleeps[0] <= 2.25                         # provider guidance honoured
    m = ans["metrics"]
    assert m["llm_retries"] == 1 and m["provider_tool_rejections"] == 1
    assert m["llm_retry_reasons"] == ["RateLimitError:429 retry-after=2 x-ratelimit-remaining-tokens=0 "
                                      "x-ratelimit-reset-tokens=7.6s"]
    assert m["llm_retry_wait_ms"] >= 2000
    assert sample("railmind_llm_provider_errors_total", kind="rate_limited") == rl0 + 1


def test_exhausted_recovery_escalates_without_simulating(url, tmp_path):
    ex0 = sample("railmind_agent_tool_validation_recovery_total", outcome="exhausted")
    budget = Limits().max_invalid_args
    ans, prov, _ = run(url, INCIDENT_PREFIX + [http(400, INCIDENT_400)] * (budget + 1), tmp_path)
    assert ans["final_status"] == "ESCALATED_HUMAN_REVIEW" and "recommendation" not in ans
    assert len(prov.requests) == len(INCIDENT_PREFIX) + budget + 1             # bounded
    assert "simulate_strategy" not in ans["metrics"]["tools_called"]
    assert any("recovery exhausted after 4 rejected tool calls" in e for e in ans["errors"])
    assert sample("railmind_agent_tool_validation_recovery_total", outcome="exhausted") == ex0 + 1
    text = render(ans)                                                          # what the CLI prints
    assert "== Failure reason ==" in text and "PROVIDER_TOOL_VALIDATION" in text
    assert "HTTP 400 tool_use_failed" in text and "/max_hold_min: maximum: got 30, want 15" in text
    assert "failed_generation" not in text and "onboard_held_train" not in text and SECRET not in text


def test_recovery_does_not_bypass_independent_verification(url, tmp_path):
    # after a recovered rejection the model submits without simulating: verification must still fail
    items = INCIDENT_PREFIX[:4] + [http(400, INCIDENT_400)] + [SUBMIT_B] * 3
    ans, _, _ = run(url, items, tmp_path)
    assert ans["final_status"] == "ESCALATED_HUMAN_REVIEW" and "recommendation" not in ans
    assert ans["verification"]["verdict"] == "FAIL"


def test_hold_limit_cannot_be_overridden_by_the_agent(url, tmp_path):
    # even a value inside the old schema range is not accepted from the model
    items = INCIDENT_PREFIX[:4] + [("simulate_strategy", {**SIM_OK[1], "max_hold_min": 15}), SIM_OK, SUBMIT_B]
    ans, prov, _ = run(url, items, tmp_path)
    assert ans["final_status"] == "RECOMMENDED" and ans["metrics"]["invalid_tool_args"] == 1
    rejected = json.loads(prov.requests[5]["messages"][-1]["content"])
    assert rejected["status"] == "INVALID_INPUT" and "application policy" in rejected["message"]
    assert "delay_min) is not a hold time" in rejected["message"]
    holds = [h["minutes"] for h in ans["strategies"]["C"].get("holds", [])]
    assert all(h <= HOLD_POLICY_MIN for h in holds)


def test_hold_policy_is_enforced_in_python():
    assert HOLD_POLICY_MIN <= HOLD_LIMIT_MAX_MIN == 15
    props = next(t for t in tool_schemas("granular")
                 if t["function"]["name"] == "simulate_strategy")["function"]["parameters"]
    assert "max_hold_min" not in props["properties"] and props["additionalProperties"] is False
    for toolset in ("granular", "optimized", "all"):        # no toolset offers a hold limit to the model
        assert "max_hold_min" not in json.dumps(tool_schemas(toolset))
    for value in (1, 5, 15, 30):
        with pytest.raises(ValueError, match="not an argument"):
            REGISTRY["simulate_strategy"].args.model_validate(
                {"origin_station_id": "e3z", "destination_station_id": "bui6", "max_hold_min": value})


def test_internal_configuration_beyond_safety_limit_is_rejected_not_clamped(url):
    from railmind.tools.context import RunContext
    from railmind.tools.contracts import Disruption
    from railmind.tools.simulation import simulate_strategy
    ctx = RunContext.create(url, D)
    d = Disruption(kind="delay", trip_id="107le", from_station_id="e3z", delay_min=30)
    r = simulate_strategy(ctx, d, max_hold_min=HOLD_LIMIT_MAX_MIN + 1, origin_station_id="e3z",
                          destination_station_id="bui6")
    assert r.status == "INVALID_INPUT" and "hard safety limit" in r.message
    ok = simulate_strategy(ctx, d, max_hold_min=10, origin_station_id="e3z", destination_station_id="bui6")
    assert ok.status == "OK"                         # authorized internal flexibility within the limit


def test_deadline_stops_waiting_for_rate_limit(url, tmp_path):
    items = [http(429, {"error": {"message": "Rate limit reached"}}, {"retry-after": "15"})]
    ans, prov, sleeps = run(url, items, tmp_path, limits=Limits(max_seconds=10))
    assert ans["final_status"] == "LIMIT_REACHED" and sleeps == [] and len(prov.requests) == 1
    assert any("execution deadline reached" in e for e in ans["errors"])
