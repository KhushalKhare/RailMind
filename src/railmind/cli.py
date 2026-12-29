"""RailMind CLI demo.

  python -m railmind.cli "A train from Peine is delayed by 30 minutes. Find a recovery strategy ..."
  python -m railmind.cli --baseline --origin Peine --destination Wolfsburg --departure 07:23 --delay 30

Agent mode needs GROQ_API_KEY in .env. Baseline mode is deterministic and needs no LLM.
Decision support only: nothing is ever executed on a real railway.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys

from railmind.config import load_settings

LABEL = {"real": "REAL", "derived": "DERIVED", "synthetic": "SYNTHETIC", "simulated": "SIMULATED"}


def _hm(t):
    return "-" if t is None else str(t)[:5]


FAILURE_STATUSES = ("ERROR", "LIMIT_REACHED", "ESCALATED_HUMAN_REVIEW", "UNKNOWN", "INVALID_INPUT")


def render(ans: dict) -> str:
    out: list[str] = []
    w = out.append
    w(f"RailMind  [{ans.get('architecture', '?')}]  status: {ans.get('final_status')}")
    w(f"request {ans.get('request_id')}  thread {ans.get('thread_id', '-')}  dataset {ans.get('dataset_id', '-')}"
      f"  service date {ans.get('service_date', '-')}")
    if ans.get("message"):
        w(f"\n{ans['message']}")
    if ans.get("clarification"):
        w(f"\nQUESTION: {ans['clarification']['question']}")
    d = ans.get("disruption")
    if d:
        what = f"+{d['delay_min']} min delay" if d["kind"] == "delay" else "cancellation"
        w(f"\n== Disruption [{LABEL['simulated']} scenario] ==\n  trip {d['trip_id']}"
          f"{' ' + d['line'] if d.get('line') else ''}: {what} from station {d.get('from_station_id')}")
    aff = ans.get("affected_connections") or {}
    if aff.get("count") is not None:
        w(f"\n== Affected connections [{LABEL['derived']} from {LABEL['real']} timetable, disruption "
          f"{LABEL['simulated']}] == {aff['count']}")
        for m in aff.get("items", [])[:8]:
            w(f"  {m['station']}: {m['connecting_line']} {m['connecting_trip_id']} dep {_hm(m['connecting_departure'])}"
              f" -> {m['connecting_destination']}  slack {m['planned_slack_min']} -> {m['new_slack_min']} min"
              f"  hold needed {m['hold_needed_min']} min")
    st = ans.get("strategies") or {}
    if st:
        w(f"\n== Strategies [{LABEL['simulated']}; passenger numbers {LABEL['synthetic']}: "
          f"{ans.get('synthetic_demand')}] ==")
        w(f"  {'':3}{'strategy':34}{'affected':>9}{'stranded':>9}{'avg delay':>10}{'pax-h':>9}{'vs A':>9}"
          f"{'your group':>12}")
        for s, r in st.items():
            if not r.get("applicable"):
                w(f"  {s:3}{r['name'][:33]:34}not applicable: {r.get('reason')}")
                continue
            od = (r.get("od_group") or {}).get("actual_arrival")
            w(f"  {s:3}{r['name'][:33]:34}{r['affected_passengers']:>9}{r['stranded_passengers']:>9}"
              f"{str(r['average_delay_min']):>10}{r['total_passenger_hours']:>9}"
              f"{str(r.get('improvement_vs_A_pct', '-')) + '%':>9}{_hm(od):>12}")
            for h in r.get("holds", []):
                w(f"       HYPOTHETICAL hold: {h['line']} {h['trip_id']} at {h['station']} +{h['minutes']} min")
    rec = ans.get("recommendation")
    if rec:
        j = rec["journey"]
        w(f"\n== Recommendation: strategy {rec['strategy']} ({rec['name']}) "
          f"[verification {rec['verification']['verdict']} {rec['verification']['checks_passed']}/"
          f"{rec['verification']['checks_total']} checks] ==")
        w(f"  depart {_hm(j['departure'])}, arrive {_hm(j['arrival'])} ({j['arrival_local']}), "
          f"{j['transfers']} transfer(s)")
        for l in j["legs"]:
            w(f"    {l['line'] or '?':6} {l['trip_id']:8} {l['from']} {_hm(l['dep'])} -> {l['to']} {_hm(l['arr'])}")
        if rec.get("agent_rationale_unverified"):
            w(f"  agent rationale (LLM prose, numbers NOT verified): {rec['agent_rationale_unverified']}")
    elif ans.get("final_status") == "ESCALATED_HUMAN_REVIEW":
        w("\n== No verified recommendation: ESCALATED TO HUMAN REVIEW ==")
    if ans.get("final_status") in FAILURE_STATUSES and ans.get("errors"):
        # sanitized at the source (railmind.agent.llm.sanitized_error); secrets are redacted again on print
        w("\n== Failure reason ==")
        for e in ans["errors"][-4:]:
            w(f"  - {str(e)[:400]}")
    if ans.get("assumptions"):
        w("\n== Assumptions ==")
        for a in ans["assumptions"]:
            w(f"  - {a}")
    if ans.get("data_labels"):
        w("\n== Data labels ==")
        for k, v in ans["data_labels"].items():
            w(f"  {LABEL[k]:9} {v}")
    m = ans.get("metrics")
    if m:
        c = m["estimated_cost"]
        cost = f"${c['usd']:.6f} (estimated, list price {c['retrieved']})" if c["usd"] is not None else "UNKNOWN"
        w(f"\n== Run metrics (measured) ==\n  tokens in/out/total {m['token_usage']['input']}/"
          f"{m['token_usage']['output']}/{m['token_usage']['total']}  cost {cost}\n"
          f"  latency ms llm {m['latency_ms']['llm']} tools {m['latency_ms']['tools']} "
          f"end-to-end {m['latency_ms']['end_to_end']}\n  llm calls {m['llm_calls']} tool calls {m['tool_calls']} "
          f"retries {m['llm_retries']} (waited {m.get('llm_retry_wait_ms', 0)} ms) replans {m['replans']}  "
          f"tools: {', '.join(m['tools_called'])}")
    elif ans.get("latency_ms") is not None:
        w(f"\n== Run metrics (measured) ==\n  end-to-end {ans['latency_ms']} ms, no LLM")
    w("\nDecision support only. Holding is a hypothetical simulation; nothing is executed on the railway.")
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="railmind.cli", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("request", nargs="?", help="natural-language request (agent mode)")
    ap.add_argument("--service-date", type=dt.date.fromisoformat, default=dt.date(2027, 1, 7))
    ap.add_argument("--thread-id")
    ap.add_argument("--baseline", action="store_true", help="deterministic pipeline, no LLM")
    ap.add_argument("--origin")
    ap.add_argument("--destination")
    ap.add_argument("--departure", help="departure of the disrupted train at the origin, HH:MM")
    ap.add_argument("--delay", type=int, help="delay minutes (omit with --cancel)")
    ap.add_argument("--cancel", action="store_true")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    s = load_settings()

    if a.baseline:
        from railmind.baseline import BaselineRequest, run_baseline
        if not (a.origin and a.destination):
            ap.error("--baseline needs --origin and --destination")
        ans = run_baseline(s.database_url, BaselineRequest(
            service_date=a.service_date, origin=a.origin, destination=a.destination, departure_time=a.departure,
            disruption_kind="cancellation" if a.cancel else "delay", delay_min=None if a.cancel else a.delay),
            min_transfer_min=s.min_transfer_min)
        print(render(ans))
        return 0

    if not a.request:
        ap.error("give a request, or use --baseline")
    if s.groq_api_key is None or not s.groq_api_key.get_secret_value():
        print("GROQ_API_KEY is not set in .env: agent mode unavailable. Use --baseline for the deterministic "
              "pipeline.", file=sys.stderr)
        return 2
    import time

    from railmind.observability import enable_persistent_metrics
    from railmind.config import PROJECT_ROOT
    # before prometheus_client is imported; never raises (a relative path is relative to the project)
    enable_persistent_metrics(None if s.metrics_dir.lower() == "off" else PROJECT_ROOT / s.metrics_dir)
    from railmind.agent import metrics
    from railmind.agent.graph import build_graph, run_turn
    from railmind.agent.llm import GroqClient, LLMError
    from railmind.agent.telemetry import _redact
    from railmind import tracing
    # OTLP/HTTP to Jaeger (OTEL_EXPORTER_OTLP_ENDPOINT, default http://127.0.0.1:4318; RAILMIND_TRACING=off
    # disables it); never raises, and an unreachable collector does not block the run
    tracing.init_tracing("railmind")
    t0 = time.perf_counter()
    key = s.groq_api_key.get_secret_value()
    llm = GroqClient(key, s.groq_model, s.groq_timeout_s)
    metrics_file = os.environ.get("RAILMIND_METRICS_FILE")
    try:
        try:
            llm.check_model()
        except LLMError as exc:
            print(_redact(f"Groq unavailable: {exc}", [key]), file=sys.stderr)
            return 1
        graph = build_graph(llm, s.database_url)
        metrics.STARTUP_SECONDS.observe(time.perf_counter() - t0)
        text, thread = a.request, a.thread_id
        while True:
            ans = run_turn(graph, llm, s.database_url, text, service_date=a.service_date, thread_id=thread,
                           secrets=[key])
            print(_redact(render(ans), [key]))
            if ans.get("final_status") != "NEEDS_CLARIFICATION" or not sys.stdin.isatty():
                return 0
            thread = ans["thread_id"]
            text = input("\nyour answer> ").strip()
            if not text:
                return 0
    finally:
        if metrics_file:                  # Prometheus textfile-collector format
            metrics.export_textfile(metrics_file)
        tracing.shutdown()                # flush pending spans before the process exits (bounded)


if __name__ == "__main__":
    raise SystemExit(main())
