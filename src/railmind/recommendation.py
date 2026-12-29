"""Shared by the deterministic baseline and the agent: rank strategies, verify, render the answer.

Every number in a final answer is copied from tool results here, never from LLM text.
"""
from __future__ import annotations

from railmind.tools.context import RunContext
from railmind.tools.contracts import Disruption, Journey, VerificationReport
from railmind.tools.validation import Hold, verify_journey

DATA_LABELS = {
    "real": "GTFS timetable (gtfs.de / DELFI, CC BY 4.0), pinned dataset version",
    "derived": "computed deterministically from the timetable (routes, slack, hold minutes)",
    "synthetic": "passenger numbers (the feed has no demand data)",
    "simulated": "the disruption scenario and all strategy outcomes (holding is HYPOTHETICAL)",
}


def strategy_summary(r: dict) -> dict:
    out = {k: v for k, v in r.items() if k not in ("_journeys", "groups")}
    if r.get("applicable"):
        out["od_group"] = next((g for g in r["groups"] if g["group_id"] == "OD"), None)
    return out


def rank_strategies(sim: dict) -> list[str]:
    """Applicable strategies, best first: fewest stranded passengers, then fewest total passenger-hours."""
    ok = [s for s, r in sim["strategies"].items() if r.get("applicable")]
    return sorted(ok, key=lambda s: (sim["strategies"][s]["stranded_passengers"],
                                     sim["strategies"][s]["total_passenger_hours"], s))


def verify_strategy(ctx: RunContext, sim: dict, strategy: str, disruption: Disruption, group_id: str = "OD"
                    ) -> tuple[VerificationReport, Journey | None]:
    r = sim["strategies"].get(strategy)
    if not r or not r.get("applicable"):
        return VerificationReport.from_checks([]), None
    j = r["_journeys"].get(group_id)
    if j is None:
        return VerificationReport(verdict="FAIL", checks=[]), None      # stranded: nothing to publish
    journey = Journey(**j)
    holds = [Hold(trip_id=h["trip_id"], station_id=h["station_id"], minutes=h["minutes"]) for h in r["holds"]]
    return verify_journey(ctx, journey, disruption, holds), journey


def render_recommendation(ctx: RunContext, sim: dict, strategy: str, journey: Journey,
                          report: VerificationReport) -> dict:
    r = sim["strategies"][strategy]
    od = next((g for g in r["groups"] if g["group_id"] == "OD"), None)
    return {"strategy": strategy, "name": r["name"], "journey": journey.summary(ctx.service_date),
            "od_group": od, "holds_hypothetical": r["holds"],
            "_journey": journey.model_dump(mode="json"),        # full legs, for independent re-verification
            "verification": {"verdict": report.verdict,
                             "checks_passed": sum(c.verdict == "PASS" for c in report.checks),
                             "checks_total": len(report.checks)}}
