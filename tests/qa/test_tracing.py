"""Trace generation: one railmind.run root span per execution with LLM, tool, verification and checkpoint child
spans, sanitized attributes, and tracing failures that never break the run. In-memory exporter, no Jaeger."""
from __future__ import annotations

import json

import pytest

from qa_support import SERVICE_DATE, corridor_url, no_real_groq_key  # noqa: F401

pytestmark = pytest.mark.integration
PROMPT = "The 07:23 train from Peine is delayed by 30 minutes. Find a recovery strategy for passengers to Wolfsburg."
KEY = "gsk_" + "QAFAKEKEY0123456789abcdefghijklmnop"   # fake (split so secret scanners do not flag it); must never appear in spans


def _script():
    from mock_provider import last_tool

    def submit_best(body):
        r = last_tool(body)
        return ("submit_recommendation", {"strategy": r["data"]["ranking"][0], "rationale": "Best ranked.",
                                          "simulation_result_id": r["result_id"]})
    return [("resolve_disruption_context", {"origin": "Peine", "departure_from": "07:23", "destination": "Wolfsburg",
                                            "kind": "delay", "delay_min": 30}),
            ("analyse_disruption", {}), ("simulate_recovery_strategies", {}), submit_best]


def _run(url, tmp_path):
    from mock_provider import MockProvider

    from railmind.agent.graph import build_graph, run_turn
    from railmind.agent.llm import GroqClient

    prov = MockProvider(_script(), api_key=KEY)
    llm = GroqClient(KEY, "openai/gpt-oss-120b", client=prov.sdk, sleep=lambda s: None)
    return run_turn(build_graph(llm, url), llm, url, PROMPT, service_date=SERVICE_DATE, secrets=[KEY],
                    log_path=tmp_path / "runs.jsonl")


@pytest.fixture
def spans():
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from railmind import tracing

    exp = InMemorySpanExporter()
    assert tracing.install_exporter(exp) is True
    yield exp
    tracing.shutdown()


def test_run_produces_root_span_with_children(corridor_url, tmp_path, spans):
    ans = _run(corridor_url, tmp_path)
    assert ans["final_status"] == "RECOMMENDED"
    done = spans.get_finished_spans()
    roots = [s for s in done if s.name == "railmind.run"]
    assert len(roots) == 1, [s.name for s in done]
    root = roots[0]
    assert root.parent is None
    trace_id = root.context.trace_id
    assert all(s.context.trace_id == trace_id for s in done), "spans of one run must share one trace"
    names = {s.name for s in done}
    assert {"railmind.llm.call", "railmind.tool", "railmind.verification"} <= names, names
    assert any(n.startswith("railmind.checkpoint.") for n in names), names
    by_id = {s.context.span_id: s for s in done}
    for s in done:
        if s is not root:
            p = s.parent
            assert p is not None and p.span_id in by_id, f"{s.name} is orphaned"
    assert sum(1 for s in done if s.name == "railmind.llm.call") == ans["metrics"]["llm_calls"]
    # trace id is exposed for log correlation
    if ans.get("trace_id"):
        assert ans["trace_id"] == format(trace_id, "032x")


def test_span_attributes_are_sanitized(corridor_url, tmp_path, spans):
    _run(corridor_url, tmp_path)
    blob = json.dumps([dict(s.attributes or {}) for s in spans.get_finished_spans()], default=str)
    assert KEY not in blob and "gsk_" not in blob
    assert "Peine is delayed" not in blob and "postgresql://" not in blob


def test_broken_exporter_does_not_break_the_run(corridor_url, tmp_path):
    from opentelemetry.sdk.trace.export import SpanExporter

    from railmind import tracing

    class Broken(SpanExporter):
        def export(self, spans):
            raise RuntimeError("collector down")

        def shutdown(self):
            pass

    assert tracing.install_exporter(Broken()) is True
    try:
        ans = _run(corridor_url, tmp_path)
    finally:
        tracing.shutdown()
    assert ans["final_status"] == "RECOMMENDED"
    assert ans["recommendation"]["verification"]["verdict"] == "PASS"
