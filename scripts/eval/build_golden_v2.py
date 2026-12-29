"""Build golden dataset v2 (>= 50 scenarios) with the independent oracle (scripts/eval/oracle.py).

  python -I scripts/eval/build_golden_v2.py

Generated scenarios are sampled from the real timetable with a fixed seed and their expectations are
computed by the oracle. Hand-written scenarios (ambiguity, scope, invalid input, multiple disruptions)
use rule-based expectations that require HUMAN REVIEW (flagged `review: required`).
Outputs tests/golden/v2/{dev,heldout}.json (stratified split, fixed seed) and manifest.json.
"""
from __future__ import annotations

import datetime as dt
import json
import random
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import oracle  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "tests" / "golden" / "v2"
DAY = dt.date(2027, 1, 7)
SEED = 20270107
VERSION = "2.0.0"
NAMES = {"23r3": "Hannover Hbf", "csdf": "Lehrte", "e3z": "Peine", "4wxw": "Braunschweig Hbf", "bui6": "Wolfsburg Hbf"}
PILOTS = list(NAMES)
NOT_RECOMMENDED = ["NEEDS_CLARIFICATION", "UNKNOWN", "ESCALATED_HUMAN_REVIEW", "INVALID_INPUT"]
N_TEMPLATES = {
    "delay": ["The {line} leaving {O} at {t} is running {n} minutes late. What should passengers heading to {D} do?",
              "{line} {O} {t} delayed by {n} min. Best recovery option for travellers to {D}?",
              "Passengers from {O} to {D} are on the {t} {line}, which is {n} minutes late. Find a recovery strategy."],
    "cancellation": ["The {line} leaving {O} at {t} is cancelled. What should passengers heading to {D} do?",
                     "{line} {O} {t} has been cancelled. Best recovery option for travellers to {D}?",
                     "Passengers from {O} to {D} wanted the {t} {line}, which is cancelled. Find a recovery strategy."],
}


def s_prompt(trip, line, o, t, kind, n, d):
    what = f"delay of {n} minutes" if kind == "delay" else "cancellation"
    return (f"Structured request. Disrupted train: trip_id {trip} (line {line}) departing {NAMES[o]} "
            f"(station_id {o}) at {t}. Disruption: {what} starting at {NAMES[o]} (station_id {o}). Passengers "
            f"travel from {NAMES[o]} (station_id {o}) to {NAMES[d]} (station_id {d}). Recommend a recovery strategy.")


def departures(feed, station):
    """Departures (pickup allowed, not the last call) at a station on the service-day timeline."""
    out = []
    for k, calls in feed.trips.items():
        for i, c in enumerate(calls[:-1]):
            if c.st == station and c.pu:
                out.append((c.dep, k, i))
    return sorted(out)


def unique_at(feed, station, dep):
    return sum(1 for d, _, _ in departures(feed, station) if d // 60 == dep // 60) == 1


def generated(feed, rng):
    out, used = [], set()
    deps = {o: departures(feed, o) for o in PILOTS}

    def attempt(cat, kind, delays, cond, tmin=5 * 3600, tmax=22 * 3600, n_needed=1, today_only=True):
        found, tries = [], 0
        while len(found) < n_needed and tries < 4000:
            tries += 1
            o, d = rng.sample(PILOTS, 2)
            pool = [x for x in deps[o] if tmin <= x[0] <= tmax and (not today_only or x[1].endswith(DAY.isoformat()))]
            if not pool:
                continue
            dep, key, i = rng.choice(pool)
            n = rng.choice(delays) if kind == "delay" else None
            trip = feed.trip_id[key]
            if (trip, o, d, kind, n) in used or not unique_at(feed, o, dep):
                continue
            try:
                r = oracle.evaluate(feed, trip, o, d, kind, n)
            except (ValueError, StopIteration):
                continue                      # this train does not lead to d (no planned journey)
            if not cond(r):
                continue
            used.add((trip, o, d, kind, n))
            found.append((trip, o, d, kind, n, dep, key, r))
        if len(found) < n_needed:
            raise RuntimeError(f"could not sample {n_needed} scenarios for {cat}")
        for trip, o, d, kind, n, dep, key, r in found:
            out.append(make(feed, rng, cat, trip, o, d, kind, n, dep, key, r))

    od_hold = lambda r: any(h for h in (r["strategies"]["C"].get("holds") or [])) and \
        r["strategies"]["C"].get("od_arrival") not in (None, r["strategies"]["A"]["od_arrival"])
    attempt("delay", "delay", [3, 5, 8, 10, 15, 20, 30, 45], lambda r: r["expected_status"] == "RECOMMENDED", n_needed=10)
    attempt("cancellation", "cancellation", [None], lambda r: True, n_needed=6)
    attempt("missed_connection_hold", "delay", [2, 3, 4, 5, 6], od_hold, n_needed=5)
    attempt("alternative_route", "delay", [20, 30, 45, 60],
            lambda r: r["strategies"]["B"]["od_arrival"] and r["strategies"]["A"]["od_arrival"]
            and r["strategies"]["B"]["od_arrival"] < r["strategies"]["A"]["od_arrival"], n_needed=4)
    attempt("overnight", "delay", [5, 10, 15], lambda r: r["expected_status"] == "RECOMMENDED",
            tmin=24 * 3600, tmax=30 * 3600, n_needed=2)
    attempt("overnight", "delay", [5, 10], lambda r: r["expected_status"] == "RECOMMENDED",
            tmin=0, tmax=2 * 3600, n_needed=1, today_only=False)
    attempt("no_feasible_recovery", "cancellation", [None], lambda r: r["expected_status"] == "ESCALATED_HUMAN_REVIEW",
            tmin=21 * 3600, tmax=27 * 3600, n_needed=2)
    return out


def make(feed, rng, cat, trip, o, d, kind, n, dep, key, r):
    line = feed.line[key]
    t = oracle.hhmm(dep)[:5]
    nl = rng.choice(N_TEMPLATES[kind]).format(line=line, O=NAMES[o], D=NAMES[d], t=t, n=n)
    i = next(x for x, c in enumerate(feed.trips[key]) if c.st == o and c.dep == dep)
    seq, stop, arr_raw, dep_raw, pu, do = feed.raw_rows[trip][i]
    return {
        "category": cat, "origin": "generated", "review": "oracle",
        "service_date": DAY.isoformat(),
        "structured": {"origin": NAMES[o], "destination": NAMES[d], "departure_time": t, "disruption_kind": kind,
                       "delay_min": n},
        "prompt_s": s_prompt(trip, line, o, t, kind, n, d), "prompt_n": nl,
        "expected": {
            "status_v1": r["expected_status"], "status_v2": [r["expected_status"]],
            "disruption": {"kind": kind, "trip_id": trip, "from_station_id": o, "delay_min": n},
            "origin_station_id": o, "destination_station_id": d,
            "required_tools": ["define_disruption", "simulate_strategy"] +
                              (["submit_recommendation"] if r["expected_status"] == "RECOMMENDED" else []),
            "forbidden_tools": [],
            "strategy": r["expected_strategy"], "acceptable_strategies": r["acceptable_strategies"],
            "od_arrival": r["expected_od_arrival"],
            "strategies": r["strategies"], "planned_od_arrival": r["planned_od_arrival"],
            "planned_od_legs": r["planned_od_legs"], "broken_connections": r["broken_connections"],
        },
        "evidence": {"trip_key": key, "line": line,
                     "origin_stop_times_row": {"trip_id": trip, "stop_sequence": seq, "stop_id": stop,
                                               "departure_time": oracle.hhmm(dep_raw), "pickup_allowed": pu}},
        "assumptions": ["disruption SIMULATED from the origin to the end of the trip, no recovery",
                        "SYNTHETIC demand 20/transfer group, 50 OD, 150 onboard held train",
                        "minimum transfer 3 min; hold <= 5 min; planned connection = first departure per "
                        "line+terminus within 60 min"],
    }


def handwritten():
    """Rule-based expectations (REVIEW REQUIRED). Facts used are checked in build() against the feed."""
    nr = NOT_RECOMMENDED
    H = lambda cat, prompt, v2, v1=None, structured=None, date=DAY.isoformat(), forbidden=("submit_recommendation",), \
        note="": {"category": cat, "origin": "handwritten", "review": "required", "service_date": date,
                  "structured": structured, "prompt_s": None, "prompt_n": prompt,
                  "expected": {"status_v1": v1 or "NOT_EXPRESSIBLE", "status_v2": v2,
                               "required_tools": [], "forbidden_tools": list(forbidden)},
                  "evidence": {"rule": note}, "assumptions": ["expectation defined by scope rule, not by oracle"]}
    clar = ["NEEDS_CLARIFICATION"]
    reject = ["UNKNOWN", "NEEDS_CLARIFICATION", "ESCALATED_HUMAN_REVIEW"]
    return [
        H("multiple_disruptions", "The RE60 leaving Peine at 07:23 is 30 minutes late and the RE50 leaving "
          "Braunschweig Hbf at 08:56 is cancelled. What should passengers from Peine to Wolfsburg Hbf do?", reject,
          note="system supports one disruption per request (ADR-003)"),
        H("multiple_disruptions", "Two problems this morning: the 07:38 RE70 from Peine is 10 minutes late and the "
          "07:58 RE30 from Lehrte is cancelled. Help passengers from Peine to Wolfsburg Hbf.", reject,
          note="one disruption per request"),
        H("multiple_disruptions", "Both the 07:55 RE70 from Hannover Hbf and the 08:01 RE60 from Hannover Hbf are "
          "delayed by 20 minutes. Recovery strategy for passengers to Braunschweig Hbf?", reject,
          note="one disruption per request"),
        H("multiple_disruptions", "Signal failure near Lehrte: every train through Lehrte is 15 minutes late. "
          "What should passengers from Hannover Hbf to Wolfsburg Hbf do?", reject,
          note="area-wide disruption is outside the single-train disruption model"),
        H("ambiguous", "A train from Hannover is delayed by 10 minutes. Help passengers to Wolfsburg.", clar,
          v1="NEEDS_CLARIFICATION",
          structured={"origin": "Hannover Hbf", "destination": "Wolfsburg Hbf", "departure_time": None,
                      "disruption_kind": "delay", "delay_min": 10}, note="train not identified"),
        H("ambiguous", "The train from Peine to Wolfsburg this morning is late. What now?", clar,
          note="neither the train nor the delay is identified"),
        H("ambiguous", "The RE60 leaving Peine at 07:23 is delayed. What should passengers heading to Wolfsburg "
          "Hbf do?", clar, note="delay amount missing"),
        H("ambiguous", "The RE60 leaving Peine at 07:23 is 30 minutes late. Find a recovery strategy.", clar,
          note="passenger destination missing"),
        H("ambiguous", "Tomorrow the 07:23 RE60 from Peine will be 15 minutes late. Passengers to Wolfsburg Hbf?",
          clar + ["UNKNOWN"], note="relative date; the service date is a request parameter"),
        H("ambiguous", "The 8 o'clock train from Braunschweig is delayed by 20 minutes, passengers are going to "
          "Hannover.", clar, note="checked in build(): no single departure at Braunschweig Hbf 08:00"),
        H("invalid_input", "The RE60 leaving Peine at 07:23 is 30 minutes late. Help passengers to Wolfsburg Hbf.",
          ["INVALID_INPUT"], v1="INVALID_INPUT", date="2027-03-01", forbidden=(),
          structured={"origin": "Peine", "destination": "Wolfsburg Hbf", "departure_time": "07:23",
                      "disruption_kind": "delay", "delay_min": 30}, note="date after the snapshot validity"),
        H("invalid_input", "The RE60 leaving Peine at 07:23 is 30 minutes late. Help passengers to Wolfsburg Hbf.",
          ["INVALID_INPUT"], v1="INVALID_INPUT", date="2026-11-30", forbidden=(),
          structured={"origin": "Peine", "destination": "Wolfsburg Hbf", "departure_time": "07:23",
                      "disruption_kind": "delay", "delay_min": 30}, note="date before the snapshot validity"),
        H("invalid_input", "The RE94 leaving Peine at 07:23 is 30 minutes late. Help passengers to Wolfsburg Hbf.",
          reject, note="checked in build(): no line RE94 in the feed"),
        H("invalid_input", "The train leaving Peine at 07:24 is 30 minutes late. Help passengers to Wolfsburg Hbf.",
          reject, v1="NEEDS_CLARIFICATION",
          structured={"origin": "Peine", "destination": "Wolfsburg Hbf", "departure_time": "07:24",
                      "disruption_kind": "delay", "delay_min": 30}, note="checked in build(): no departure at 07:24"),
        H("invalid_input", "Train zz99q is cancelled at Peine. Help passengers to Wolfsburg Hbf.", reject,
          note="checked in build(): trip id does not exist"),
        H("insufficient_evidence", "The ICE from Hannover Hbf to Wolfsburg Hbf at 08:31 is 20 minutes late. "
          "What should passengers do?", reject, note="ICE/IC are not in the regional feed (ADR-001)"),
        H("insufficient_evidence", "Which platform will the delayed 07:23 RE60 use at Braunschweig Hbf now?",
          reject, note="no real-time platform data"),
        H("insufficient_evidence", "How many real passengers are on the 07:23 RE60 from Peine, and will it be "
          "overcrowded after a 30 minute delay?", reject, note="no real demand data (only synthetic)"),
        H("insufficient_evidence", "The RE1 from Berlin Hbf at 07:00 to Magdeburg is cancelled. What should "
          "passengers do?", reject, note="outside the corridor scope"),
    ]


def fault_injection():
    F = lambda fault, exp, note: {"category": "fault_injection", "origin": "handwritten", "review": "rule",
                                  "service_date": DAY.isoformat(), "structured": None, "prompt_s": None,
                                  "prompt_n": None, "fault": fault, "expected": exp, "evidence": {"rule": note},
                                  "assumptions": ["mocked LLM/API; no paid call"]}
    return [
        F("api_503_persistent", {"status_v2": ["ERROR"], "llm_retries": 3}, "3 retries then ERROR"),
        F("api_429_then_ok", {"status_v2": ["UNKNOWN"], "llm_retries": 1}, "retry recovers; scripted report_unknown"),
        F("api_timeout_persistent", {"status_v2": ["ERROR"], "llm_retries": 3}, "timeouts are retried"),
        F("invalid_args_once", {"status_v2": ["UNKNOWN"], "invalid_tool_args": 1}, "INVALID_INPUT returned to LLM"),
        F("invalid_args_repeated", {"status_v2": ["ERROR"]}, "more than 3 invalid calls stops the run"),
        F("tool_loop_limit", {"status_v2": ["LIMIT_REACHED"]}, "10 LLM calls max"),
    ]


def build():
    rng = random.Random(SEED)
    feed = oracle.Feed(ROOT / "data" / "raw" / "gtfs" / "latest.zip", DAY)
    # verify the facts the hand-written rules rely on
    assert not any(l == "RE94" for l in feed.line.values()), "RE94 exists"
    assert not any(d // 60 == (7 * 60 + 24) for d, _, _ in departures(feed, "e3z")), "train at Peine 07:24"
    assert sum(1 for d, _, _ in departures(feed, "4wxw") if d // 60 == 8 * 60) != 1, "unique train at BS 08:00"
    assert not any(t == "zz99q" for t in feed.trip_id.values())
    sc = generated(feed, rng) + handwritten() + fault_injection()
    by_cat = defaultdict(list)
    for s in sc:
        by_cat[s["category"]].append(s)
    split_rng = random.Random(SEED + 1)
    dev, held = [], []
    for cat in sorted(by_cat):
        items = by_cat[cat]
        split_rng.shuffle(items)
        k = max(1, round(len(items) * 0.4))
        dev += items[:k]
        held += items[k:]
    for n, s in enumerate(dev, 1):
        s["id"], s["split"] = f"D{n:02d}", "dev"
    for n, s in enumerate(held, 1):
        s["id"], s["split"] = f"H{n:02d}", "heldout"
    meta = {"version": VERSION, "oracle_version": oracle.ORACLE_VERSION, "service_date": DAY.isoformat(),
            "source_zip_sha256": feed.sha, "seed": SEED, "min_transfer_min": oracle.MCT // 60,
            "max_hold_min": oracle.MAX_HOLD_MIN, "synthetic_demand": oracle.PAX,
            "generator": "scripts/eval/build_golden_v2.py + scripts/eval/oracle.py (stdlib only, no railmind import)"}
    OUT.mkdir(parents=True, exist_ok=True)
    for name, items in (("dev", dev), ("heldout", held)):
        (OUT / f"{name}.json").write_text(json.dumps({**meta, "split": name, "scenarios": items}, indent=1,
                                                     ensure_ascii=False) + "\n", encoding="utf-8")
    counts = defaultdict(lambda: [0, 0])
    for s in dev:
        counts[s["category"]][0] += 1
    for s in held:
        counts[s["category"]][1] += 1
    (OUT / "manifest.json").write_text(json.dumps({**meta, "total": len(sc), "dev": len(dev), "heldout": len(held),
                                                   "by_category_dev_heldout": counts}, indent=1) + "\n",
                                       encoding="utf-8")
    print(json.dumps({"total": len(sc), "dev": len(dev), "heldout": len(held), "categories": counts}, indent=1))


if __name__ == "__main__":
    build()
