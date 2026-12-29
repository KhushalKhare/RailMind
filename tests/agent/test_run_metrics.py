"""Metrics of a full mocked agent run (optimized toolset, real groq SDK on a mocked transport, corridor
fixture): bounded labels, no secrets or user input in metrics, verification and SIMULATED KPI metrics,
and isolation: a broken metrics backend never changes a verified result."""
from __future__ import annotations

import pytest

from railmind.agent import metrics
from railmind.agent.registry import REGISTRY as TOOLS
from test_composites import ANALYSE, CONTEXT, PROMPT, SIMULATE, run, submit_best, url  # noqa: F401

pytestmark = pytest.mark.integration
PATH = [CONTEXT, ANALYSE, SIMULATE, submit_best]

ALLOWED = {
    "kind": {"tool_use_failed", "rate_limited", "server_error", "timeout", "connection", "client_error",
             "deadline", "composite", "granular", "control"},
    "tool": set(TOOLS) | {"unregistered"},
    "operation": set(TOOLS),
    "status": {"OK", "NOT_FOUND", "AMBIGUOUS", "INVALID_INPUT", "UNKNOWN_STATION", "NO_RESULT", "ERROR",
               "INVALID_ARGS"},
    "final_status": {"RECOMMENDED", "ESCALATED_HUMAN_REVIEW", "NEEDS_CLARIFICATION", "UNKNOWN", "ERROR",
                     "LIMIT_REACHED", "INVALID_INPUT", "None"},
    "direction": {"input", "output"},
    "outcome": {"ok", "error", "attempted", "succeeded", "exhausted"},
    "toolset": {"granular", "optimized", "all"},
    "verdict": {"PASS", "FAIL", "UNKNOWN"},
    "check": metrics.KNOWN_CHECKS | {"other"},
    "result": {"PASS", "FAIL", "UNKNOWN"},
    "strategy": {"A", "B", "C", "other"},
}


def samples():
    return [s for fam in metrics.REGISTRY.collect() for s in fam.samples]


def sample(name, **labels):
    return metrics.REGISTRY.get_sample_value(name, labels) or 0.0


def test_run_metrics_have_bounded_labels_and_no_secrets(url, tmp_path):
    failures = metrics.FAILURES
    ans, _, _ = run(url, PATH, tmp_path)
    assert ans["final_status"] == "RECOMMENDED"
    for s in samples():
        for k, v in s.labels.items():
            if k == "le":
                continue
            assert k in ALLOWED, (s.name, k)
            assert v in ALLOWED[k], (s.name, k, v)
    # every check of a normal verified run maps to a known name (no silent drift into "other")
    assert not [s for s in samples() if s.labels.get("check") == "other"]
    text = metrics.exposition().decode()
    assert "mock-offline-key" not in text
    for fragment in ("Peine", "Wolfsburg", "07:23", ans["request_id"], ans["thread_id"]):
        assert fragment not in text
    assert metrics.FAILURES == failures                  # nothing swallowed in a normal run


def test_verification_tool_and_simulated_kpi_metrics_are_recorded(url, tmp_path):
    before = {k: sample(*k[:1], **dict(k[1:])) for k in [
        ("railmind_verification_seconds_count",), ("railmind_verification_checks_total", ("check", "best_ranked_strategy"), ("result", "PASS")),
        ("railmind_tool_results_total", ("tool", "analyse_disruption"), ("status", "OK")),
        ("railmind_sim_passenger_hours_count",), ("railmind_sim_passenger_hours_saved_count",),
        ("railmind_sim_stranded_passengers_count",), ("railmind_sim_affected_connections_count",)]}
    ans, _, _ = run(url, PATH, tmp_path)
    rec = ans["recommendation"]
    after = {k: sample(*k[:1], **dict(k[1:])) for k in before}
    assert all(after[k] == before[k] + 1 for k in before), (before, after)
    checks = sample("railmind_verification_checks_total", check="leg:trip_exists", result="PASS")
    assert checks >= 1                                     # per-leg checks are normalised, not per leg id
    assert sample("railmind_sim_recommended_strategy_total", strategy=rec["strategy"]) >= 1


def test_repeated_tool_call_is_counted(url, tmp_path):
    before = sample("railmind_tool_repeated_calls_total", tool="analyse_disruption")
    ans, _, _ = run(url, [CONTEXT, ANALYSE, ANALYSE, SIMULATE, submit_best], tmp_path)
    assert ans["final_status"] == "RECOMMENDED"
    assert sample("railmind_tool_repeated_calls_total", tool="analyse_disruption") == before + 1


class _Broken:
    def labels(self, *a, **k):
        raise OSError("metrics store unavailable")

    def inc(self, *a):
        raise OSError("metrics store unavailable")

    def observe(self, *a):
        raise OSError("metrics store unavailable")


def test_broken_metrics_never_change_a_verified_recommendation(url, tmp_path, monkeypatch):
    baseline, _, _ = run(url, PATH, tmp_path)
    for name in dir(metrics):
        obj = getattr(metrics, name)
        if isinstance(obj, metrics._Safe):
            monkeypatch.setattr(obj, "_m", _Broken())
    before = metrics.FAILURES
    ans, _, _ = run(url, PATH, tmp_path)
    assert metrics.FAILURES > before                       # failures happened and were swallowed
    assert ans["final_status"] == "RECOMMENDED"
    assert ans["recommendation"]["verification"] == baseline["recommendation"]["verification"]
    assert ans["recommendation"]["strategy"] == baseline["recommendation"]["strategy"]
    same = lambda j: {k: v for k, v in j.items() if k != "journey_id"}      # ids are per run
    assert same(ans["recommendation"]["journey"]) == same(baseline["recommendation"]["journey"])
