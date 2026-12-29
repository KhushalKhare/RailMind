"""Retry policy, pricing, telemetry redaction and tool schemas (no network, no database)."""
import json

import groq
import httpx
import pytest

from railmind.agent.llm import GroqClient, LLMError, call_with_retries
from railmind.agent.pricing import estimate_cost
from railmind.agent.registry import CONTROL_TOOLS, tool_schemas
from railmind.agent.telemetry import log_run


def http_error(cls, status, headers=None):
    resp = httpx.Response(status, headers=headers or {}, request=httpx.Request("POST", "https://api.example/x"))
    return cls(f"HTTP {status}", response=resp, body=None)


class Flaky:
    def __init__(self, errors, result="ok"):
        self.errors, self.result, self.calls = list(errors), result, 0

    def __call__(self):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return self.result


def test_retries_transient_errors_then_succeeds():
    sleeps = []
    fn = Flaky([http_error(groq.RateLimitError, 429), http_error(groq.InternalServerError, 503)])
    assert call_with_retries(fn, sleep=sleeps.append) == ("ok", 2)
    assert fn.calls == 3 and len(sleeps) == 2


def test_retry_after_header_is_honoured():
    sleeps = []
    call_with_retries(Flaky([http_error(groq.RateLimitError, 429, {"retry-after": "7"})]), sleep=sleeps.append)
    assert 7 <= sleeps[0] < 7.3


def test_gives_up_after_three_retries():
    fn = Flaky([http_error(groq.InternalServerError, 503)] * 10)
    with pytest.raises(LLMError) as ei:
        call_with_retries(fn, sleep=lambda s: None)
    assert fn.calls == 4 and ei.value.retries == 3 and ei.value.retryable


@pytest.mark.parametrize("cls, status", [(groq.BadRequestError, 400), (groq.AuthenticationError, 401)])
def test_client_errors_are_not_retried(cls, status):
    fn = Flaky([http_error(cls, status)])
    with pytest.raises(LLMError) as ei:
        call_with_retries(fn, sleep=lambda s: None)
    assert fn.calls == 1 and not ei.value.retryable


def test_timeouts_are_retried():
    fn = Flaky([groq.APITimeoutError(request=httpx.Request("POST", "https://api.example/x"))])
    assert call_with_retries(fn, sleep=lambda s: None)[1] == 1


def test_model_availability_check():
    class Models:
        def list(self):
            return type("L", (), {"data": [type("M", (), {"id": "openai/gpt-oss-120b"})]})

    fake = type("C", (), {"models": Models()})()
    GroqClient("k", "openai/gpt-oss-120b", client=fake).check_model()
    with pytest.raises(LLMError, match="not available"):
        GroqClient("k", "no/such-model", client=fake).check_model()


def test_pricing_verified_and_unknown():
    c = estimate_cost("openai/gpt-oss-120b", 1_000_000, 1_000_000)
    assert c["status"] == "ESTIMATED" and c["usd"] == pytest.approx(1.04) and c["retrieved"] == "2026-12-28"
    u = estimate_cost("llama-3.3-70b-versatile", 10, 10)
    assert (u["status"], u["usd"]) == ("UNKNOWN", None)


def test_telemetry_redacts_secrets(tmp_path):
    p = tmp_path / "runs.jsonl"
    log_run({"request_id": "r1", "errors": ["AuthenticationError: bad key gsk_SECRET123"]},
            secrets=["gsk_SECRET123"], path=p)
    text = p.read_text(encoding="utf-8")
    assert "gsk_SECRET123" not in text and json.loads(text)["request_id"] == "r1"


def test_tool_schemas_never_expose_pinned_context():
    schemas = tool_schemas()
    names = [s["function"]["name"] for s in schemas]
    assert len(names) == len(set(names)) and CONTROL_TOOLS <= set(names)
    blob = json.dumps(schemas)
    assert "dataset_id" not in blob and "service_date" not in blob and '"sql' not in blob.lower()


# ---- BUG-006: provider-side tool-schema validation, retry diagnostics -------------------------------
def tool_use_failed():
    resp = httpx.Response(400, request=httpx.Request("POST", "https://api.example/x"))
    body = {"error": {"message": "tool call validation failed: /max_hold_min: maximum: got 30, want 15",
                      "type": "invalid_request_error", "code": "tool_use_failed"}}
    return groq.BadRequestError("Error code: 400", response=resp, body=body)


def test_tool_use_failed_is_not_retried_and_is_identifiable():
    fn = Flaky([tool_use_failed()])
    with pytest.raises(LLMError) as ei:
        call_with_retries(fn, sleep=lambda s: None)
    assert fn.calls == 1 and not ei.value.retryable
    assert str(ei.value).startswith("PROVIDER_TOOL_VALIDATION: ")


def test_retry_reasons_are_recorded_without_bodies():
    reasons = []
    fn = Flaky([http_error(groq.RateLimitError, 429), http_error(groq.InternalServerError, 503),
                groq.APITimeoutError(request=httpx.Request("POST", "https://api.example/x"))])
    assert call_with_retries(fn, sleep=lambda s: None, reasons=reasons) == ("ok", 3)
    assert reasons == ["RateLimitError:429", "InternalServerError:503", "APITimeoutError"]
    with pytest.raises(LLMError) as ei:
        call_with_retries(Flaky([http_error(groq.InternalServerError, 503)] * 5), sleep=lambda s: None)
    assert ei.value.retry_reasons == ["InternalServerError:503"] * 3


def test_chat_disables_provider_tool_validation_and_reports_reasons():
    sent = {}

    class Completions:
        calls = 0

        def create(self, **kw):
            Completions.calls += 1
            if Completions.calls == 1:
                raise http_error(groq.RateLimitError, 429)
            sent.update(kw)
            fn = type("F", (), {"name": "simulate_strategy", "arguments": '{"max_hold_min": 30}'})
            msg = type("Msg", (), {"content": None, "tool_calls": [type("TC", (), {"id": "c1", "function": fn})]})
            usage = type("U", (), {"prompt_tokens": 10, "completion_tokens": 2})
            return type("R", (), {"choices": [type("Ch", (), {"message": msg})], "usage": usage})

    fake = type("C", (), {"chat": type("Chat", (), {"completions": Completions()})()})()
    resp = GroqClient("k", "openai/gpt-oss-120b", client=fake, sleep=lambda s: None).chat([], [])
    assert sent["disable_tool_validation"] is True
    # the schema-invalid call now reaches us, so local Pydantic validation can handle it
    assert resp.tool_calls[0]["arguments"] == '{"max_hold_min": 30}'
    assert resp.retries == 1 and resp.retry_reasons == ["RateLimitError:429"]


@pytest.mark.parametrize("args", [
    {"origin_station_id": "e3z", "destination_station_id": "bui6", "max_hold_min": 30},     # out of range
    {"origin_station_id": "e3z", "destination_station_id": "bui6", "max_hold_min": "5"},    # no coercion
    {"origin_station_id": "e3z", "destination_station_id": "bui6", "max_hold_min": 5.0},    # no coercion
    {"origin_station_id": "e3z", "destination_station_id": "bui6", "dataset_id": 1},        # unknown field
    {"origin_station_id": "e3z", "destination_station_id": "bui6", "strategies": ["D"]},    # not an enum value
])
def test_application_side_tool_validation_is_strict(args):
    from pydantic import ValidationError
    from railmind.agent.registry import REGISTRY
    with pytest.raises(ValidationError):
        REGISTRY["simulate_strategy"].args.model_validate(args)


def test_every_tool_argument_model_is_strict():
    from railmind.agent.registry import REGISTRY
    for name, spec in REGISTRY.items():
        cfg = spec.args.model_config
        assert cfg.get("extra") == "forbid" and cfg.get("strict") is True, name


def test_retry_after_ms_takes_precedence_like_the_sdk():
    sleeps = []
    err = http_error(groq.RateLimitError, 429, {"retry-after-ms": "1500", "retry-after": "9"})
    call_with_retries(Flaky([err]), sleep=sleeps.append)
    assert 1.5 <= sleeps[0] < 1.76


def test_prometheus_exposition_has_bounded_labels():
    from railmind.agent import metrics
    text = metrics.exposition().decode()
    for name in ("railmind_llm_provider_errors_total", "railmind_llm_retries_total", "railmind_llm_retry_wait_seconds",
                 "railmind_llm_call_seconds", "railmind_tool_seconds", "railmind_agent_run_seconds",
                 "railmind_startup_seconds", "railmind_llm_tokens_total", "railmind_llm_estimated_cost_usd_total",
                 "railmind_agent_tool_validation_recovery_total"):
        assert f"# TYPE {name.removesuffix('_total')}" in text, name
    labels = {l.split("=")[0] for line in text.splitlines() if "{" in line and not line.startswith("#")
              for l in line[line.index("{") + 1:line.index("}")].split(",") if l}
    assert labels <= {"kind", "outcome", "tool", "final_status", "direction", "le"}


def test_oversized_tool_result_stays_valid_json_and_reports_omissions():
    """BUG-009: a result over MAX_RESULT_CHARS was cut mid-JSON ('... [truncated]"}'), so the model got
    malformed JSON and evidence was dropped silently (found by compare_architectures on D05)."""
    from railmind.agent.registry import MAX_RESULT_CHARS, summarize
    from railmind.tools.contracts import ToolResult
    items = [{"station": f"Station {i}", "connecting_trip_id": f"t{i:04d}", "hold_needed_min": i} for i in range(400)]
    res = ToolResult(tool="find_affected_connections", status="OK",
                     data={"missed_connections_count": 400, "missed_connections": items})
    text = summarize(res)
    assert len(text) <= MAX_RESULT_CHARS
    body = json.loads(text)                                         # must parse
    kept = body["data"]["missed_connections"]
    assert 0 < len(kept) < 400 and kept == items[:len(kept)]        # a prefix, unchanged
    assert body["truncated"] == {"missed_connections": {"shown": len(kept), "total": 400}}
    assert body["data"]["missed_connections_count"] == 400          # totals are never altered
