"""Run the golden dataset and write measured results to docs/EVALUATION.md.

  python scripts/eval/run_golden.py            # baseline (+ agent if GROQ_API_KEY is set)

Only measured values are written. Agent metrics are reported as "not executed" without a key.
"""
from __future__ import annotations

import datetime as dt
import json
import statistics
import sys
import time

from railmind.baseline import BaselineRequest, run_baseline
from railmind.config import PROJECT_ROOT, load_settings
from railmind.tools.context import RunContext
from railmind.tools.contracts import Disruption, Journey
from railmind.tools.routing import find_alternative_routes
from railmind.tools.validation import verify_journey

GOLDEN = json.loads((PROJECT_ROOT / "tests" / "golden" / "scenarios.json").read_text(encoding="utf-8"))
NAMES = {"23r3": "Hannover Hbf", "csdf": "Lehrte", "e3z": "Peine", "4wxw": "Braunschweig Hbf", "bui6": "Wolfsburg Hbf"}
EXPECTED_TOOLS = {"resolve_station", "find_departures", "define_disruption", "simulate_strategy"}


def od(ans, s):
    r = (ans.get("strategies") or {}).get(s) or {}
    return (r.get("od_group") or {}).get("actual_arrival") if r.get("applicable") else None


def check(ans, sc) -> list[str]:
    exp, errs = sc["expected"], []
    if ans.get("final_status") != exp["final_status"]:
        errs.append(f"status {ans.get('final_status')} != {exp['final_status']}")
    if "trip_id" in exp and ans.get("disruption"):
        for s in ("A", "B"):
            want = exp[f"{s}_od_arrival"]
            if od(ans, s) != (want[:8] if want else None):
                errs.append(f"{s} arrival {od(ans, s)} != {want}")
        if exp["C_od_arrival_if_held"] and od(ans, "C") != exp["C_od_arrival_if_held"]:
            errs.append(f"C arrival {od(ans, 'C')} != {exp['C_od_arrival_if_held']}")
        rec = ans.get("recommendation")
        if rec and rec["journey"]["arrival"] != od(ans, rec["strategy"]):
            errs.append("recommended journey differs from its strategy outcome")
    return errs


def injected_invalid(ctx, journey: Journey, d: Disruption) -> tuple[int, int]:
    """Mutate a verified journey in known-bad ways; count how many the verifier flags as FAIL."""
    data = journey.model_dump()
    muts = [("legs", 0, {"arr_sec": data["legs"][0]["arr_sec"] - 300}),
            ("legs", -1, {"trip_id": "ghost"}),
            ("legs", 0, {"trip_service_date": ctx.service_date + dt.timedelta(days=3)}),
            ("legs", 0, {"board_seq": 10 ** 6})]
    if len(data["legs"]) > 1:
        muts.append(("legs", 1, {"dep_sec": data["legs"][0]["arr_sec"] + 60}))
    caught = 0
    for _, i, change in muts:
        bad = json.loads(json.dumps(data, default=str))
        bad["legs"][i].update(change)
        caught += verify_journey(ctx, Journey(**bad), d).verdict == "FAIL"
    return caught, len(muts)


def main() -> int:
    s = load_settings()
    rows, lat, caught, total, unverified, routes_checked = [], [], 0, 0, 0, 0
    for sc in [x for x in GOLDEN["scenarios"] if x["kind"] == "baseline"]:
        rq = sc["request"]
        req = BaselineRequest(service_date=dt.date.fromisoformat(rq["service_date"]),
                              origin=NAMES[rq["origin_station_id"]], destination=NAMES[rq["destination_station_id"]],
                              departure_time=rq["departure_time"], disruption_kind=rq["disruption_kind"],
                              delay_min=rq["delay_min"])
        t0 = time.perf_counter()
        ans = run_baseline(s.database_url, req, min_transfer_min=GOLDEN["min_transfer_min"])
        lat.append((time.perf_counter() - t0) * 1000)
        errs = check(ans, sc)
        rec = ans.get("recommendation")
        if rec and rec["verification"]["verdict"] != "PASS":
            unverified += 1
        if ans.get("disruption"):
            ctx = RunContext.create(s.database_url, req.service_date, min_transfer_min=GOLDEN["min_transfer_min"])
            d = Disruption(**{k: v for k, v in ans["disruption"].items() if k in Disruption.model_fields})
            r = find_alternative_routes(ctx, rq["origin_station_id"], rq["destination_station_id"],
                                        rq["departure_time"], disruption=d)
            for j in (r.data or {}).get("_journeys", []):
                routes_checked += 1
                journey = Journey(**j)
                if verify_journey(ctx, journey, d).verdict != "PASS":
                    errs.append(f"alternative {journey.journey_id} failed verification")
                c, t = injected_invalid(ctx, journey, d)
                caught, total = caught + c, total + t
        rows.append((sc["id"], sc["description"], ans.get("final_status"),
                     (rec or {}).get("strategy", "-"), (rec or {}).get("journey", {}).get("arrival", "-"),
                     "PASS" if not errs else "FAIL: " + "; ".join(errs), round(lat[-1])))
    agent = run_agent(s)
    write(rows, lat, unverified, routes_checked, caught, total, agent)
    print((PROJECT_ROOT / "docs" / "EVALUATION.md").read_text(encoding="utf-8"))
    return 0 if all(r[5] == "PASS" for r in rows) else 1


PROMPTS = {
    "G01": "The RE60 departing Peine at 07:23 is delayed by 30 minutes. Find a recovery strategy for passengers "
           "travelling to Wolfsburg.",
    "G02": "The RE60 departing Peine at 07:23 is delayed by 5 minutes. Find a recovery strategy for passengers "
           "travelling to Wolfsburg.",
    "G03": "The RE60 departing Peine at 07:23 is cancelled. Find a recovery strategy for passengers travelling to "
           "Wolfsburg.",
    "G04": "The RE70 departing Peine at 07:38 is delayed by 2 minutes. Find a recovery strategy for passengers "
           "travelling to Wolfsburg.",
}


def run_agent(s) -> dict | None:
    if s.groq_api_key is None or not s.groq_api_key.get_secret_value():
        return None
    from railmind.agent.graph import build_graph, run_turn
    from railmind.agent.llm import GroqClient
    key = s.groq_api_key.get_secret_value()
    llm = GroqClient(key, s.groq_model, s.groq_timeout_s)
    llm.check_model()
    by_id = {x["id"]: x for x in GOLDEN["scenarios"]}
    out = []
    for sid, prompt in PROMPTS.items():
        ans = run_turn(build_graph(llm, s.database_url), llm, s.database_url, prompt,
                       service_date=dt.date.fromisoformat(GOLDEN["service_date"]), secrets=[key])
        m = ans.get("metrics", {})
        out.append({"id": sid, "status": ans.get("final_status"), "errors": check(ans, by_id[sid]),
                    "tools_ok": EXPECTED_TOOLS <= set(m.get("tools_called", [])),
                    "tokens": m.get("token_usage", {}).get("total"), "cost": m.get("estimated_cost", {}).get("usd"),
                    "latency_ms": m.get("latency_ms", {}).get("end_to_end"), "llm_calls": m.get("llm_calls"),
                    "tool_calls": m.get("tool_calls")})
    return {"model": s.groq_model, "runs": out}


def write(rows, lat, unverified, routes_checked, caught, total, agent) -> None:
    ok = sum(r[5] == "PASS" for r in rows)
    L = ["# RailMind evaluation (measured)", "",
         f"Generated by `scripts/eval/run_golden.py` on {dt.datetime.now().isoformat(timespec='seconds')}.",
         f"Golden dataset `tests/golden/scenarios.json` v{GOLDEN['version']}, expectations from the independent "
         "oracle `scripts/eval/derive_golden_expectations.py` (stdlib only, no railmind import), source ZIP SHA-256 "
         f"`{GOLDEN['provenance']['source_zip_sha256']}`. MCT {GOLDEN['min_transfer_min']} min, max hold "
         f"{GOLDEN['max_hold_min']} min. Passenger numbers are SYNTHETIC; disruptions are SIMULATED.", "",
         "## Deterministic baseline", "",
         "| id | scenario | status | strategy | arrival | oracle check | latency ms |", "|---|---|---|---|---|---|---:|"]
    L += [f"| {a} | {b} | {c} | {d} | {e} | {f} | {g} |" for a, b, c, d, e, f, g in rows]
    L += ["", f"- Route correctness vs oracle: **{ok}/{len(rows)}** scenarios",
          f"- Recommendations published without PASS verification: **{unverified}**",
          f"- Alternative routes re-verified against the database: {routes_checked}",
          f"- Injected invalid routes flagged FAIL by the verifier: **{caught}/{total}**",
          f"- Baseline latency ms: median {statistics.median(lat):.0f}, max {max(lat):.0f} "
          f"(single local run, warm/cold cache mixed; not a benchmark)", "",
          "## Single agent (Groq)", ""]
    if agent is None:
        L += ["**Not executed**: `GROQ_API_KEY` is not set. No agent accuracy, token, cost or latency numbers are "
              "claimed. Agent control flow is covered by mocked-LLM tests (`tests/agent/`)."]
    else:
        L += [f"Model `{agent['model']}`; cost = list-price estimate.", "",
              "| id | status | oracle check | expected tools used | tokens | est. cost USD | latency ms | LLM calls "
              "| tool calls |", "|---|---|---|---|---:|---:|---:|---:|---:|"]
        L += [f"| {r['id']} | {r['status']} | {'PASS' if not r['errors'] else 'FAIL: ' + '; '.join(r['errors'])} | "
              f"{r['tools_ok']} | {r['tokens']} | {r['cost']} | {r['latency_ms']} | {r['llm_calls']} | "
              f"{r['tool_calls']} |" for r in agent["runs"]]
    L += ["", "## Not yet evaluated", "",
          "- Multi-agent architecture (out of scope for Phase 3).",
          "- Agent scenarios G09-G12 run only as mocked-LLM tests (`tests/agent/test_agent_graph.py`)."]
    (PROJECT_ROOT / "docs" / "EVALUATION.md").write_text("\n".join(L) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
