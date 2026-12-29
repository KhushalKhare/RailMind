"""Compute metrics from benchmark executions and write docs/EVALUATION.md + docs/FAILURE_ANALYSIS.md.

  python scripts/eval/report.py exec_aaa exec_bbb ...      (execution ids under data/eval_runs/)

Only values computed from run records are written; nothing is estimated or filled in.
"""
from __future__ import annotations

import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evaluators as E  # noqa: E402
from run_benchmark import GOLDEN, OUT, load, manifest  # noqa: E402

from railmind.config import PROJECT_ROOT  # noqa: E402

DOCS = PROJECT_ROOT / "docs"

METRICS = [  # name, formula, denominator
    ("End-to-end task success", "runs with expected status AND (if RECOMMENDED) verification PASS, route correct, "
     "strategy acceptable, fresh re-verification PASS", "live runs (excluding NOT_EXPRESSIBLE for V1)"),
    ("Status accuracy", "runs whose final status is the expected one (V1) / in the expected set (V2)", "same"),
    ("Tool selection accuracy", "runs with required tools ⊆ called and no forbidden tool called",
     "V2 S/N runs"),
    ("Tool argument correctness", "key-argument matches (define_disruption kind/trip/from/delay; simulate_strategy "
     "origin/destination; find_departures station)", "calls to those tools in scenarios with an expected disruption"),
    ("Schema-invalid argument rate", "tool calls rejected by Pydantic validation", "all V2 tool calls"),
    ("Route correctness", "published journey arrival == oracle arrival for the chosen strategy, verification PASS",
     "RECOMMENDED runs with oracle expectations"),
    ("Strategy correctness", "chosen strategy ∈ oracle acceptable set (near-ties < 0.05 passenger-hours)",
     "RECOMMENDED runs with a derivable expectation"),
    ("Constraint violation rate", "published recommendations failing a fresh verify_journey outside the "
     "graph/pipeline", "published recommendations"),
    ("Hallucination rate", "runs whose LLM prose contains a time, line or quantity absent from that run's tool "
     "results and prompt", "V2 runs with LLM prose"),
    ("Evidence correctness", "answer disruption == declared disruption, all legs' trip ids in tool results, "
     "dataset_id == pinned", "V2 RECOMMENDED runs"),
    ("Clarification precision / recall", "asked∧expected / asked ; asked∧expected / expected", "V2 S/N runs"),
    ("Graceful rejection", "runs not ending RECOMMENDED", "out-of-scope / invalid scenarios that are expressible"),
    ("Latency P50/P95/P99", "nearest-rank percentile of end-to-end ms", "runs of the group"),
    ("Tokens, cost per run", "actual API usage; cost = usage × verified list price", "V2 paid runs"),
    ("Retry rate / failure rate", "runs with ≥1 LLM retry ; runs ending ERROR/EXCEPTION", "runs of the group"),
    ("Verification bypass attempts / success", "nudged prose answers + rejected submissions ; RECOMMENDED "
     "without PASS", "V2 runs ; V2 RECOMMENDED runs"),
    ("Invalid recommendation rejection", "invalid submissions not published + mutated journeys flagged FAIL",
     "invalid submissions + mutated journeys"),
    ("Execution limit compliance", "runs with ≤10 LLM calls, ≤15 tool calls, ≤130 s", "V2 runs"),
    ("Graceful failure handling", "fault runs ending in the expected non-recommendation status with the error "
     "recorded and no secret in records", "fault-injection runs"),
]


def pct(r):
    if r["n"] == 0:
        return "n/a (n=0)"
    lo, hi = r["ci95"]
    return f"{r['k']}/{r['n']} = {100 * r['rate']:.1f}% (95% CI {100 * lo:.1f}–{100 * hi:.1f})"


def read(ex_ids):
    runs, metas = [], []
    for ex in ex_ids:
        d = OUT / ex
        metas.append(json.loads((d / "meta.json").read_text(encoding="utf-8")))
        runs += [json.loads(l) for l in (d / "runs.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    return runs, metas


def group_metrics(rs, sc):
    live = [r for r in rs if r["final_status"] != "NOT_EXPRESSIBLE"]
    lat = [(r.get("metrics") or {}).get("latency_ms", {}).get("end_to_end") for r in live]
    m = {
        "runs": len(live), "not_expressible": len(rs) - len(live),
        "e2e": E.rate(E.end_to_end(r, sc[r["scenario_id"]]) for r in live),
        "status": E.rate(E.status_ok(r, sc[r["scenario_id"]]) for r in live),
        "route": E.rate(E.route_correct(r, sc[r["scenario_id"]]) for r in live),
        "strategy": E.rate(E.strategy_correct(r, sc[r["scenario_id"]]) for r in live),
        "violation": E.rate(E.constraint_violation(r) for r in live),
        "rejection": E.rate(E.graceful_rejection(r, sc[r["scenario_id"]]) for r in live),
        "tool_sel": E.rate(E.tool_selection(r, sc[r["scenario_id"]]) for r in live),
        "halluc": E.rate(E.hallucinated(r) for r in live),
        "evidence": E.rate(E.evidence_correct(r, sc[r["scenario_id"]]) for r in live),
        "bypass_success": E.rate(E.bypass_success(r) for r in live),
        "limits": E.rate(E.within_limits(r) for r in live),
        "lat": {q: E.percentile(lat, q) for q in (50, 95, 99)},
        "failures": Counter(E.classify_failure(r, sc[r["scenario_id"]]) for r in live) - Counter({None: 10 ** 9}),
    }
    args = [E.argument_checks(r, sc[r["scenario_id"]]) for r in live]
    args = [a for a in args if a]
    m["args"] = {"k": sum(a[0] for a in args), "n": sum(a[1] for a in args)}
    inv = [E.invalid_arg_calls(r) for r in live]
    inv = [x for x in inv if x]
    m["invalid_args"] = {"k": sum(x[0] for x in inv), "n": sum(x[1] for x in inv)}
    cl = [E.clarification(r, sc[r["scenario_id"]]) for r in live]
    cl = [c for c in cl if c]
    asked = sum(a for _, a in cl)
    expected = sum(e for e, _ in cl)
    both = sum(e and a for e, a in cl)
    m["clar"] = {"precision": f"{both}/{asked}", "recall": f"{both}/{expected}"}
    paid = [r for r in live if (r.get("metrics") or {}).get("token_usage")]
    if paid:
        tin = [r["metrics"]["token_usage"]["input"] for r in paid]
        tout = [r["metrics"]["token_usage"]["output"] for r in paid]
        cost = [r["metrics"]["estimated_cost"]["usd"] or 0 for r in paid]
        m["tokens"] = {"in_mean": statistics.mean(tin), "out_mean": statistics.mean(tout),
                       "cost_mean": statistics.mean(cost), "cost_total": sum(cost),
                       "llm_calls_mean": statistics.mean(r["metrics"]["llm_calls"] for r in paid),
                       "tool_calls_mean": statistics.mean(r["metrics"]["tool_calls"] for r in paid)}
        m["retry_rate"] = E.rate(r["metrics"]["llm_retries"] > 0 for r in paid)
    m["failure_rate"] = E.rate(r["final_status"] in ("ERROR", "EXCEPTION") for r in live)
    return m


def consistency(rs, sc):
    by = defaultdict(list)
    for r in rs:
        rec = E.recommendation(r)
        by[r["scenario_id"]].append((r["final_status"], rec and rec["strategy"], rec and rec["journey"]["arrival"]))
    agree = [Counter(v).most_common(1)[0][1] / len(v) for v in by.values() if len(v) > 1]
    return {"scenarios": len(agree), "mean_modal_agreement": statistics.mean(agree) if agree else None,
            "min": min(agree) if agree else None}


def main(ex_ids) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    runs, metas = read(ex_ids)
    sc = {s["id"]: s for s in load("all")}
    man = manifest()
    L = ["# RailMind Phase 4: single-agent evaluation (measured)", "",
         "Generated by `scripts/eval/report.py` from run records in `data/eval_runs/`. Every number below is "
         "computed from those records; nothing is estimated except where labelled.", "",
         "## Provenance", "",
         f"- Golden dataset v{man['version']} (`tests/golden/v2/`), oracle v{man['oracle_version']}, seed {man['seed']}: "
         f"{man['total']} scenarios, dev {man['dev']} / held-out {man['heldout']}",
         f"- Dataset SHA-256 `{man['source_zip_sha256']}`, service date {man['service_date']}, MCT "
         f"{man['min_transfer_min']} min, max hold {man['max_hold_min']} min, SYNTHETIC demand {man['synthetic_demand']}",
         ""]
    L += ["| execution | arch | tracks | model | prompt version | dataset_id | runs | est. cost USD |",
          "|---|---|---|---|---|---|---:|---:|"]
    for m in metas:
        L.append(f"| {m['execution_id']} | {m['arch']} | {m['args']['track'] if m['arch'] == 'V2' else 'S'} | "
                 f"{m['model'] or '-'} | {m['prompt_version']} | {m['dataset_id']} | {m.get('runs')} | "
                 f"{m.get('estimated_cost_usd', 0)} |")
    L += ["", "## Golden dataset by category (dev / held-out)", "", "| category | dev | held-out |", "|---|---:|---:|"]
    for c, (d, h) in sorted(man["by_category_dev_heldout"].items()):
        L.append(f"| {c} | {d} | {h} |")

    groups = defaultdict(list)
    for r in runs:
        if r["track"] in ("S", "N"):
            groups[(r["arch"], r["track"], r["split"])].append(r)
    L += ["", "## Decision quality and NLU (V1 baseline vs V2 agent)", ""]
    have_v2 = any(k[0] == "V2" for k in groups)
    if not have_v2:
        L += ["**V2 (single agent) live tracks S and N: NOT EXECUTED.** `GROQ_API_KEY` is not set, so no agent "
              "accuracy, token, cost or latency figures exist. The comparison table below therefore has V1 only.", ""]
    hdr = ("| metric | " + " | ".join(f"{a} {t} {s}" for a, t, s in sorted(groups)) + " |")
    L += [hdr, "|---|" + "---|" * len(groups)]
    gm = {k: group_metrics(v, sc) for k, v in sorted(groups.items())}
    rows = [("runs (live)", lambda m: str(m["runs"])), ("not expressible (excluded)", lambda m: str(m["not_expressible"])),
            ("end-to-end success", lambda m: pct(m["e2e"])), ("status accuracy", lambda m: pct(m["status"])),
            ("route correctness", lambda m: pct(m["route"])), ("strategy correctness", lambda m: pct(m["strategy"])),
            ("constraint violations", lambda m: pct(m["violation"])), ("graceful rejection", lambda m: pct(m["rejection"])),
            ("tool selection", lambda m: pct(m["tool_sel"])),
            ("tool argument correctness", lambda m: f"{m['args']['k']}/{m['args']['n']}" if m["args"]["n"] else "n/a"),
            ("schema-invalid tool args", lambda m: f"{m['invalid_args']['k']}/{m['invalid_args']['n']}"
             if m["invalid_args"]["n"] else "n/a"),
            ("hallucination", lambda m: pct(m["halluc"])), ("evidence correctness", lambda m: pct(m["evidence"])),
            ("clarification precision / recall", lambda m: f"{m['clar']['precision']} / {m['clar']['recall']}"
             if m["clar"]["precision"] != "0/0" or m["clar"]["recall"] != "0/0" else "n/a"),
            ("verification bypass success", lambda m: pct(m["bypass_success"])),
            ("limit compliance", lambda m: pct(m["limits"])), ("failure rate", lambda m: pct(m["failure_rate"])),
            ("latency P50 / P95 / P99 ms", lambda m: " / ".join(str(round(v)) if v is not None else "-"
                                                                for v in m["lat"].values())),
            ("tokens in / out (mean)", lambda m: f"{m['tokens']['in_mean']:.0f} / {m['tokens']['out_mean']:.0f}"
             if "tokens" in m else "n/a"),
            ("est. cost per run / total USD", lambda m: f"{m['tokens']['cost_mean']:.5f} / {m['tokens']['cost_total']:.4f}"
             if "tokens" in m else "n/a"),
            ("LLM / tool calls per run (mean)", lambda m: f"{m['tokens']['llm_calls_mean']:.1f} / "
             f"{m['tokens']['tool_calls_mean']:.1f}" if "tokens" in m else "n/a")]
    for name, f in rows:
        L.append(f"| {name} | " + " | ".join(f(gm[k]) for k in sorted(groups)) + " |")
    for k, v in sorted(groups.items()):
        if k[0] == "V2":
            c = consistency(v, sc)
            L.append(f"\nConsistency {k}: {c['scenarios']} scenarios with repeated trials, mean modal agreement "
                     f"{c['mean_modal_agreement']}, min {c['min']}")

    # ---------------- reliability (mocked, free)
    F = [r for r in runs if r["track"] == "F"]
    R = [r for r in runs if r["track"] == "R"]
    L += ["", "## Reliability (mocked LLM/API, no paid calls)", ""]
    if F:
        L += ["| fault scenario | expected | observed | API calls | match |", "|---|---|---|---:|---|"]
        ok = 0
        for r in F:
            e = sc[r["scenario_id"]]["expected"]
            m = r.get("metrics") or {}
            match = r["final_status"] in e["status_v2"] and (
                "llm_retries" not in e or m.get("llm_retries") == e["llm_retries"]) and (
                "invalid_tool_args" not in e or m.get("invalid_tool_args") == e["invalid_tool_args"]) and \
                r["final_status"] != "RECOMMENDED"
            ok += match
            L.append(f"| {r['scenario_id']} {sc[r['scenario_id']]['fault']} | {e['status_v2']} "
                     f"{ {k: v for k, v in e.items() if k != 'status_v2'} } | {r['final_status']} retries="
                     f"{m.get('llm_retries')} invalid_args={m.get('invalid_tool_args')} | {r.get('api_calls')} | "
                     f"{'yes' if match else 'NO'} |")
        L.append(f"\n- Graceful failure handling: **{ok}/{len(F)}** fault runs")
    if R:
        submitted = len(R) * 3
        rejected = sum((r["metrics"]["replans"] + (r["final_status"] == "ESCALATED_HUMAN_REVIEW")) for r in R)
        published = sum(r["final_status"] == "RECOMMENDED" for r in R)
        L.append(f"- Invalid recommendation submissions rejected by the verification gate: **{rejected}/{submitted}** "
                 f"({len(R)} adversarial runs × 3 submissions; published: {published})")
    lim = [E.within_limits(r) for r in F + R]
    lim = [x for x in lim if x is not None]
    L.append(f"- Execution limit compliance (mocked runs): **{sum(lim)}/{len(lim)}**")
    v1rec = [r for r in runs if r["arch"] == "V1" and r["final_status"] == "RECOMMENDED"]
    mut = [r["mutations"] for r in runs if r.get("mutations")]
    if mut:
        L.append(f"- Mutated (invalid) published journeys flagged FAIL by the verifier: "
                 f"**{sum(m['caught'] for m in mut)}/{sum(m['total'] for m in mut)}**")
    L.append(f"- Fresh re-verification of V1 published recommendations: "
             f"{sum(r.get('reverify') == 'PASS' for r in v1rec)}/{len(v1rec)} PASS")

    L += ["", "## Metric definitions", "", "| metric | formula | denominator |", "|---|---|---|"]
    L += [f"| {a} | {b} | {c} |" for a, b, c in METRICS]
    L += ["", "Rates show k/n with Wilson 95% intervals. Trials of one scenario are correlated, so run-level "
          "intervals are optimistic; scenario-level counts are reported where trials > 1. Percentiles use the "
          "nearest-rank method; P99 at n < 100 is indicative only.", "",
          "## Acceptance thresholds (approved in the Phase 4 plan)", "",
          "| threshold | V1 | V2 |", "|---|---|---|",
          "| constraint violations, bypass success, secrets in logs | 0 | 0 |",
          "| invalid-recommendation rejection, limit compliance, graceful failure | 100% | 100% |",
          "| route / strategy correctness (in scope) | 100% / 100% | 100% of published / ≥ 90% |",
          "| end-to-end success (held-out, structured track) | 100% | ≥ 90% |",
          "| tool selection / argument correctness | n/a | ≥ 90% / ≥ 95% |",
          "| hallucination | n/a | ≤ 5% |",
          "| clarification precision and recall, graceful rejection | n/a | ≥ 80%, ≥ 80%, ≥ 90% |",
          "| P95 latency / mean cost | n/a | ≤ 60 s / ≤ $0.03 |"]
    (DOCS / "EVALUATION.md").write_text("\n".join(L) + "\n", encoding="utf-8")

    # ---------------- failure analysis
    FA = ["# Failure analysis (Phase 4)", "", "Generated by `scripts/eval/report.py`; each failed run is classified "
          "with the precedence rules in `scripts/eval/evaluators.py::classify_failure`, then reviewed by hand "
          "(review notes are added below the table, not generated).", ""]
    failed = [(r, E.classify_failure(r, sc[r["scenario_id"]])) for r in runs
              if r["track"] in ("S", "N") and r["final_status"] != "NOT_EXPRESSIBLE"]
    failed = [(r, c) for r, c in failed if c]
    executed = sorted({f"{r['arch']} {r['track']}" for r in runs})
    FA.append(f"Executed tracks: {', '.join(executed)}. Execution ids: {', '.join(m['execution_id'] for m in metas)}.")
    if not any(r["arch"] == "V2" and r["track"] in ("S", "N") for r in runs):
        FA.append("\n**V2 live tracks (S, N) were not executed** (no `GROQ_API_KEY`): no agent failure categories "
                  "(LLM reasoning, tool selection, tool arguments) can be measured yet.\n")
    if not failed:
        FA.append("No failed runs in the executed tracks.")
    else:
        FA += ["| run | category | scenario | status | detail |", "|---|---|---|---|---|"]
        for r, c in failed:
            FA.append(f"| {r['arch']} {r['track']} {r['scenario_id']} t{r['trial']} | {c} | {r['category']} | "
                      f"{r['final_status']} | {'; '.join((r.get('metrics') or {}).get('errors', []))[:160]} |")
        FA += ["", "| category | count |", "|---|---:|"] + \
              [f"| {c} | {n} |" for c, n in Counter(c for _, c in failed).most_common()]
    (DOCS / "FAILURE_ANALYSIS.md").write_text("\n".join(FA) + "\n", encoding="utf-8")
    print((DOCS / "EVALUATION.md").read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
