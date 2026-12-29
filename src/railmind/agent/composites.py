"""Composite agent tools: fewer LLM round trips, same deterministic tools underneath.

Each composite only orchestrates existing tool functions (railmind.tools.*); it adds no railway or
business logic. It records every underlying operation in data["steps"] (op, status, result_id),
so evaluation and Prometheus can tell composite calls from the operations they ran.

Full payloads (journeys, simulation detail) stay in the backend: the graph stores them in state under
stable evidence ids (result_id, journey_id). The LLM receives only the compact views below.
Partial failure: a composite stops at the first step that does not succeed, returns that step's
status, and still returns (and the graph still stores) the results of the steps that did succeed.
"""
from __future__ import annotations

from railmind.recommendation import rank_strategies
from railmind.tools.contracts import Disruption, ToolResult
from railmind.tools.disruption import define_disruption, find_affected_connections
from railmind.tools.routing import find_alternative_routes
from railmind.tools.schedule import find_departures
from railmind.tools.simulation import simulate_strategy
from railmind.tools.stations import resolve_station

STRATEGIES = ("A", "B", "C")
RANKING_RULE = "fewest stranded passengers, then fewest total passenger-hours"


class _Run:
    def __init__(self, name: str):
        self.name, self.steps, self.assumptions, self.data = name, [], [], {}

    def step(self, res: ToolResult) -> ToolResult:
        self.steps.append({"op": res.tool, "status": res.status, "result_id": res.result_id,
                           **({"message": res.message} if res.message and res.status != "OK" else {})})
        self.assumptions += [a for a in res.assumptions if a not in self.assumptions]
        return res

    def result(self, status: str, message: str | None = None, data_class: str = "derived") -> ToolResult:
        return ToolResult(tool=self.name, status=status, message=message, data_class=data_class,
                          data={"steps": self.steps, **self.data}, assumptions=self.assumptions)


def _station(c: dict) -> dict:
    return {"station_id": c["station_id"], "name": c["name"]}


def resolve_disruption_context(ctx, origin: str, departure_from: str, departure_to: str | None, line: str | None,
                               destination: str | None, kind: str, delay_min: int | None) -> ToolResult:
    """resolve_station (origin, destination) -> find_departures -> define_disruption."""
    run = _Run("resolve_disruption_context")
    ids = {}
    for role, query in (("origin", origin), ("destination", destination)):
        if query is None:
            continue
        r = run.step(resolve_station(ctx, query))
        if r.status == "AMBIGUOUS":
            run.data["candidates"] = {role: [_station(c) for c in r.data["candidates"][:6]]}
            return run.result("AMBIGUOUS", f"{role} {query!r} is ambiguous; ask the user which station")
        if r.status != "OK":
            return run.result(r.status, f"{role}: {r.message}")
        run.data[role] = _station(r.data["station"])
        ids[role] = r.data["station"]["station_id"]
    r = run.step(find_departures(ctx, ids["origin"], departure_from, departure_to or departure_from, line))
    if r.status != "OK":
        return run.result(r.status, f"train: {r.message}")
    if r.data["count"] != 1:
        run.data["trains"] = [{k: d[k] for k in ("trip_id", "line", "departure", "destination")}
                              for d in r.data["departures"][:8]]
        return run.result("AMBIGUOUS", f"{r.data['count']} trains depart in that window; ask the user which one "
                                       "(or call again with line or an exact departure time)")
    t = r.data["departures"][0]
    run.data["train"] = {k: t[k] for k in ("trip_id", "line", "departure", "destination")}
    r = run.step(define_disruption(ctx, kind, t["trip_id"], ids["origin"], delay_min))
    if r.status != "OK":
        return run.result(r.status, f"disruption: {r.message}")
    run.data["disruption"] = r.data["disruption"]
    run.data["_context"] = {"origin_station_id": ids["origin"], "destination_station_id": ids.get("destination"),
                            "scheduled_departure": r.data["scheduled_departure"]}
    return run.result("OK", data_class="simulated")


def _context_ids(state: dict, origin: str | None, destination: str | None) -> tuple[str | None, str | None]:
    c = state.get("context") or {}
    return origin or c.get("origin_station_id"), destination or c.get("destination_station_id")


def analyse_disruption(ctx, state: dict, origin_station_id: str | None, destination_station_id: str | None,
                       earliest_departure: str | None, max_results: int) -> ToolResult:
    """find_affected_connections -> find_alternative_routes, on the declared disruption."""
    run = _Run("analyse_disruption")
    d = Disruption(**state["disruption"]) if state.get("disruption") else None
    if d is None:
        return run.result("INVALID_INPUT", "no disruption defined yet: call resolve_disruption_context "
                                           "(or define_disruption) first")
    o, dst = _context_ids(state, origin_station_id, destination_station_id)
    a = run.step(find_affected_connections(ctx, d))
    if a.status in ("OK", "NO_RESULT"):
        run.data["_affected"] = a.data
        run.data["affected"] = {"count": (a.data or {}).get("missed_connections_count", 0),
                                "evidence_id": a.result_id,
                                "items": [[m["station"], m["connecting_line"], m["connecting_trip_id"],
                                           m["connecting_departure"][:5], m["hold_needed_min"]]
                                          for m in (a.data or {}).get("missed_connections", [])[:10]],
                                "columns": ["station", "line", "trip_id", "departs", "hold_needed_min"]}
    else:
        return run.result(a.status, f"affected connections: {a.message}")
    if not (o and dst):
        return run.result("INVALID_INPUT", "origin/destination unknown: pass origin_station_id and "
                                           "destination_station_id, or resolve them first")
    start = earliest_departure or (state.get("context") or {}).get("scheduled_departure", "00:00")[:5]
    r = run.step(find_alternative_routes(ctx, o, dst, start, d, 2, max_results))
    if r.status != "OK":
        return run.result(r.status, f"alternative routes: {r.message}")
    run.data["_journeys"] = r.data["_journeys"]
    run.data["routes"] = [{"journey_id": j["journey_id"], "dep": j["departure"][:5], "arr": j["arrival"][:5],
                           "transfers": j["transfers"], "lines": [l["line"] for l in j["legs"]]}
                          for j in r.data["journeys"]]
    run.data["inputs"] = {"origin_station_id": o, "destination_station_id": dst, "earliest_departure": start}
    return run.result("OK", data_class="simulated")


def simulate_recovery_strategies(ctx, state: dict, origin_station_id: str | None,
                                 destination_station_id: str | None) -> ToolResult:
    """simulate_strategy for ALL strategies, under the hold policy and the configured SYNTHETIC demand.
    No passenger numbers or hold limits are taken from the model."""
    run = _Run("simulate_recovery_strategies")
    if not state.get("disruption"):
        return run.result("INVALID_INPUT", "no disruption defined yet: call resolve_disruption_context first")
    o, dst = _context_ids(state, origin_station_id, destination_station_id)
    if not (o and dst):
        return run.result("INVALID_INPUT", "origin/destination unknown: pass origin_station_id and "
                                           "destination_station_id, or resolve them first")
    r = run.step(simulate_strategy(ctx, Disruption(**state["disruption"]), STRATEGIES,
                                   origin_station_id=o, destination_station_id=dst))
    if r.status != "OK":
        return run.result(r.status, f"simulation: {r.message}", data_class="simulated")
    sim = r.data
    run.data["_simulation"] = sim
    run.data["inputs"] = {"origin_station_id": o, "destination_station_id": dst}
    view = {}
    for s, x in sim["strategies"].items():
        if not x.get("applicable"):
            view[s] = {"applicable": False, "reason": x.get("reason")}
            continue
        od = next((g for g in x["groups"] if g["group_id"] == "OD"), None)
        view[s] = {"applicable": True, "stranded": x["stranded_passengers"],
                   "passenger_hours": x["total_passenger_hours"], "avg_delay_min": x["average_delay_min"],
                   "vs_A_pct": x.get("improvement_vs_A_pct"),
                   "your_group_arrival": od["actual_arrival"][:5] if od and od.get("actual_arrival") else None,
                   **({"holds": [[h["line"], h["station"], h["minutes"]] for h in x["holds"]]} if x.get("holds")
                      else {})}
    run.data["strategies"] = view
    run.data["ranking"] = rank_strategies(sim)
    run.data["ranking_rule"] = RANKING_RULE
    run.data["synthetic_demand"] = sim["synthetic_demand"]
    return run.result("OK", data_class="simulated")
