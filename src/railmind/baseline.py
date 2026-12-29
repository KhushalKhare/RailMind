"""Deterministic baseline: a fixed tool pipeline with no LLM.

It is the reference for later architecture comparisons (deterministic vs single-agent vs
multi-agent) and uses the same final-answer schema as the agent.

resolve -> identify train -> affected connections -> alternatives -> simulate A/B/C
-> rank -> verify (first PASS wins) -> answer, else escalate to human review.
"""
from __future__ import annotations

import datetime as dt
import time
from typing import Literal

from pydantic import BaseModel, Field

from railmind.recommendation import (DATA_LABELS, rank_strategies, render_recommendation, strategy_summary,
                                     verify_strategy)
from railmind.tools.context import InvalidServiceDate, RunContext
from railmind.tools.contracts import Disruption, SyntheticDemand, new_id
from railmind.tools.disruption import find_affected_connections
from railmind.tools.routing import find_alternative_routes
from railmind.tools.schedule import find_departures
from railmind.tools.simulation import simulate_strategy
from railmind.tools.stations import resolve_station


class BaselineRequest(BaseModel):
    service_date: dt.date
    origin: str
    destination: str
    departure_time: str | None = Field(None, description="departure of the disrupted train at the origin")
    line: str | None = None
    disruption_kind: Literal["delay", "cancellation"]
    delay_min: int | None = None
    demand: SyntheticDemand = SyntheticDemand()
    max_hold_min: int = 5


def run_baseline(url: str, req: BaselineRequest, *, min_transfer_min: int = 3) -> dict:
    t0 = time.perf_counter()
    ans = {"request_id": new_id("req"), "architecture": "deterministic_baseline", "final_status": None,
           "service_date": req.service_date.isoformat(), "tool_calls": [], "assumptions": [],
           "data_labels": DATA_LABELS}

    def done(status: str, message: str | None = None) -> dict:
        ans.update(final_status=status, message=message,
                   latency_ms=round((time.perf_counter() - t0) * 1000, 1))
        return ans

    try:
        ctx = RunContext.create(url, req.service_date, min_transfer_min=min_transfer_min)
    except InvalidServiceDate as exc:
        return done("INVALID_INPUT", str(exc))
    ans["dataset_id"] = ctx.dataset_id

    def call(fn, *a, **kw):
        r = fn(ctx, *a, **kw)
        ans["tool_calls"].append(r.tool)
        for x in r.assumptions:
            if x not in ans["assumptions"]:
                ans["assumptions"].append(x)
        return r

    st = {}
    for role in ("origin", "destination"):
        r = call(resolve_station, getattr(req, role))
        if r.status == "AMBIGUOUS":
            return done("NEEDS_CLARIFICATION", f"{role} is ambiguous: "
                        + ", ".join(c["name"] for c in r.data["candidates"]))
        if r.status != "OK":
            return done("INVALID_INPUT" if r.status in ("NOT_FOUND", "INVALID_INPUT") else "ERROR", r.message)
        st[role] = r.data["station"]["station_id"]
    if req.departure_time is None:
        return done("NEEDS_CLARIFICATION", "which train? give its departure time at the origin")
    r = call(find_departures, st["origin"], req.departure_time, req.departure_time, line=req.line)
    if r.status != "OK" or r.data["count"] != 1:
        return done("NEEDS_CLARIFICATION", r.message or "no train departs at that time")
    trip = r.data["departures"][0]
    try:
        d = Disruption(kind=req.disruption_kind, trip_id=trip["trip_id"], from_station_id=st["origin"],
                       delay_min=req.delay_min)
    except ValueError as exc:
        return done("INVALID_INPUT", str(exc))
    ans["disruption"] = d.model_dump() | {"line": trip["line"], "departure": trip["departure"]}

    aff = call(find_affected_connections, d)
    ans["affected_connections"] = {"count": (aff.data or {}).get("missed_connections_count", 0),
                                   "items": (aff.data or {}).get("missed_connections", [])}
    alt = call(find_alternative_routes, st["origin"], st["destination"], req.departure_time, disruption=d)
    ans["alternatives"] = alt.data["journeys"] if alt.status == "OK" else []
    sim = call(simulate_strategy, d, demand=req.demand, max_hold_min=req.max_hold_min,
               origin_station_id=st["origin"], destination_station_id=st["destination"])
    if sim.status == "ERROR" or sim.data is None:
        return done("ERROR", sim.message)
    if sim.status == "INVALID_INPUT":
        return done("INVALID_INPUT", sim.message)
    ans["strategies"] = {s: strategy_summary(r) for s, r in sim.data["strategies"].items()}
    ans["synthetic_demand"] = sim.data["synthetic_demand"]

    ans["verification_attempts"] = []
    for s in rank_strategies(sim.data):
        report, journey = verify_strategy(ctx, sim.data, s, d)
        ans["tool_calls"].append("validate_route")
        ans["verification_attempts"].append({"strategy": s, "verdict": report.verdict})
        if report.verdict == "PASS":
            ans["recommendation"] = render_recommendation(ctx, sim.data, s, journey, report)
            return done("RECOMMENDED")
    return done("ESCALATED_HUMAN_REVIEW", "no strategy produced a verified feasible journey for the requested "
                                          "passengers; human review required")
