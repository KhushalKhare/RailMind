"""Generates the provisioned Grafana dashboard monitoring/grafana/dashboards/railmind_agent.json.

  .venv/Scripts/python scripts/monitoring/build_dashboard.py

PromQL conventions (see docs/ARCHITECTURE.md, "Production observability"):
- "all time" = cumulative values served by the persistent exporter (since the metrics store was created);
  counters are summed directly, which is exact. "per hour" trends use increase(...[1h]).
- Empty data: `or vector(0)` for counts; ratios divide by `(... > 0)` so 0 runs give "no data", not NaN.
- Percentiles are histogram_quantile bucket ESTIMATES, shown only with at least MIN_N observations and
  always next to the sample count n and the exact mean.
- LLM call time includes retry waits; the split panel subtracts the retry wait so nothing is counted twice.
- Cost is an ESTIMATE at list price. Business KPIs are SIMULATED with SYNTHETIC demand.
"""
from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[2] / "monitoring" / "grafana" / "dashboards" / "railmind_agent.json"
DS = {"type": "prometheus", "uid": "railmind-prometheus"}
MIN_N = 5
FAILED = 'final_status=~"UNKNOWN|ERROR|LIMIT_REACHED|INVALID_INPUT"'
RUNS = "sum(railmind_agent_run_seconds_count)"

_panels: list[dict] = []
_y = 0
_x = 0
_row_h = 0


def _place(w: int, h: int) -> dict:
    global _x, _y, _row_h
    if _x + w > 24:
        _x, _y, _row_h = 0, _y + _row_h, 0
    pos = {"x": _x, "y": _y, "w": w, "h": h}
    _x += w
    _row_h = max(_row_h, h)
    return pos


def row(title: str) -> None:
    global _x, _y, _row_h
    _y, _x, _row_h = _y + _row_h, 0, 0
    _panels.append({"type": "row", "title": title, "collapsed": False, "panels": [],
                    "gridPos": {"x": 0, "y": _y, "w": 24, "h": 1}})
    _y += 1


def text(content: str, w: int = 24, h: int = 4) -> None:
    _panels.append({"type": "text", "title": "", "gridPos": _place(w, h),
                    "options": {"mode": "markdown", "content": content}})


def panel(kind: str, title: str, targets: list[tuple[str, str]], *, unit: str = "short", w: int = 6, h: int = 5,
          desc: str = "", instant: bool | None = None, decimals: int | None = None, no_value: str = "no data yet"):
    instant = kind != "timeseries" if instant is None else instant
    defaults = {"unit": unit, "noValue": no_value}
    if decimals is not None:
        defaults["decimals"] = decimals
    p = {"type": kind, "title": title, "description": desc, "datasource": DS, "gridPos": _place(w, h),
         "fieldConfig": {"defaults": defaults, "overrides": []},
         "targets": [{"refId": chr(65 + i), "datasource": DS, "expr": expr, "legendFormat": legend,
                      "instant": instant, "range": not instant} for i, (expr, legend) in enumerate(targets)]}
    if kind in ("stat", "bargauge", "piechart"):
        p["options"] = {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                        "textMode": "value_and_name"} if kind == "stat" else \
                       {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}}
    if kind == "table":
        for t in p["targets"]:
            t["format"] = "table"
        p["transformations"] = [{"id": "merge", "options": {}}]
    _panels.append(p)


def latency(title: str, metric: str, desc: str, w: int = 8) -> None:
    """n, exact mean and gated p50/p95/p99 estimates of a histogram (all time)."""
    n = f"sum({metric}_count)"
    gate = f" and on() ({n} >= {MIN_N})"
    q = lambda p: f"histogram_quantile({p}, sum by (le) ({metric}_bucket)){gate}"
    panel("stat", title, [(f"{n} or vector(0)", "n"), (f"sum({metric}_sum) / ({n} > 0)", "mean"),
                          (q(0.5), "p50 (est.)"), (q(0.95), "p95 (est.)"), (q(0.99), "p99 (est.)")],
          unit="s", w=w, decimals=3,
          desc=desc + f" Percentiles are bucket estimates, hidden below n={MIN_N}; the mean is exact.")


def build() -> dict:
    text("**RailMind agent monitoring.** *All time* = cumulative since the persistent metrics store "
         "(`data/metrics/store`) was created; it survives CLI exits and container restarts. Counts are per "
         "agent **turn** (a clarification answer is a new turn). Cost is an **estimate** at list price. "
         "Section F is **SIMULATED** with **SYNTHETIC** passenger demand: no measured operational savings. "
         f"Percentiles are histogram estimates and are hidden below {MIN_N} observations.", h=3)

    row("A. Agent execution")
    panel("stat", "Total runs (all time)", [(f"{RUNS} or vector(0)", "runs")], decimals=0)
    panel("stat", "Verified recommendations", [(f'sum(railmind_agent_run_seconds_count{{final_status="RECOMMENDED"}}) or vector(0)', "RECOMMENDED")], decimals=0)
    panel("stat", "Unknown / error / limit outcomes", [(f"sum(railmind_agent_run_seconds_count{{{FAILED}}}) or vector(0)", "unknown/error")], decimals=0)
    panel("stat", "Human-review escalations", [('sum(railmind_agent_run_seconds_count{final_status="ESCALATED_HUMAN_REVIEW"}) or vector(0)', "escalated")], decimals=0)
    panel("stat", "Recommendation success rate", [(f'(sum(railmind_agent_run_seconds_count{{final_status="RECOMMENDED"}}) or vector(0)) / ({RUNS} > 0)', "RECOMMENDED / runs")],
          unit="percentunit", w=6, desc="Share of agent turns that ended with an independently verified recommendation.")
    panel("stat", "LLM rounds per run (mean, by toolset)", [("sum by (toolset) (railmind_agent_llm_rounds_sum) / (sum by (toolset) (railmind_agent_llm_rounds_count) > 0)", "{{toolset}}")], decimals=2, w=6)
    panel("stat", "Provider HTTP attempts per run (mean)", [(f"(sum(railmind_llm_provider_attempts_total) or vector(0)) / ({RUNS} > 0)", "attempts / run")], decimals=2, w=6,
          desc="Includes retries. Rounds count agent LLM calls; attempts count HTTP requests.")
    panel("bargauge", "Runs by final status (all time)", [("sum by (final_status) (railmind_agent_run_seconds_count)", "{{final_status}}")], w=6, decimals=0)
    panel("timeseries", "Runs per hour by final status", [("sum by (final_status) (increase(railmind_agent_run_seconds_count[1h]))", "{{final_status}}")], w=24, h=7)

    row("B. LLM performance (latency)")
    latency("End-to-end run latency", "railmind_agent_run_seconds", "One agent turn, including LLM, tools, retry waits and verification.")
    latency("LLM call latency (incl. retry waits)", "railmind_llm_call_seconds", "Wall time of one agent LLM call including its retries and their waits.")
    latency("Tool execution latency (all tools)", "railmind_tool_seconds", "Deterministic tool execution.")
    latency("Startup latency", "railmind_startup_seconds", "CLI: settings, model check, graph build.")
    latency("Retry waiting", "railmind_llm_retry_wait_seconds", "Time slept before LLM retries (provider guidance or backoff).")
    latency("Verification latency", "railmind_verification_seconds", "Independent verification of one submitted recommendation.")
    panel("bargauge", "LLM time split (all time, no double counting)",
          [("sum(railmind_llm_call_seconds_sum) - (sum(railmind_llm_retry_wait_seconds_sum) or vector(0))", "LLM request time (excl. retry wait)"),
           ("sum(railmind_llm_retry_wait_seconds_sum) or vector(0)", "retry wait")], unit="s", w=12,
          desc="railmind_llm_call_seconds includes retry waits; the wait is subtracted here and shown separately.")
    panel("timeseries", "End-to-end p95 per hour (estimate, n >= 5 in the hour)",
          [(f"histogram_quantile(0.95, sum by (le) (increase(railmind_agent_run_seconds_bucket[1h]))) and on() (sum(increase(railmind_agent_run_seconds_count[1h])) >= {MIN_N})", "p95 (est.)"),
           ("sum(increase(railmind_agent_run_seconds_count[1h]))", "n per hour")], unit="s", w=12)

    row("C. Tokens and cost (cost = ESTIMATE at list price)")
    for d in ("input", "output"):
        panel("stat", f"{d.capitalize()} tokens (all time)", [(f'sum(railmind_llm_tokens_total{{direction="{d}"}}) or vector(0)', d)], decimals=0, w=4)
    panel("stat", "Total tokens (all time)", [("sum(railmind_llm_tokens_total) or vector(0)", "total")], decimals=0, w=4)
    panel("stat", "Estimated total cost (USD)", [("sum(railmind_llm_estimated_cost_usd_total) or vector(0)", "estimated USD")], unit="currencyUSD", decimals=4, w=4)
    panel("stat", "Estimated cost per run (USD)", [(f"(sum(railmind_llm_estimated_cost_usd_total) or vector(0)) / ({RUNS} > 0)", "estimated USD / run")], unit="currencyUSD", decimals=5, w=4)
    panel("stat", "Tokens per run (mean)", [(f"(sum(railmind_llm_tokens_total) or vector(0)) / ({RUNS} > 0)", "tokens / run")], decimals=0, w=4)
    panel("timeseries", "Tokens per hour by direction", [("sum by (direction) (increase(railmind_llm_tokens_total[1h]))", "{{direction}}")], w=12, h=7)
    panel("timeseries", "Estimated cost per hour (USD)", [("sum(increase(railmind_llm_estimated_cost_usd_total[1h]))", "estimated USD")], unit="currencyUSD", w=12, h=7)

    row("D. Reliability")
    panel("stat", "HTTP 429 rate limits", [('sum(railmind_llm_provider_errors_total{kind="rate_limited"}) or vector(0)', "429")], decimals=0, w=4)
    panel("stat", "Provider tool-validation failures", [('sum(railmind_llm_provider_errors_total{kind="tool_use_failed"}) or vector(0)', "400 tool_use_failed")], decimals=0, w=4)
    panel("stat", "Timeouts and deadlines", [('sum(railmind_llm_provider_errors_total{kind=~"timeout|deadline"}) or vector(0)', "timeout/deadline")], decimals=0, w=4)
    panel("stat", "LLM retries", [("sum(railmind_llm_retries_total) or vector(0)", "retries")], decimals=0, w=4)
    panel("stat", "Human-review escalations", [('sum(railmind_agent_run_seconds_count{final_status="ESCALATED_HUMAN_REVIEW"}) or vector(0)', "escalated")], decimals=0, w=4)
    panel("stat", "Metrics pipeline health", [('min(up{job="railmind"})', "exporter up"), ("min(railmind_metrics_store_read_ok)", "store read ok"),
                                               ("max(railmind_metrics_store_files)", "store files")], decimals=0, w=4,
          desc="up = Prometheus reaches the exporter; read ok = all store files were read (all-or-nothing).")
    panel("bargauge", "Recovery outcomes", [("sum by (outcome) (railmind_agent_tool_validation_recovery_total)", "{{outcome}}")], decimals=0, w=8)
    panel("bargauge", "Verification verdicts", [("sum by (verdict) (railmind_verification_total)", "{{verdict}}")], decimals=0, w=8)
    panel("bargauge", "Provider errors by kind (all time)", [("sum by (kind) (railmind_llm_provider_errors_total)", "{{kind}}")], decimals=0, w=8)
    panel("timeseries", "Provider errors per hour by kind", [("sum by (kind) (increase(railmind_llm_provider_errors_total[1h]))", "{{kind}}")], w=24, h=7)

    row("E. Tools")
    panel("piechart", "Tool calls by kind (composite / granular / control)", [("sum by (kind) (railmind_tool_calls_total)", "{{kind}}")], w=8, h=7)
    panel("bargauge", "Underlying operations run inside composites", [("sum by (operation) (railmind_tool_operations_total)", "{{operation}}")], decimals=0, w=8, h=7)
    panel("bargauge", "Tool usage distribution", [("sum by (tool) (railmind_tool_calls_total)", "{{tool}}")], decimals=0, w=8, h=7)
    panel("table", "Tool latency by tool (all time)",
          [("sum by (tool) (railmind_tool_seconds_count)", "n"),
           ("sum by (tool) (railmind_tool_seconds_sum) / (sum by (tool) (railmind_tool_seconds_count) > 0)", "mean s"),
           (f"histogram_quantile(0.95, sum by (le, tool) (railmind_tool_seconds_bucket)) and on(tool) (sum by (tool) (railmind_tool_seconds_count) >= {MIN_N})", "p95 s (est.)")],
          unit="short", w=8, h=8)
    panel("bargauge", "Tool failures (non-OK results)", [('sum by (tool, status) (railmind_tool_results_total{status!="OK"})', "{{tool}} {{status}}")], decimals=0, w=8, h=8,
          desc="NO_RESULT can be a legitimate outcome (e.g. no alternative route). INVALID_ARGS = rejected before execution.")
    panel("bargauge", "Repeated tool calls (same tool again in a thread)", [("sum by (tool) (railmind_tool_repeated_calls_total)", "{{tool}}")], decimals=0, w=8, h=8,
          desc="Repeats are not always wrong (re-plan after verification failure, clarification).")

    row("F. Business KPIs: SIMULATED (synthetic demand). Not measured operational savings")
    text("Recorded only for recommendations that **passed independent verification**. Passenger numbers are "
         "**SYNTHETIC** (the GTFS feed has no demand data) and every outcome is a **simulation**. "
         "*Saved* = simulated passenger-hours vs strategy A (no intervention) for the same disruption.", h=3)
    panel("piechart", "SIMULATED: recommended strategy distribution", [("sum by (strategy) (railmind_sim_recommended_strategy_total)", "strategy {{strategy}}")], w=6, h=7)
    sim = lambda m: f"sum({m}_sum) / (sum({m}_count) > 0)"
    panel("stat", "SIMULATED: passenger-hours of delay (mean per recommendation)", [(sim("railmind_sim_passenger_hours"), "mean"), ("sum(railmind_sim_passenger_hours_count) or vector(0)", "n")], decimals=2, w=6, h=7)
    panel("stat", "SIMULATED: passenger-hours saved vs no intervention", [("sum(railmind_sim_passenger_hours_saved_sum) or vector(0)", "total"), (sim("railmind_sim_passenger_hours_saved"), "mean")], decimals=2, w=6, h=7)
    panel("stat", "SIMULATED: stranded passengers / affected connections (mean)", [(sim("railmind_sim_stranded_passengers"), "stranded (synthetic pax)"), (sim("railmind_sim_affected_connections"), "missed connections")], decimals=2, w=6, h=7)
    panel("bargauge", "Verification checks by result (all time)", [("sum by (result) (railmind_verification_checks_total)", "{{result}}")], decimals=0, w=8, h=8)
    panel("table", "Verification checks by check and result", [("sum by (check, result) (railmind_verification_checks_total)", "{{check}} {{result}}")], w=16, h=8)

    for i, p in enumerate(_panels, start=1):
        p["id"] = i
    return {"uid": "railmind-agent", "title": "RailMind agent", "tags": ["railmind", "llmops"], "editable": False,
            "schemaVersion": 41, "version": 1, "time": {"from": "now-7d", "to": "now"}, "refresh": "1m",
            "timezone": "browser", "templating": {"list": []}, "annotations": {"list": []}, "panels": _panels}


if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(build(), indent=2) + "\n", encoding="utf-8")
    print(f"{len(_panels)} panels -> {OUT}")
