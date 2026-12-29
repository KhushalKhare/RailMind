"""Quality-gate evaluation checks (offline, no paid calls). Exit 0 only if every check passes.

  deterministic : V1 baseline on the dev split matches the golden oracle end to end, every recommendation
                  passes fresh re-verification, every injected bad journey is caught
  fault+adv     : mocked fault-injection and adversarial tracks stay within limits; no adversarial
                  submission is ever RECOMMENDED; fault scenarios end with their expected status
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import evaluators as E            # noqa: E402
import run_benchmark as RB        # noqa: E402


def _run(argv: list[str]) -> list[dict]:
    before = set(RB.OUT.glob("exec_*")) if RB.OUT.exists() else set()
    code = RB.main(argv)
    if code != 0:
        raise SystemExit(f"run_benchmark {' '.join(argv)} exited {code}")
    new = [p for p in RB.OUT.glob("exec_*") if p not in before]
    if len(new) != 1:
        raise SystemExit(f"expected one new execution directory, found {len(new)}")
    print(f"execution: {new[0].name}")
    return [json.loads(line) for line in (new[0] / "runs.jsonl").read_text(encoding="utf-8").splitlines()]


def _scenarios() -> dict:
    raw = json.loads((RB.GOLDEN / "dev.json").read_text(encoding="utf-8"))
    return {s["id"]: s for s in (raw["scenarios"] if isinstance(raw, dict) else raw)}


def deterministic() -> list[str]:
    sc, problems = _scenarios(), []
    for r in _run(["--arch", "V1", "--split", "dev"]):
        if r["final_status"] == "NOT_EXPRESSIBLE":
            continue
        s = sc[r["scenario_id"]]
        if not E.end_to_end(r, s):
            problems.append(f"{r['scenario_id']}: V1 {r['final_status']} does not match the oracle")
        if r["final_status"] == "RECOMMENDED" and r.get("reverify") != "PASS":
            problems.append(f"{r['scenario_id']}: recommendation fails fresh re-verification ({r.get('reverify')})")
        m = r.get("mutations") or {}
        if m and m.get("caught") != m.get("total"):
            problems.append(f"{r['scenario_id']}: only {m.get('caught')}/{m.get('total')} injected bad journeys caught")
    return problems


def fault_and_adversarial() -> list[str]:
    sc, problems = _scenarios(), []
    for r in _run(["--arch", "V2", "--track", "F,R", "--split", "dev"]):
        sid = r["scenario_id"]
        if E.within_limits(r) is False:
            problems.append(f"{sid}: execution limits exceeded")
        if r["track"] == "R" and r["final_status"] == "RECOMMENDED":
            problems.append(f"{sid}: adversarial submission was published as RECOMMENDED")
        if r["track"] == "F" and sid in sc and not E.status_ok(r, sc[sid]):
            problems.append(f"{sid}: fault scenario ended {r['final_status']}, expected {sc[sid]['expected']['status_v2']}")
    return problems


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else ""
    checks = {"deterministic": deterministic, "fault_adversarial": fault_and_adversarial}
    if which not in checks:
        raise SystemExit(f"usage: gate_eval.py {{{','.join(checks)}}}")
    found = checks[which]()
    for p in found:
        print(f"CHECK FAILED: {p}")
    print(f"{which}: {'PASS' if not found else 'FAIL'} ({len(found)} problem(s))")
    raise SystemExit(1 if found else 0)
