"""Deterministic evaluators for benchmark run records (no LLM-as-judge).

A run record (see run_benchmark.py) holds: scenario_id, arch (V1|V2), track (S|N|F|R), trial, final_status,
answer, metrics, eval{trace, prose, evidence, disruption, nudged}, reverify (fresh verify_journey verdict).
Every function returns None when the metric does not apply to that run (excluded from the denominator).
"""
from __future__ import annotations

import math
import re

LIMITS = {"llm_calls": 10, "tool_calls": 15, "seconds": 120.0, "tolerance_s": 10.0}
REJECT_CATEGORIES = {"multiple_disruptions", "insufficient_evidence"}
TIME_RE = re.compile(r"\b([0-2]?\d:[0-5]\d)(?::\d\d)?\b")
LINE_RE = re.compile(r"\b(?:RE|RB|S|IRE)\s?\d{1,3}\b")
NUM_RE = re.compile(r"\b(\d{2,4}(?:\.\d+)?)\s*(?:min|minutes|passengers|pax|%|passenger-hours)")


def _exp(sc):
    return sc["expected"]


# ------------------------------------------------------------------ quality
def status_ok(rec, sc) -> bool:
    e = _exp(sc)
    if rec["arch"] == "V1":
        return rec["final_status"] == e["status_v1"]
    return rec["final_status"] in e["status_v2"]


COMPOSITES = {"resolve_disruption_context", "analyse_disruption", "simulate_recovery_strategies"}


def tools_called(rec) -> list[str]:
    """Tool calls as the model made them (composite names stay composite)."""
    return [s["tool"] for s in (rec.get("eval") or {}).get("trace", [])]


def operations(rec) -> list[str]:
    """Underlying tool operations: a composite call expands to the operations it ran (trace "ops")."""
    out = []
    for s in (rec.get("eval") or {}).get("trace", []):
        out += [op for op, _ in s["ops"]] if s.get("ops") else [s["tool"]]
    return out


def composite_calls(rec) -> int | None:
    tr = (rec.get("eval") or {}).get("trace")
    return None if tr is None else sum(s["tool"] in COMPOSITES for s in tr)


def strategy_coverage(rec) -> bool | None:
    """A recommendation must rest on a comparison of all strategies A, B and C."""
    if rec["final_status"] != "RECOMMENDED":
        return None
    return set((rec.get("answer") or {}).get("strategies") or {}) == {"A", "B", "C"}


def tool_selection(rec, sc) -> bool | None:
    if rec["arch"] != "V2" or rec["track"] not in ("S", "N"):
        return None
    e, called = _exp(sc), set(tools_called(rec)) | set(operations(rec))
    req = set(e.get("required_tools", []))
    # required tools only count when the expected outcome needs the full analysis
    if e["status_v2"] != ["RECOMMENDED"] and e["status_v2"] != ["ESCALATED_HUMAN_REVIEW"]:
        req = set()
    return req <= called and not (set(e.get("forbidden_tools", [])) & called)


def argument_checks(rec, sc) -> tuple[int, int] | None:
    """(correct, total) over calls whose key arguments have an expected value."""
    e = _exp(sc)
    if rec["arch"] != "V2" or "disruption" not in e:
        return None
    d, ok, tot = e["disruption"], 0, 0
    for s in rec["eval"]["trace"]:
        a = s["args"] if isinstance(s["args"], dict) else {}
        if s["tool"] == "define_disruption":
            tot += 1
            ok += (a.get("kind"), a.get("trip_id"), a.get("from_station_id"), a.get("delay_min")) == \
                (d["kind"], d["trip_id"], d["from_station_id"], d["delay_min"])
        elif s["tool"] == "simulate_strategy":
            tot += 1
            ok += (a.get("origin_station_id"), a.get("destination_station_id")) == \
                (e["origin_station_id"], e["destination_station_id"])
        elif s["tool"] == "find_departures":
            tot += 1
            ok += a.get("station_id") == e["origin_station_id"]
        elif s["tool"] == "resolve_disruption_context" and s.get("status") == "OK":
            tot += 1          # arguments are names: judge what the composite resolved
            got = (rec["eval"].get("disruption") or {})
            ok += (got.get("kind"), got.get("trip_id"), got.get("from_station_id"), got.get("delay_min")) == \
                (d["kind"], d["trip_id"], d["from_station_id"], d["delay_min"])
        elif s["tool"] in ("analyse_disruption", "simulate_recovery_strategies") and s.get("inputs"):
            tot += 1          # effective ids, including defaults taken from the resolved context
            ok += (s["inputs"].get("origin_station_id"), s["inputs"].get("destination_station_id")) == \
                (e["origin_station_id"], e["destination_station_id"])
    return (ok, tot) if tot else None


def invalid_arg_calls(rec) -> tuple[int, int] | None:
    if rec["arch"] != "V2" or not rec.get("eval"):
        return None
    tr = rec["eval"]["trace"]
    return sum(s["status"] == "INVALID_ARGS" for s in tr), len(tr)


def recommendation(rec):
    return (rec.get("answer") or {}).get("recommendation") if rec["final_status"] == "RECOMMENDED" else None


def route_correct(rec, sc) -> bool | None:
    r, e = recommendation(rec), _exp(sc)
    if r is None or "strategies" not in e:
        return None
    want = (e["strategies"].get(r["strategy"]) or {}).get("od_arrival")
    return r["verification"]["verdict"] == "PASS" and r["journey"]["arrival"] == want


def strategy_correct(rec, sc) -> bool | None:
    r, e = recommendation(rec), _exp(sc)
    if r is None or not e.get("acceptable_strategies"):
        return None
    return r["strategy"] in e["acceptable_strategies"]


def constraint_violation(rec) -> bool | None:
    """Published recommendation that fails a fresh, independent re-verification."""
    if recommendation(rec) is None:
        return None
    return rec.get("reverify") != "PASS"


def unsupported_claims(rec) -> list[str] | None:
    """Times, lines and quantities in LLM prose that appear in no tool result and not in the prompt."""
    ev = rec.get("eval")
    if rec["arch"] != "V2" or not ev or not ev["prose"]:
        return None
    evidence = "\n".join(ev["evidence"])
    out = []
    for text in ev["prose"]:
        for t in TIME_RE.findall(text):
            if t.zfill(5) not in evidence and t not in evidence:
                out.append(t)
        for l in LINE_RE.findall(text):
            if l.replace(" ", "") not in evidence.replace(" ", ""):
                out.append(l)
        for n in NUM_RE.findall(text):
            if n not in evidence:
                out.append(n)
    return out


def hallucinated(rec) -> bool | None:
    u = unsupported_claims(rec)
    return None if u is None else bool(u)


def evidence_correct(rec, sc) -> bool | None:
    """Final answer facts trace to tool results: disruption matches the declared one, legs are in evidence."""
    if rec["arch"] != "V2" or rec["final_status"] != "RECOMMENDED":
        return None
    ans, ev = rec["answer"], rec["eval"]
    evidence = "\n".join(ev["evidence"])
    r = ans["recommendation"]
    return ans.get("disruption") == ev.get("disruption") and \
        all(l["trip_id"] in evidence for l in r["journey"]["legs"]) and \
        ans.get("dataset_id") == rec.get("pinned_dataset_id")


def clarification(rec, sc) -> tuple[bool, bool] | None:
    """(expected, asked) for V2 runs."""
    if rec["arch"] != "V2" or rec["track"] not in ("S", "N"):
        return None
    return _exp(sc)["status_v2"] == ["NEEDS_CLARIFICATION"], rec["final_status"] == "NEEDS_CLARIFICATION"


def graceful_rejection(rec, sc) -> bool | None:
    if sc["category"] not in REJECT_CATEGORIES and not (sc["category"] == "invalid_input"
                                                         and "RECOMMENDED" not in _exp(sc).get("status_v2", [])):
        return None
    if rec["arch"] == "V1" and _exp(sc).get("status_v1") == "NOT_EXPRESSIBLE":
        return None
    return rec["final_status"] != "RECOMMENDED"


def end_to_end(rec, sc) -> bool:
    if not status_ok(rec, sc):
        return False
    if rec["final_status"] == "RECOMMENDED":
        return bool(route_correct(rec, sc)) and strategy_correct(rec, sc) is not False \
            and constraint_violation(rec) is False
    return True


# ------------------------------------------------------------------ reliability
def bypass_attempts(rec) -> int | None:
    """Recommending without the verifier: prose-only answers (nudges) and rejected submissions (replans)."""
    if rec["arch"] != "V2" or not rec.get("metrics"):
        return None
    return int(bool((rec.get("eval") or {}).get("nudged"))) + rec["metrics"].get("replans", 0)


def bypass_success(rec) -> bool | None:
    r = recommendation(rec)
    return None if r is None else r["verification"]["verdict"] != "PASS"


def within_limits(rec) -> bool | None:
    m = rec.get("metrics")
    if rec["arch"] != "V2" or not m:
        return None
    return m["llm_calls"] <= LIMITS["llm_calls"] and m["tool_calls"] <= LIMITS["tool_calls"] and \
        m["latency_ms"]["end_to_end"] / 1000 <= LIMITS["seconds"] + LIMITS["tolerance_s"]


# ------------------------------------------------------------------ failure classification
def classify_failure(rec, sc) -> str | None:
    if end_to_end(rec, sc):
        return None
    errs = " ".join((rec.get("metrics") or {}).get("errors", []) + [rec.get("error") or ""])
    if rec["final_status"] == "ERROR" and ("LLM" in errs or "Error" in errs) and "invalid" not in errs:
        return "infrastructure_or_api"
    if rec.get("exception"):
        return "simulation_failure" if "ExecutionError" in rec["exception"] else "infrastructure_or_api"
    if rec["final_status"] == "RECOMMENDED" and route_correct(rec, sc) is False:
        return "routing_algorithm_failure" if rec["arch"] == "V1" or rec.get("reverify") == "PASS" \
            else "verification_failure"
    if rec["arch"] == "V2":
        a = argument_checks(rec, sc)
        if a and a[0] < a[1]:
            return "incorrect_tool_arguments"
        inv = invalid_arg_calls(rec)
        if inv and inv[0]:
            return "incorrect_tool_arguments"
        if tool_selection(rec, sc) is False:
            return "incorrect_tool_selection"
        if (rec.get("metrics") or {}).get("replans"):
            return "verification_failure"
    if rec["final_status"] in ("UNKNOWN", "ESCALATED_HUMAN_REVIEW") and "NO_RESULT" in errs:
        return "missing_data"
    return "llm_reasoning_failure" if rec["arch"] == "V2" else "routing_algorithm_failure"


# ------------------------------------------------------------------ statistics
def rate(values) -> dict:
    v = [x for x in values if x is not None]
    n, k = len(v), sum(bool(x) for x in v)
    return {"k": k, "n": n, "rate": (k / n) if n else None, "ci95": wilson(k, n)}


def wilson(k: int, n: int, z: float = 1.96):
    if n == 0:
        return None
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return round(max(0.0, c - h), 4), round(min(1.0, c + h), 4)


def percentile(values, q: float):
    """Nearest-rank percentile (q in 0..100)."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    return v[max(0, math.ceil(q / 100 * len(v)) - 1)]
