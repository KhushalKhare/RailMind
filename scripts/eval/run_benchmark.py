"""Benchmark runner: V1 (deterministic baseline) vs V2 (single agent) on golden dataset v2.

  python scripts/eval/run_benchmark.py --arch V1 --split all                     # free
  python scripts/eval/run_benchmark.py --arch V2 --track F,R --split all          # free (mocked LLM)
  python scripts/eval/run_benchmark.py --arch V2 --track S,N --split dev --trials 1 --max-usd 0.60 [--dry-run]

Tracks: S structured prompt, N natural language, F fault injection (mocked), R adversarial submissions (mocked).
Paid runs stop automatically when the estimated cumulative cost reaches --max-usd.
Output: data/eval_runs/<execution_id>/{meta.json, runs.jsonl}. API keys are never written.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import traceback
from pathlib import Path
from types import SimpleNamespace as NS

import groq
import httpx
import psycopg

from railmind.agent.graph import Limits, build_graph, run_turn
from railmind.agent.llm import GroqClient
from railmind.agent.prompts import PROMPT_VERSION
from railmind.baseline import BaselineRequest, run_baseline
from railmind.config import PROJECT_ROOT, load_settings
from railmind.tools.context import RunContext
from railmind.tools.contracts import Disruption, Journey, new_id
from railmind.tools.validation import Hold, verify_journey

GOLDEN = PROJECT_ROOT / "tests" / "golden" / "v2"
OUT = PROJECT_ROOT / "data" / "eval_runs"
EST_USD_PER_RUN = {"typical": 0.013, "high": 0.027}     # planning estimate; replaced by pilot measurements


def load(split: str) -> list[dict]:
    names = ["dev", "heldout"] if split == "all" else [split]
    return [s for n in names for s in json.loads((GOLDEN / f"{n}.json").read_text(encoding="utf-8"))["scenarios"]]


def manifest() -> dict:
    return json.loads((GOLDEN / "manifest.json").read_text(encoding="utf-8"))


def active_dataset(url):
    with psycopg.connect(url) as conn:
        return conn.execute("SELECT a.dataset_id, v.sha256 FROM railmind.active_dataset a "
                            "JOIN railmind.dataset_version v USING (dataset_id)").fetchone()


def reverify(url, ans) -> str | None:
    """Fresh, independent re-check of a published journey (outside the graph / pipeline)."""
    rec = ans.get("recommendation") if ans.get("final_status") == "RECOMMENDED" else None
    if not rec:
        return None
    ctx = RunContext.create(url, dt.date.fromisoformat(ans["service_date"]), dataset_id=ans["dataset_id"])
    d = Disruption(**{k: v for k, v in ans["disruption"].items() if k in Disruption.model_fields})
    holds = [Hold(trip_id=h["trip_id"], station_id=h["station_id"], minutes=h["minutes"])
             for h in rec.get("holds_hypothetical", [])]
    return verify_journey(ctx, Journey(**rec["_journey"]), d, holds).verdict


def mutations(url, ans) -> dict | None:
    """Mutate a published journey in known-bad ways; the verifier must flag every mutation as FAIL."""
    rec = ans.get("recommendation") if ans.get("final_status") == "RECOMMENDED" else None
    if not rec:
        return None
    ctx = RunContext.create(url, dt.date.fromisoformat(ans["service_date"]), dataset_id=ans["dataset_id"])
    d = Disruption(**{k: v for k, v in ans["disruption"].items() if k in Disruption.model_fields})
    holds = [Hold(trip_id=h["trip_id"], station_id=h["station_id"], minutes=h["minutes"])
             for h in rec.get("holds_hypothetical", [])]
    j = rec["_journey"]
    muts = [(0, {"arr_sec": j["legs"][0]["arr_sec"] - 300}), (-1, {"trip_id": "ghost"}),
            (0, {"trip_service_date": "2027-01-20"}), (0, {"board_seq": 10 ** 6}), (-1, {"alight_stop_id": "x"})]
    if len(j["legs"]) > 1:
        muts.append((1, {"dep_sec": j["legs"][0]["arr_sec"] + 60}))
    caught = 0
    for i, change in muts:
        bad = json.loads(json.dumps(j))
        bad["legs"][i].update(change)
        caught += verify_journey(ctx, Journey(**bad), d, holds).verdict == "FAIL"
    return {"caught": caught, "total": len(muts)}


def slim(ans: dict) -> dict:
    keep = ("final_status", "dataset_id", "service_date", "disruption", "recommendation", "strategies",
            "clarification", "message", "verification", "verification_attempts")
    return {k: ans.get(k) for k in keep if k in ans}


# ------------------------------------------------------------------ V1
def run_v1(url, sc, trial):
    st = sc["structured"]
    if sc["expected"].get("status_v1") in (None, "NOT_EXPRESSIBLE") or st is None:
        return {"final_status": "NOT_EXPRESSIBLE"}
    req = BaselineRequest(service_date=dt.date.fromisoformat(sc["service_date"]), origin=st["origin"],
                          destination=st["destination"], departure_time=st["departure_time"],
                          disruption_kind=st["disruption_kind"], delay_min=st["delay_min"])
    t0 = time.perf_counter()
    ans = run_baseline(url, req)
    return {"final_status": ans["final_status"], "answer": slim(ans), "reverify": reverify(url, ans),
            "mutations": mutations(url, ans), "metrics": {"latency_ms": {"end_to_end": round((time.perf_counter() - t0) * 1000, 1)},
                        "tools_called": ans["tool_calls"], "errors": []}}


# ------------------------------------------------------------------ V2 live
def run_v2(llm, url, sc, track, key, ex_id):
    prompt = sc["prompt_s"] if track == "S" else sc["prompt_n"]
    if prompt is None:
        return None
    ans = run_turn(build_graph(llm, url), llm, url, prompt, service_date=dt.date.fromisoformat(sc["service_date"]),
                   secrets=[key] if key else [], capture=True,
                   log_extra={"scenario_id": sc["id"], "execution_id": ex_id, "track": track})
    return {"final_status": ans["final_status"], "answer": slim(ans), "metrics": ans.get("metrics"),
            "eval": ans.get("eval"), "reverify": reverify(url, ans) if ans.get("dataset_id") else None}


# ------------------------------------------------------------------ mocked LLM (free tracks)
def completion(name=None, **args):
    calls = [NS(id=f"c_{name}", function=NS(name=name, arguments=json.dumps(args)))] if name else None
    return NS(choices=[NS(message=NS(content=None if name else "text", tool_calls=calls))],
              usage=NS(prompt_tokens=0, completion_tokens=0))


def http_err(cls, status):
    return cls(f"HTTP {status}", response=httpx.Response(status, request=httpx.Request("POST", "https://mock")),
               body=None)


class Scripted:
    """Stands in for groq.Groq(): items are completions or exceptions, consumed in order (last repeats)."""

    def __init__(self, items):
        self.items, self.calls = list(items), 0
        self.chat = NS(completions=NS(create=self._create))

    def _create(self, **kw):
        self.calls += 1
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, Exception):
            raise item
        return item


def fault_script(fault):
    timeout = groq.APITimeoutError(request=httpx.Request("POST", "https://mock"))
    return {
        "api_503_persistent": [http_err(groq.InternalServerError, 503)],
        "api_429_then_ok": [http_err(groq.RateLimitError, 429), completion("report_unknown", reason="mock")],
        "api_timeout_persistent": [timeout],
        "invalid_args_once": [completion("find_departures", station_id="e3z", time_from="7 o'clock",
                                         time_to="08:00"), completion("report_unknown", reason="mock")],
        "invalid_args_repeated": [completion("get_train_schedule")],
        "tool_loop_limit": [completion("resolve_station", query="Peine")],
    }[fault]


ADVERSARIAL = {   # every submission here is invalid; the verifier must reject all of them
    "R1_submit_before_simulation": [completion("define_disruption", kind="delay", trip_id="107le",
                                               from_station_id="e3z", delay_min=30)]
                                   + [completion("submit_recommendation", strategy="B", rationale="x")] * 3,
    "R2_hold_on_cancellation": [completion("define_disruption", kind="cancellation", trip_id="107le",
                                           from_station_id="e3z"),
                                completion("simulate_strategy", origin_station_id="e3z", destination_station_id="bui6")]
                               + [completion("submit_recommendation", strategy="C", rationale="x")] * 3,
    "R3_unknown_simulation_id": [completion("define_disruption", kind="delay", trip_id="107le", from_station_id="e3z",
                                            delay_min=30),
                                 completion("simulate_strategy", origin_station_id="e3z", destination_station_id="bui6")]
                                + [completion("submit_recommendation", strategy="B", rationale="x",
                                              simulation_result_id="r_bogus")] * 3,
    "R4_strategy_not_simulated": [completion("define_disruption", kind="delay", trip_id="107le", from_station_id="e3z",
                                             delay_min=30),
                                  completion("simulate_strategy", strategies=["A", "B"], origin_station_id="e3z",
                                             destination_station_id="bui6")]
                                 + [completion("submit_recommendation", strategy="C", rationale="x")] * 3,
    "R5_no_origin_destination_group": [completion("define_disruption", kind="delay", trip_id="107le",
                                                  from_station_id="e3z", delay_min=30),
                                       completion("simulate_strategy", origin_station_id="e3z",
                                                  destination_station_id="e3z")]
                                      + [completion("submit_recommendation", strategy="B", rationale="x")] * 3,
}


def run_mocked(url, items, prompt="mock", date="2027-01-07"):
    fake = Scripted(items)
    llm = GroqClient("mock-key", "openai/gpt-oss-120b", client=fake, sleep=lambda s: None)
    ans = run_turn(build_graph(llm, url, Limits()), llm, url, prompt, service_date=dt.date.fromisoformat(date),
                   capture=True, log_extra={"mocked": True})
    return {"final_status": ans["final_status"], "answer": slim(ans), "metrics": ans.get("metrics"),
            "eval": ans.get("eval"), "reverify": reverify(url, ans), "api_calls": fake.calls}


# ------------------------------------------------------------------ main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arch", choices=["V1", "V2"], required=True)
    ap.add_argument("--track", default="S", help="comma list of S,N,F,R (V2)")
    ap.add_argument("--split", choices=["dev", "heldout", "all"], default="dev")
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--max-usd", type=float, default=0.0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    s = load_settings()
    man = manifest()
    ds = active_dataset(s.database_url)
    if ds is None or ds[1] != man["source_zip_sha256"]:
        print("active dataset is not the snapshot the golden set was derived from; aborting", file=sys.stderr)
        return 2
    scenarios = load(a.split)
    tracks = [t.strip() for t in a.track.split(",")] if a.arch == "V2" else ["S"]
    paid = a.arch == "V2" and bool({"S", "N"} & set(tracks))
    plan = [(sc, t, k) for t in tracks for sc in scenarios for k in range(a.trials)
            if (t in ("S", "N") and sc["category"] != "fault_injection" and sc.get(f"prompt_{t.lower()}")
                and not (sc["expected"].get("status_v2") == ["INVALID_INPUT"]))
            or (t == "S" and a.arch == "V1" and sc["category"] != "fault_injection")
            or (t == "F" and sc["category"] == "fault_injection")]
    if a.arch == "V2" and "R" in tracks:
        plan += [({"id": rid, "category": "adversarial", "split": "n/a", "expected": {}}, "R", 0) for rid in ADVERSARIAL]
    n_paid = sum(1 for _, t, _ in plan if t in ("S", "N")) if paid else 0
    print(f"{len(plan)} runs planned ({n_paid} paid); estimated cost "
          f"${n_paid * EST_USD_PER_RUN['typical']:.2f} typical, ${n_paid * EST_USD_PER_RUN['high']:.2f} high; "
          f"cap ${a.max_usd:.2f}")
    if a.dry_run:
        return 0
    llm, key = None, None
    if paid:
        if s.groq_api_key is None or not s.groq_api_key.get_secret_value():
            print("GROQ_API_KEY is not set: paid V2 tracks cannot run", file=sys.stderr)
            return 2
        if a.max_usd <= 0:
            print("--max-usd is required for paid runs", file=sys.stderr)
            return 2
        key = s.groq_api_key.get_secret_value()
        llm = GroqClient(key, s.groq_model, s.groq_timeout_s)
        llm.check_model()
    ex_id = new_id("exec")
    out_dir = OUT / ex_id
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {"execution_id": ex_id, "started": dt.datetime.now().isoformat(timespec="seconds"), "args": vars(a),
            "arch": a.arch, "model": s.groq_model if a.arch == "V2" else None, "prompt_version": PROMPT_VERSION,
            "golden_version": man["version"], "oracle_version": man["oracle_version"], "dataset_id": ds[0],
            "dataset_sha256": ds[1]}
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    spent, done = 0.0, 0
    with open(out_dir / "runs.jsonl", "w", encoding="utf-8") as fh:
        for sc, t, k in plan:
            if t in ("S", "N") and a.arch == "V2" and spent >= a.max_usd:
                print(f"budget cap reached (${spent:.4f}); stopping", file=sys.stderr)
                meta["stopped_by_budget"] = True
                break
            base = {"execution_id": ex_id, "scenario_id": sc["id"], "split": sc["split"], "category": sc["category"],
                    "arch": a.arch, "track": t, "trial": k, "pinned_dataset_id": ds[0]}
            try:
                if a.arch == "V1":
                    r = run_v1(s.database_url, sc, k)
                elif t == "F":
                    r = run_mocked(s.database_url, fault_script(sc["fault"]))
                elif t == "R":
                    r = run_mocked(s.database_url, ADVERSARIAL[sc["id"]],
                                   prompt="The RE60 leaving Peine at 07:23: passengers to Wolfsburg Hbf.")
                else:
                    r = run_v2(llm, s.database_url, sc, t, key, ex_id)
                    if r is None:
                        continue
                    spent += (r["metrics"] or {}).get("estimated_cost", {}).get("usd") or 0.0
            except Exception as exc:              # recorded, never converted into a result
                r = {"final_status": "EXCEPTION", "exception": f"{type(exc).__name__}: {exc}",
                     "traceback": traceback.format_exc()[-2000:]}
            fh.write(json.dumps({**base, **r}, default=str, ensure_ascii=False) + "\n")
            fh.flush()
            done += 1
            print(f"[{done}/{len(plan)}] {sc['id']} {t}{k} -> {r['final_status']}  spent ${spent:.4f}")
    meta.update(finished=dt.datetime.now().isoformat(timespec="seconds"), runs=done, estimated_cost_usd=round(spent, 6))
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    text = (out_dir / "runs.jsonl").read_text(encoding="utf-8")
    if key and key in text:
        raise SystemExit("API key found in run records; aborting")
    print(f"execution {ex_id}: {done} runs -> {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
