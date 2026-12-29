"""Offline comparison: granular (Phase 3/4) vs optimized (composite) toolsets on identical scenarios.

Both runs use the real groq SDK through a mocked HTTP transport, the real LangGraph agent, the real
tools on the main database (read-only), and independent verification. The "model" is a SCRIPTED IDEAL
AGENT per toolset: it chooses its next call from the previous tool result and re-plans on a
verification failure. So this measures what each architecture REQUIRES at best, not how a real LLM
behaves:
  exact:     LLM round trips, request size in characters (messages + tool schemas), tool time,
             outcome, strategy and verification vs the golden oracle
  estimate:  tokens = characters / 4 (no tokenizer for the model is available offline)
  not measured: LLM inference latency, 429s, real model choices (needs the approved live benchmark)

Exit code 1 if the optimized architecture is less correct than the granular one on any scenario, or any
recommendation fails fresh re-verification.

  python scripts/eval/compare_architectures.py [--split dev]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evaluators as E                      # noqa: E402
from mock_provider import MockProvider, last_tool, request_chars   # noqa: E402
from run_benchmark import GOLDEN, reverify, slim   # noqa: E402

from railmind.agent.graph import build_graph, run_turn   # noqa: E402
from railmind.agent.llm import GroqClient   # noqa: E402
from railmind.config import PROJECT_ROOT, load_settings   # noqa: E402
from railmind.tools.contracts import new_id   # noqa: E402

OUT = PROJECT_ROOT / "data" / "eval_runs"


class IdealAgent:
    """Scripted policy shared by both toolsets: same decisions, different tools."""

    def __init__(self, toolset: str, st: dict):
        self.toolset, self.st, self.step, self.mem = toolset, st, 0, {}

    def __call__(self, body: dict):
        last = body["messages"][-1]
        if last["role"] == "user" and last["content"].startswith("Verification FAILED"):
            self.mem["ranking"] = self.mem.get("ranking", [])[1:]          # next-ranked strategy
            return self._submit()
        r = last_tool(body) if self.step else None
        status = r.get("status") if r else None
        # which step produced r; NO_RESULT is a legitimate answer for affected connections and routes
        produced_by = {"granular": {2: "departures", 5: "routes", 6: "routes"}, "optimized": {1: "train", 2: "routes"}}
        what = produced_by[self.toolset].get(self.step)
        # same semantics as the deterministic baseline: an unidentified train needs clarification
        if status == "AMBIGUOUS" or (status == "NO_RESULT" and what in ("departures", "train")):
            return ("request_clarification", {"question": "Which train exactly?", "missing_fields": ["train"]})
        if r is not None and status != "OK" and not (status == "NO_RESULT" and what == "routes"):
            return ("report_unknown", {"reason": f"{status}: {str(r.get('message'))[:200]}"})
        self.step += 1
        return (self._granular if self.toolset == "granular" else self._composite)(r)

    def _submit(self):
        if not self.mem.get("ranking"):
            return ("report_unknown", {"reason": "no remaining verifiable strategy"})
        return ("submit_recommendation", {"strategy": self.mem["ranking"][0], "rationale": "Best ranked.",
                                          "simulation_result_id": self.mem["sim_id"]})

    def _composite(self, r):
        st = self.st
        if self.step == 1:
            return ("resolve_disruption_context", {"origin": st["origin"], "departure_from": st["departure_time"],
                                                   "destination": st["destination"], "kind": st["disruption_kind"],
                                                   "delay_min": st["delay_min"]})
        if self.step == 2:
            return ("analyse_disruption", {})
        if self.step == 3:
            return ("simulate_recovery_strategies", {})
        self.mem.update(ranking=r["data"]["ranking"], sim_id=r["result_id"])
        return self._submit()

    def _granular(self, r):
        st, m = self.st, self.mem
        if self.step == 1:
            return ("resolve_station", {"query": st["origin"]})
        if self.step == 2:
            m["o"] = r["data"]["station"]["station_id"]
            return ("find_departures", {"station_id": m["o"], "time_from": st["departure_time"],
                                        "time_to": st["departure_time"]})
        if self.step == 3:
            if r["data"]["count"] != 1:
                return ("request_clarification", {"question": "Which train?", "missing_fields": ["departure"]})
            m["trip"] = r["data"]["departures"][0]["trip_id"]
            return ("resolve_station", {"query": st["destination"]})
        if self.step == 4:
            m["d"] = r["data"]["station"]["station_id"]
            return ("define_disruption", {"kind": st["disruption_kind"], "trip_id": m["trip"],
                                          "from_station_id": m["o"], "delay_min": st["delay_min"]})
        if self.step == 5:
            return ("find_affected_connections", {})
        if self.step == 6:
            return ("find_alternative_routes", {"origin_station_id": m["o"], "destination_station_id": m["d"],
                                                "earliest_departure": st["departure_time"]})
        if self.step == 7:
            return ("simulate_strategy", {"origin_station_id": m["o"], "destination_station_id": m["d"]})
        s = r["data"]["strategies"]           # the same ranking rule a careful model would apply
        m["ranking"] = sorted((k for k, v in s.items() if v.get("applicable")),
                              key=lambda k: (s[k]["stranded_passengers"], s[k]["total_passenger_hours"], k))
        m["sim_id"] = r["result_id"]
        return self._submit()


def run_one(url: str, sc: dict, toolset: str) -> dict:
    agent = IdealAgent(toolset, sc["structured"])
    prov = MockProvider([agent] * 14)          # one policy object decides every round
    llm = GroqClient("mock-offline-key", "openai/gpt-oss-120b", client=prov.sdk, sleep=lambda s: None)
    t0 = time.perf_counter()
    ans = run_turn(build_graph(llm, url, toolset=toolset), llm, url, sc["prompt_n"],
                   service_date=dt.date.fromisoformat(sc["service_date"]), capture=True,
                   log_extra={"mocked": True, "scenario_id": sc["id"], "benchmark": "compare_architectures"})
    wall = (time.perf_counter() - t0) * 1000
    rec = {"arch": "V2", "track": "N", "final_status": ans["final_status"], "answer": slim(ans),
           "metrics": ans.get("metrics"), "eval": ans.get("eval"), "reverify": reverify(url, ans)}
    chars = [request_chars(b) for b in prov.requests]
    m = ans.get("metrics") or {}
    return {"scenario_id": sc["id"], "toolset": toolset, "final_status": ans["final_status"],
            "strategy": (ans.get("recommendation") or {}).get("strategy"),
            "status_ok": E.status_ok(rec, sc), "strategy_ok": E.strategy_correct(rec, sc),
            "end_to_end_ok": E.end_to_end(rec, sc), "coverage": E.strategy_coverage(rec),
            "reverify": rec["reverify"],
            "llm_rounds": len(prov.requests), "model_tool_calls": len(E.tools_called(rec)),
            "tool_operations": len([o for o in E.operations(rec)]), "composite_calls": E.composite_calls(rec),
            "request_chars_total": sum(chars), "request_chars_max": max(chars) if chars else 0,
            "est_tokens_total": round(sum(chars) / 4), "tool_ms": (m.get("latency_ms") or {}).get("tools"),
            "offline_wall_ms": round(wall, 1), "replans": m.get("replans")}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["dev"], default="dev", help="held-out stays untouched")
    a = ap.parse_args(argv)
    url = load_settings().database_url
    raw = json.loads((GOLDEN / f"{a.split}.json").read_text(encoding="utf-8"))
    scenarios = raw["scenarios"] if isinstance(raw, dict) else raw
    scenarios = [s for s in scenarios if s.get("structured") and s["expected"].get("status_v1") not in
                 (None, "NOT_EXPRESSIBLE") and s["category"] != "fault_injection"]
    rows = [run_one(url, sc, ts) for sc in scenarios for ts in ("granular", "optimized")]
    ex = new_id("arch")
    out = OUT / ex
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")

    def agg(ts):
        r = [x for x in rows if x["toolset"] == ts]
        n = len(r)
        med = lambda k: sorted(x[k] for x in r)[n // 2]
        return {"scenarios": n, "end_to_end_ok": sum(bool(x["end_to_end_ok"]) for x in r),
                "status_ok": sum(bool(x["status_ok"]) for x in r),
                "recommended": sum(x["final_status"] == "RECOMMENDED" for x in r),
                "reverify_pass": sum(x["reverify"] == "PASS" for x in r),
                "coverage_ok": sum(x["coverage"] is True for x in r),
                "llm_rounds_total": sum(x["llm_rounds"] for x in r), "llm_rounds_median": med("llm_rounds"),
                "request_chars_total": sum(x["request_chars_total"] for x in r),
                "request_chars_median": med("request_chars_total"), "est_tokens_median": med("est_tokens_total"),
                "tool_ms_median": sorted(t)[len(t) // 2] if (t := [x["tool_ms"] for x in r if x["tool_ms"] is not None])
                else None}

    summary = {"execution_id": ex, "split": a.split, "method": "scripted ideal agent, mocked provider",
               "granular": agg("granular"), "optimized": agg("optimized")}
    (out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(json.dumps(summary, indent=1))
    print(f"{'scenario':10}{'toolset':11}{'status':24}{'strat':6}{'e2e':5}{'rounds':7}{'chars':8}{'~tok':7}")
    for x in rows:
        print(f"{x['scenario_id']:10}{x['toolset']:11}{x['final_status']:24}{str(x['strategy']):6}"
              f"{'Y' if x['end_to_end_ok'] else 'N':5}{x['llm_rounds']:<7}{x['request_chars_total']:<8}"
              f"{x['est_tokens_total']:<7}")
    by = {(x["scenario_id"], x["toolset"]): x for x in rows}
    regress = [s["id"] for s in scenarios if by[(s["id"], "granular")]["end_to_end_ok"]
               and not by[(s["id"], "optimized")]["end_to_end_ok"]]
    bad = [x["scenario_id"] for x in rows if x["final_status"] == "RECOMMENDED" and x["reverify"] != "PASS"]
    print(f"results: {out}")
    if regress or bad:
        print(f"FAIL: optimized less correct on {regress}; re-verification failed on {bad}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
