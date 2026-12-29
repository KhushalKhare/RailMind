"""Prometheus metrics for the agent (dedicated registry; low-cardinality labels only).

Labels take values from small fixed sets: provider error kind, tool name (one per registered tool),
tool status, final status, token direction, recovery outcome, verification check (normalised, see
`check_label`) and strategy code. No request ids, thread ids, station ids, prompts, raw errors or user
input are ever used as labels.

Persistence: the CLI is a short-lived process. When persistent metrics are enabled
(`railmind.observability.enable_persistent_metrics`, before this module is imported) prometheus_client
runs in multiprocess mode: every process accumulates into its own `<type>_<pid>.db` file in
PROMETHEUS_MULTIPROC_DIR, and the long-running exporter (monitoring/exporter/exporter.py) sums all files
on every scrape. Values are cumulative state, not events, so re-reading a file never double counts.

Failure isolation: every metric is wrapped so that a metrics failure (e.g. an unwritable store) is
logged and counted in `FAILURES`, never raised into the agent: telemetry cannot invalidate a run.
"""
from __future__ import annotations

import logging
import os
import re

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest, write_to_textfile

log = logging.getLogger(__name__)
REGISTRY = CollectorRegistry()
PERSISTENT = bool(os.environ.get("PROMETHEUS_MULTIPROC_DIR"))
FAILURES = 0                      # metric operations that failed and were swallowed (tests assert 0)
_LAT = (0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300)


def _failed(exc: Exception) -> None:
    global FAILURES
    FAILURES += 1
    if FAILURES <= 3:
        log.warning("metrics operation failed (ignored, run unaffected): %s", type(exc).__name__)


class _Noop:
    def labels(self, *a, **k):
        return self

    def inc(self, amount: float = 1) -> None:
        pass

    def observe(self, value: float) -> None:
        pass


_NOOP = _Noop()


class _Safe:
    """Proxy for a metric or labelled child: same API, never raises."""
    __slots__ = ("_m",)

    def __init__(self, m):
        self._m = m

    def labels(self, *a, **k):
        try:
            return _Safe(self._m.labels(*a, **k))
        except Exception as exc:
            _failed(exc)
            return _NOOP

    def inc(self, amount: float = 1) -> None:
        try:
            self._m.inc(amount)
        except Exception as exc:
            _failed(exc)

    def observe(self, value: float) -> None:
        try:
            self._m.observe(value)
        except Exception as exc:
            _failed(exc)


def _metric(cls, *args, **kwargs):
    try:
        return _Safe(cls(*args, registry=REGISTRY, **kwargs))
    except Exception as exc:          # e.g. the persistent store cannot be written at import time
        _failed(exc)
        return _NOOP


PROVIDER_ERRORS = _metric(Counter, "railmind_llm_provider_errors_total", "LLM provider errors by kind", ["kind"])
# kind: tool_use_failed | rate_limited | server_error | timeout | connection | client_error | deadline
RETRIES = _metric(Counter, "railmind_llm_retries_total", "Application-level LLM request retries")
RETRY_WAIT = _metric(Histogram, "railmind_llm_retry_wait_seconds", "Time slept before an LLM retry",
                     buckets=(0.5, 1, 2, 5, 10, 20, 30, 60))
LLM_SECONDS = _metric(Histogram, "railmind_llm_call_seconds",
                      "Wall time of one agent LLM call, including retries and their waits",
                      ["outcome"], buckets=_LAT)                                   # outcome: ok | error
TOOL_SECONDS = _metric(Histogram, "railmind_tool_seconds", "Deterministic tool execution time", ["tool"],
                       buckets=(0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10))
RUN_SECONDS = _metric(Histogram, "railmind_agent_run_seconds", "End-to-end time of one agent turn",
                      ["final_status"], buckets=_LAT)
STARTUP_SECONDS = _metric(Histogram, "railmind_startup_seconds", "CLI startup: settings, model check, graph build",
                          buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 30))
TOKENS = _metric(Counter, "railmind_llm_tokens_total", "Actual tokens reported by the provider", ["direction"])
COST_USD = _metric(Counter, "railmind_llm_estimated_cost_usd_total", "Estimated cost at list price (USD)")
RECOVERY = _metric(Counter, "railmind_agent_tool_validation_recovery_total",
                   "Recovery from provider-rejected tool calls", ["outcome"])
# outcome: attempted | succeeded (run reached a verified recommendation) | exhausted


def error_kind(exc: Exception) -> str:
    import groq
    if isinstance(exc, groq.APITimeoutError):
        return "timeout"
    if isinstance(exc, groq.APIConnectionError):
        return "connection"
    status = getattr(exc, "status_code", None)
    if status == 429:
        return "rate_limited"
    if status is not None and status >= 500:
        return "server_error"
    body = getattr(exc, "body", None)
    err = body.get("error", body) if isinstance(body, dict) else None
    if status == 400 and isinstance(err, dict) and err.get("code") == "tool_use_failed":
        return "tool_use_failed"
    return "client_error"


def exposition() -> bytes:
    """This process's registry. With persistence on, values are those of this process's store file."""
    return generate_latest(REGISTRY)


def export_textfile(path: str) -> None:
    try:
        write_to_textfile(path, REGISTRY)
    except Exception as exc:
        _failed(exc)

# ---- agent architecture (composite tools) ------------------------------------------------------------
PROVIDER_ATTEMPTS = _metric(Counter, "railmind_llm_provider_attempts_total",
                            "HTTP requests sent to the LLM provider (including retries)")
LLM_ROUNDS = _metric(Histogram, "railmind_agent_llm_rounds", "LLM round trips per agent turn", ["toolset"],
                     buckets=(1, 2, 3, 4, 5, 6, 8, 10, 12))          # toolset: granular|optimized|all
TOOL_CALLS = _metric(Counter, "railmind_tool_calls_total", "Tool calls by the agent", ["tool", "kind"])
# tool: registered tool name or "unregistered"; kind: composite | granular | control
TOOL_OPERATIONS = _metric(Counter, "railmind_tool_operations_total",
                          "Underlying tool operations run by composite tools", ["operation"])
VERIFICATION = _metric(Counter, "railmind_verification_total", "Independent verification outcomes", ["verdict"])
# verdict: PASS | FAIL | UNKNOWN

# ---- observability phase -------------------------------------------------------------------------------
TOOL_RESULTS = _metric(Counter, "railmind_tool_results_total", "Tool call outcomes", ["tool", "status"])
# status: ToolResult status (OK, NOT_FOUND, AMBIGUOUS, INVALID_INPUT, UNKNOWN_STATION, NO_RESULT, ERROR)
#         or INVALID_ARGS (rejected by argument validation before execution)
TOOL_REPEATS = _metric(Counter, "railmind_tool_repeated_calls_total",
                       "Calls of a tool already called earlier in the same thread", ["tool"])
VERIFY_SECONDS = _metric(Histogram, "railmind_verification_seconds", "Independent verification of one submission",
                         buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5))
VERIFICATION_CHECKS = _metric(Counter, "railmind_verification_checks_total",
                              "Individual verification checks by result", ["check", "result"])
# SIMULATED business KPIs: recorded only for recommendations that passed independent verification.
# Passenger numbers are SYNTHETIC (the feed has no demand data); these are simulation outputs, not
# measured operational savings.
SIM_STRATEGY = _metric(Counter, "railmind_sim_recommended_strategy_total",
                       "SIMULATED: verified recommendations by strategy", ["strategy"])   # A | B | C
SIM_PAX_HOURS = _metric(Histogram, "railmind_sim_passenger_hours",
                        "SIMULATED (synthetic demand): total passenger-hours of delay under the recommended strategy",
                        buckets=(0, 1, 5, 10, 25, 50, 100, 250, 500, 1000))
SIM_PAX_HOURS_SAVED = _metric(Histogram, "railmind_sim_passenger_hours_saved",
                              "SIMULATED (synthetic demand): passenger-hours saved vs strategy A (no intervention)",
                              buckets=(-10, 0, 1, 5, 10, 25, 50, 100, 250, 500))
SIM_STRANDED = _metric(Histogram, "railmind_sim_stranded_passengers",
                       "SIMULATED (synthetic demand): stranded passengers under the recommended strategy",
                       buckets=(0, 1, 5, 10, 25, 50, 100, 250, 500))
SIM_AFFECTED_CONNECTIONS = _metric(Histogram, "railmind_sim_affected_connections",
                                   "SIMULATED disruption: planned connections missed (derived from the timetable)",
                                   buckets=(0, 1, 2, 5, 10, 20, 50, 100))

_CHECK_PREFIX = re.compile(r"^(?:leg\d+:[^:]+|transfer\d+):")   # legN:<trip_id>: | transferN:
KNOWN_CHECKS = {
    "disruption_defined", "simulation_available", "simulation_matches_disruption", "strategy_simulated",
    "strategy_applicable", "od_journey_exists", "submission_consistent", "strategies_compared",
    "best_ranked_strategy", "has_legs", "endpoints", "leg:trip_exists", "leg:runs_on_service_date",
    "leg:calls_exist", "leg:stations_match", "leg:sequence_order", "leg:boarding_allowed",
    "leg:alighting_allowed", "leg:not_cancelled", "leg:times_match_timetable", "leg:chronological",
    "transfer:same_station", "transfer:min_transfer_time", "request_kind", "request_delay", "request_origin",
    "request_destination", "request_train"}


def check_label(check: str) -> str:
    """Bounded label for a verification check: the leg number and trip id are dropped
    ('leg2:<trip_id>:trip_exists' -> 'leg:trip_exists', 'transfer1:same_station' -> 'transfer:same_station');
    anything unknown -> 'other'."""
    m = _CHECK_PREFIX.match(check)
    name = (("leg:" if check.startswith("leg") else "transfer:") + check[m.end():]) if m else check
    return name if name in KNOWN_CHECKS else "other"


def record_verification(report, seconds: float) -> None:
    VERIFY_SECONDS.observe(seconds)
    VERIFICATION.labels(verdict=report.verdict).inc()
    for c in report.checks:
        VERIFICATION_CHECKS.labels(check=check_label(c.check), result=c.verdict).inc()


def record_recommended(strategy: str, simulation: dict | None, affected: dict | None) -> None:
    """SIMULATED KPIs of a verified recommendation (values copied from the simulation result)."""
    try:
        sim_strategy = ((simulation or {}).get("strategies") or {}).get(strategy) or {}
        SIM_STRATEGY.labels(strategy=strategy if strategy in ("A", "B", "C") else "other").inc()
        for metric, key in ((SIM_PAX_HOURS, "total_passenger_hours"), (SIM_STRANDED, "stranded_passengers")):
            if isinstance(sim_strategy.get(key), (int, float)):
                metric.observe(sim_strategy[key])
        saved = 0.0 if strategy == "A" else sim_strategy.get("improvement_vs_A_passenger_hours")
        if isinstance(saved, (int, float)):
            SIM_PAX_HOURS_SAVED.observe(saved)
        n = (affected or {}).get("missed_connections_count")
        if isinstance(n, int):
            SIM_AFFECTED_CONNECTIONS.observe(n)
    except Exception as exc:              # malformed evidence must not break a verified run
        _failed(exc)
