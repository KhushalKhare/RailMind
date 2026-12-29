"""Tracing facade (railmind.tracing): no-op when disabled, failure isolation, sanitization, flush.
Offline: spans go to an in-memory exporter; the only network target is a closed local port."""
import logging
import re
import time

import pytest
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from railmind import tracing


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    for v in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "RAILMIND_TRACING"):
        monkeypatch.delenv(v, raising=False)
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

    def shutdown(self):
        raise RuntimeError("shutdown failed")

    def force_flush(self, timeout_millis=0):
        raise RuntimeError("flush failed")


def test_disabled_is_a_noop():
    assert not tracing.enabled()
    with tracing.span("railmind.run", **{"railmind.toolset": "optimized"}) as s:
        s.set(x=1)
        s.fail("X")
        assert tracing.current_trace_id() is None
    tracing.point_span("railmind.tool.operation")
    tracing.set_attributes(a=1)
    tracing.shutdown()                       # nothing to flush, no error


def test_railmind_tracing_off_disables_init(monkeypatch):
    monkeypatch.setenv("RAILMIND_TRACING", "off")
    assert tracing.init_tracing("railmind", "http://127.0.0.1:1") is False
    assert not tracing.enabled()


def test_endpoint_resolution(monkeypatch):
    assert tracing._endpoint(None) == "http://127.0.0.1:4318/v1/traces"
    assert tracing._endpoint("http://jaeger:4318/") == "http://jaeger:4318/v1/traces"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    assert tracing._endpoint(None) == "http://jaeger:4318/v1/traces"
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://other:4318/v1/traces")
    assert tracing._endpoint(None) == "http://other:4318/v1/traces"


def test_nested_spans_share_a_32_hex_trace_id(mem):
    with tracing.span("railmind.run"):
        tid = tracing.current_trace_id()
        with tracing.span("railmind.tool"):
            assert tracing.current_trace_id() == tid
    assert re.fullmatch(r"[0-9a-f]{32}", tid)
    assert tracing.current_trace_id() is None            # context restored
    spans = {s.name: s for s in mem.get_finished_spans()}
    assert spans["railmind.tool"].parent.span_id == spans["railmind.run"].context.span_id
    assert format(spans["railmind.run"].context.trace_id, "032x") == tid


def test_business_exception_is_recorded_and_reraised_without_message(mem):
    class LLMError(RuntimeError):
        kind = "rate_limited"

    with pytest.raises(LLMError, match="secret body gsk_abc"):
        with tracing.span("railmind.llm.call"):
            raise LLMError("secret body gsk_abc")
    (s,) = mem.get_finished_spans()
    assert s.status.status_code.name == "ERROR"
    assert s.attributes["error.type"] == "LLMError" and s.attributes["railmind.error.kind"] == "rate_limited"
    dump = repr(s.to_json())
    assert "secret body" not in dump and "gsk_abc" not in dump


def test_attributes_are_sanitized(mem):
    with tracing.span("railmind.run", **{"railmind.prompt": "Peine 07:23 delayed", "user_text": "hello",
                                         "api_key": "x", "railmind.tool.name": "analyse_disruption",
                                         "railmind.note": "key gsk_SECRET123 bearer abc",
                                         "railmind.long": "a" * 500, "railmind.obj": {"a": 1},
                                         "railmind.count": 3, "railmind.ok": True, "railmind.none": None}) as s:
        s.set(**{"railmind.messages": ["system prompt"], "railmind.tokens.input": 120})
    attrs = dict(mem.get_finished_spans()[0].attributes)
    assert attrs["railmind.tool.name"] == "analyse_disruption"
    assert attrs["railmind.count"] == 3 and attrs["railmind.ok"] is True and attrs["railmind.tokens.input"] == 120
    for k in ("railmind.prompt", "user_text", "api_key", "railmind.obj", "railmind.none", "railmind.messages"):
        assert k not in attrs, k
    assert "gsk_SECRET123" not in attrs["railmind.note"] and "[REDACTED]" in attrs["railmind.note"]
    assert len(attrs["railmind.long"]) == tracing.MAX_STR


def test_failing_exporter_never_raises():
    assert tracing.install_exporter(BrokenExporter())          # synchronous export at span end
    with tracing.span("railmind.run") as s:
        s.set(a=1)
        with tracing.span("railmind.tool"):
            pass
    tracing.point_span("railmind.tool.operation")
    tracing.shutdown()                                         # flush and shutdown both raise inside: swallowed


def test_shutdown_flushes_batched_spans():
    exp = InMemorySpanExporter()
    assert tracing.install_exporter(exp, batch=True)
    with tracing.span("railmind.run"):
        pass
    tracing.shutdown(timeout_s=5)
    assert [s.name for s in exp.get_finished_spans()] == ["railmind.run"]
    assert not tracing.enabled()


def test_unreachable_collector_does_not_slow_spans_and_shutdown_is_bounded():
    assert tracing.init_tracing("railmind", "http://127.0.0.1:1")      # closed port: connection refused
    t0 = time.perf_counter()
    for _ in range(200):
        with tracing.span("railmind.tool"):
            pass
    assert time.perf_counter() - t0 < 1.0                            # export happens in the background
    t0 = time.perf_counter()
    tracing.shutdown(timeout_s=3)
    assert time.perf_counter() - t0 < 8.0


def test_export_failure_log_is_rate_limited_not_hidden():
    f = tracing._RateLimitFilter(interval_s=60)
    rec = lambda msg: logging.LogRecord("x", logging.ERROR, __file__, 1, msg, None, None)
    assert f.filter(rec("Failed to export spans batch"))
    assert not f.filter(rec("Failed to export spans batch"))
    assert f.filter(rec("Failed to encode span batch"))              # other errors are never filtered
    f._last -= 61
    r = rec("Failed to export spans batch")
    assert f.filter(r) and "1 similar messages suppressed" in r.msg
