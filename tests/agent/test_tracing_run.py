"""Distributed tracing of agent runs: span tree, trace id in the answer and the run log, retries,
checkpoint resume, parent-span correlation and failure isolation. Offline: real groq SDK through the
mock transport, tools on the corridor fixture, spans to an in-memory exporter (never a real endpoint)."""
import json
import sys

import pytest
from opentelemetry.sdk.trace.export import SpanExporter
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from railmind import tracing
from railmind.config import PROJECT_ROOT
from test_composites import ANALYSE, CONTEXT, SIMULATE, run, submit_best, url  # noqa: F401  (url: fixture)

sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "eval"))
from mock_provider import MockProvider, http, last_tool  # noqa: E402

pytestmark = pytest.mark.integration
HAPPY = [CONTEXT, ANALYSE, SIMULATE, submit_best]
RATE_LIMIT = http(429, {"error": {"message": "Rate limit reached", "type": "tokens", "code": "rate_limit_exceeded"}},
                  {"retry-after": "1"})


@pytest.fixture(autouse=True)
def _no_tracing():
    tracing.shutdown()
    yield
    tracing.shutdown()


@pytest.fixture
def mem():
    exp = InMemorySpanExporter()
    assert tracing.install_exporter(exp)
    return exp


class BrokenExporter(SpanExporter):
    def export(self, spans):
        raise ConnectionError("collector down")


def by_name(spans):
    out = {}
    for s in spans:
        out.setdefault(s.name, []).append(s)
    return out


def last_log(tmp_path):
    return json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])


def test_optimized_run_produces_the_span_tree(url, tmp_path, mem):
    ans, _, _ = run(url, list(HAPPY), tmp_path)
    assert ans["final_status"] == "RECOMMENDED"
    spans = mem.get_finished_spans()
    n = by_name(spans)
    (root,) = n["railmind.run"]
    assert root.parent is None
    tid = format(root.context.trace_id, "032x")
    assert ans["trace_id"] == tid and last_log(tmp_path)["trace_id"] == tid
    assert {format(s.context.trace_id, "032x") for s in spans} == {tid}          # one trace per turn
    a = root.attributes
    assert a["railmind.final_status"] == "RECOMMENDED" and a["railmind.resumed"] is False
    assert a["railmind.toolset"] == "optimized" and a["railmind.llm_calls"] == 4
    assert a["railmind.verification.verdict"] == "PASS"

    ids = {s.context.span_id: s for s in spans}
    parent = lambda s: ids.get(s.parent.span_id) if s.parent else None
    calls = n["railmind.llm.call"]
    assert len(calls) == 4 and all(parent(c) is root for c in calls)
    assert [c.attributes["railmind.llm.round"] for c in sorted(calls, key=lambda c: c.start_time)] == [1, 2, 3, 4]
    assert all(c.attributes["railmind.tokens.input"] == 100 for c in calls)
    assert len(n["railmind.llm.attempt"]) == 4 and all(parent(x).name == "railmind.llm.call"
                                                       for x in n["railmind.llm.attempt"])
    tools = sorted(n["railmind.tool"], key=lambda s: s.start_time)
    assert [(t.attributes["railmind.tool.name"], t.attributes["railmind.tool.kind"],
             t.attributes["railmind.tool.status"]) for t in tools] == [
        ("resolve_disruption_context", "composite", "OK"), ("analyse_disruption", "composite", "OK"),
        ("simulate_recovery_strategies", "composite", "OK"), ("submit_recommendation", "control", "CONTROL")]
    assert all(parent(t) is root for t in tools)
    ops = n["railmind.tool.operation"]
    assert len(ops) == 4 + 2 + 1 and all(parent(o).name == "railmind.tool" for o in ops)
    assert {o.attributes["railmind.operation.name"] for o in ops} >= {"resolve_station", "find_departures",
                                                                     "define_disruption", "simulate_strategy"}
    assert all(o.attributes["railmind.operation.status"] == "OK" for o in ops)
    (ver,) = n["railmind.verification"]
    assert parent(ver) is root and ver.attributes["railmind.verification.verdict"] == "PASS"
    assert ver.attributes["railmind.verification.checks_passed"] == ver.attributes["railmind.verification.checks_total"] > 0
    assert n["railmind.checkpoint.load"] and n["railmind.checkpoint.save"]
    assert {s.attributes["railmind.checkpoint.op"] for s in n["railmind.checkpoint.save"]} == {"put", "put_writes"}


def test_no_prompt_or_user_text_in_span_attributes(url, tmp_path, mem):
    run(url, list(HAPPY), tmp_path)
    dump = " ".join(json.dumps(dict(s.attributes)) + json.dumps([dict(e.attributes) for e in s.events])
                    for s in mem.get_finished_spans())
    for leaked in ("Peine", "Wolfsburg", "07:23", "Best ranked", "mock-offline-key", "recovery strategy"):
        assert leaked not in dump, leaked


def test_retry_produces_attempt_and_retry_wait_spans(url, tmp_path, mem):
    ans, _, _ = run(url, [RATE_LIMIT, *HAPPY], tmp_path)
    assert ans["final_status"] == "RECOMMENDED" and ans["metrics"]["llm_retries"] == 1
    n = by_name(mem.get_finished_spans())
    attempts = n["railmind.llm.attempt"]
    assert len(attempts) == 5
    failed = [a for a in attempts if a.status.status_code.name == "ERROR"]
    assert len(failed) == 1 and failed[0].attributes["http.response.status_code"] == 429
    assert failed[0].attributes["railmind.error.kind"] == "rate_limited"
    assert failed[0].attributes["error.type"] == "RateLimitError"
    (wait,) = n["railmind.llm.retry_wait"]
    assert wait.attributes["railmind.retry.after_kind"] == "rate_limited" and wait.attributes["railmind.retry.wait_s"] >= 1
    first_call = min(n["railmind.llm.call"], key=lambda s: s.start_time)
    assert {failed[0].parent.span_id, wait.parent.span_id} == {first_call.context.span_id}


def test_resumed_thread_is_a_new_trace_marked_resumed(url, tmp_path, mem):
    window = ("resolve_disruption_context", {"origin": "Peine", "departure_from": "07:00", "departure_to": "08:00",
                                             "destination": "Wolfsburg", "kind": "delay", "delay_min": 30})

    def ask(body):
        assert last_tool(body)["status"] == "AMBIGUOUS"
        return ("request_clarification", {"question": "Which train?", "missing_fields": ["departure_time"]})

    prov = MockProvider([window, ask, *HAPPY])
    ans1, _, graph = run(url, None, tmp_path, prompt="A train from Peine is 30 minutes late.", prov=prov)
    ans2, _, _ = run(url, None, tmp_path, prompt="The 07:23 one.", graph=graph, thread_id=ans1["thread_id"], prov=prov)
    assert ans1["final_status"] == "NEEDS_CLARIFICATION" and ans2["final_status"] == "RECOMMENDED"
    assert ans1["trace_id"] and ans2["trace_id"] and ans1["trace_id"] != ans2["trace_id"]
    roots = {format(s.context.trace_id, "032x"): s for s in mem.get_finished_spans() if s.name == "railmind.run"}
    assert roots[ans1["trace_id"]].attributes["railmind.resumed"] is False
    assert roots[ans2["trace_id"]].attributes["railmind.resumed"] is True
    assert roots[ans2["trace_id"]].attributes["railmind.thread_id"] == ans1["thread_id"]
    loads = [s for s in mem.get_finished_spans() if s.name == "railmind.checkpoint.load"
             and format(s.context.trace_id, "032x") == ans2["trace_id"]]
    assert any(s.attributes.get("railmind.checkpoint.found") is True for s in loads)     # resumed from checkpoint


def test_run_joins_the_callers_trace(url, tmp_path, mem):
    with tracing.span("railmind.api.run") as api:
        ans, _, _ = run(url, list(HAPPY), tmp_path)
        api_tid = tracing.current_trace_id()
    assert ans["trace_id"] == api_tid
    n = by_name(mem.get_finished_spans())
    assert n["railmind.run"][0].parent.span_id == n["railmind.api.run"][0].context.span_id


def test_disabled_tracing_returns_no_trace_id(url, tmp_path):
    ans, _, _ = run(url, list(HAPPY), tmp_path)
    assert ans["final_status"] == "RECOMMENDED"
    assert ans["trace_id"] is None and last_log(tmp_path)["trace_id"] is None


def test_broken_exporter_leaves_the_result_identical(url, tmp_path):
    ref, _, _ = run(url, list(HAPPY), tmp_path)
    assert tracing.install_exporter(BrokenExporter())
    got, _, _ = run(url, list(HAPPY), tmp_path)
    assert got["final_status"] == ref["final_status"] == "RECOMMENDED"
    assert got["recommendation"]["strategy"] == ref["recommendation"]["strategy"]
    no_id = lambda j: {k: v for k, v in j.items() if k != "journey_id"}      # evidence ids are random per run
    assert no_id(got["recommendation"]["journey"]) == no_id(ref["recommendation"]["journey"])
    assert got["strategies"] == ref["strategies"] and got["affected_connections"] == ref["affected_connections"]
    assert [c["check"] for c in got["verification"]["checks"]] == [c["check"] for c in ref["verification"]["checks"]]
    assert got["verification"]["verdict"] == "PASS"
    assert got["metrics"]["llm_calls"] == ref["metrics"]["llm_calls"]
    assert got["trace_id"]                                     # spans were created, export failed silently
