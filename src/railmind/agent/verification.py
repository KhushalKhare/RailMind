"""Mandatory deterministic verification of a submitted recommendation (not a tool the LLM can skip)."""
from __future__ import annotations

from railmind.agent.request_check import RequestedEvent, check_request
from railmind.recommendation import rank_strategies, render_recommendation, verify_strategy
from railmind.tools.context import RunContext
from railmind.tools.contracts import CheckResult, Disruption, VerificationReport

ALL_STRATEGIES = {"A", "B", "C"}


def verify_submission(ctx: RunContext, state: dict, requested: RequestedEvent | None = None
                      ) -> tuple[VerificationReport, dict | None]:
    """requested: the submitted event the plan must answer (API runs); None = free-text request (CLI, evaluation)."""
    sub = state.get("pending_recommendation") or {}
    sims = state.get("simulation_results") or {}
    pre: list[CheckResult] = []

    def fail(check: str, detail: str) -> tuple[VerificationReport, None]:
        pre.append(CheckResult(check=check, verdict="FAIL", detail=detail))
        return VerificationReport.from_checks(pre), None

    if not state.get("disruption"):
        return fail("disruption_defined", "no disruption was declared")
    sim_id = sub.get("simulation_result_id") or (list(sims)[-1] if sims else None)
    entry = sims.get(sim_id) if sim_id else None
    if entry is None:
        return fail("simulation_available", "submit only after simulate_strategy (unknown or missing result id)")
    if entry["disruption"] != state["disruption"]:
        return fail("simulation_matches_disruption", "the simulation was run for a different disruption")
    sim, s = entry["data"], sub.get("strategy")
    r = sim["strategies"].get(s)
    if not r:
        return fail("strategy_simulated", f"strategy {s} was not simulated")
    if not r.get("applicable"):
        return fail("strategy_applicable", f"strategy {s} is not applicable: {r.get('reason')}")
    if "OD" not in r["_journeys"]:
        return fail("od_journey_exists", "no feasible journey for the requested passenger group under this "
                                         "strategy (or simulate_strategy was run without origin/destination)")
    pre.append(CheckResult(check="submission_consistent", verdict="PASS"))
    # A "best strategy" claim needs a comparison: every strategy evaluated (non-applicable ones count,
    # with their reason), and no better-ranked strategy that itself passes independent verification.
    # This is the deterministic baseline's selection rule (rank_strategies, first that verifies).
    missing = sorted(ALL_STRATEGIES - set(sim["strategies"]))
    if missing:
        return fail("strategies_compared", f"strategies {missing} were not evaluated: simulate all strategies "
                                           "before recommending one")
    pre.append(CheckResult(check="strategies_compared", verdict="PASS", detail="A, B and C evaluated"))
    d = Disruption(**state["disruption"])
    ranking = rank_strategies(sim)
    for better in ranking[:ranking.index(s)]:
        if verify_strategy(ctx, sim, better, d)[0].verdict == "PASS":
            return fail("best_ranked_strategy", f"strategy {better} ranks above {s} (fewest stranded passengers, "
                                                f"then passenger-hours) and passes verification")
    pre.append(CheckResult(check="best_ranked_strategy", verdict="PASS",
                           detail=f"ranking {ranking}; no better-ranked strategy is verifiably feasible"))
    report, journey = verify_strategy(ctx, sim, s, d)
    if requested is not None:
        pre += check_request(ctx, requested, d, journey)
    report = VerificationReport.from_checks(pre + report.checks)
    rec = render_recommendation(ctx, sim, s, journey, report) if report.verdict == "PASS" else None
    return report, rec
