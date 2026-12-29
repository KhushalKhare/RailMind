"""Tool registry for the agent: JSON schemas generated from Pydantic argument models.

dataset_id and service_date are never LLM arguments: they come from the pinned RunContext.
The disruption is declared once (define_disruption) and then injected from state, so every
later tool and the verifier use exactly the same scenario.
Routes are referenced by journey_id; the LLM never writes a journey (or SQL) itself.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from railmind.agent import composites
from railmind.recommendation import strategy_summary
from railmind.tools.context import RunContext
from railmind.tools.contracts import Disruption, Journey, SyntheticDemand, ToolResult
from railmind.tools.disruption import define_disruption, find_affected_connections
from railmind.tools.passengers import calculate_passenger_delay
from railmind.tools.routing import find_alternative_routes
from railmind.tools.schedule import find_departures, get_train_schedule
from railmind.tools.simulation import HOLD_LIMIT_MAX_MIN, HOLD_POLICY_MIN, simulate_strategy
from railmind.tools.stations import resolve_station
from railmind.tools.validation import validate_route

MAX_RESULT_CHARS = 6000


class StrictArgs(BaseModel):
    """Application-side validation of LLM tool arguments. Provider-side validation is disabled
    (BUG-006), so this must be at least as strict: unknown fields (e.g. a smuggled dataset_id) and
    type coercion ("5" -> 5, 5.0 -> 5) are rejected and returned to the model as INVALID_INPUT."""
    model_config = ConfigDict(extra="forbid", strict=True)


HHMM = Field(pattern=r"^\d{1,2}:\d{2}$", description="HH:MM on the service day (hours may exceed 23)")


class ResolveStationArgs(StrictArgs):
    query: str = Field(min_length=2, max_length=80, description="station name as written by the user")


class FindDeparturesArgs(StrictArgs):
    station_id: str = Field(description="station_id from resolve_station")
    time_from: str = HHMM
    time_to: str = HHMM
    line: str | None = Field(None, description="line filter, e.g. RE60")
    towards_station_id: str | None = Field(None, description="only trains calling later at this station")


class GetTrainScheduleArgs(StrictArgs):
    trip_id: str


class DefineDisruptionArgs(StrictArgs):
    kind: Literal["delay", "cancellation"]
    trip_id: str = Field(description="trip_id of the disrupted train (from find_departures)")
    from_station_id: str = Field(description="station where the delay/cancellation starts")
    delay_min: int | None = Field(None, ge=1, le=600, description="required for kind=delay: how late the "
                                  "disrupted train runs. This is the disruption, never a connection-holding time")


class NoArgs(StrictArgs):
    pass


class FindAlternativeRoutesArgs(StrictArgs):
    origin_station_id: str
    destination_station_id: str
    earliest_departure: str = HHMM
    apply_disruption: bool = Field(True, description="route on the disrupted timetable")
    max_transfers: int = Field(2, ge=0, le=2)
    max_results: int = Field(3, ge=1, le=5)


class SimulateStrategyArgs(StrictArgs):
    strategies: list[Literal["A", "B", "C"]] = Field(["A", "B", "C"])
    origin_station_id: str = Field(description="where the requested passenger group boards the disrupted train")
    destination_station_id: str = Field(description="where the requested passenger group travels to")
    per_transfer_group: int | None = Field(None, ge=0, le=10000, description="SYNTHETIC override")
    onboard_held_train: int | None = Field(None, ge=0, le=10000, description="SYNTHETIC override")
    requested_od_group: int | None = Field(None, ge=0, le=10000, description="SYNTHETIC override")

    @model_validator(mode="before")
    @classmethod
    def _hold_is_policy(cls, data):
        # The hold allowance is a business constraint enforced in Python (BUG-006), not an agent argument.
        # Rejected with an explanation, never clamped or silently ignored.
        if isinstance(data, dict) and "max_hold_min" in data:
            raise ValueError(f"max_hold_min is not an argument: connection holding is limited by application "
                             f"policy to {HOLD_POLICY_MIN} min (hard safety limit {HOLD_LIMIT_MAX_MIN} min). "
                             f"The disruption delay (delay_min) is not a hold time. Call again without it.")
        return data


class ValidateRouteArgs(StrictArgs):
    journey_id: str = Field(description="journey_id from find_alternative_routes")


class PassengerDelayArgs(StrictArgs):
    planned_arrival: str = HHMM
    actual_arrival: str | None = HHMM
    passengers: int = Field(ge=0, le=100000)


class SubmitRecommendationArgs(StrictArgs):
    strategy: Literal["A", "B", "C"]
    rationale: str = Field(max_length=1200, description="short reasoning; numbers are rendered by the system")
    simulation_result_id: str | None = Field(None, description="default: latest simulate_strategy result")


class ClarificationArgs(StrictArgs):
    question: str = Field(max_length=400)
    missing_fields: list[str] = []


class UnknownArgs(StrictArgs):
    reason: str = Field(max_length=600)


class ResolveDisruptionContextArgs(StrictArgs):
    origin: str = Field(min_length=2, max_length=80, description="station where the disrupted train departs, "
                                                                 "as written by the user")
    departure_from: str = Field(pattern=r"^\d{1,2}:\d{2}$", description="departure time at origin, HH:MM "
                                                                       "(or start of a window)")
    departure_to: str | None = Field(None, pattern=r"^\d{1,2}:\d{2}$", description="end of window, max 6 h")
    line: str | None = Field(None, description="line filter, e.g. RE60")
    destination: str | None = Field(None, min_length=2, max_length=80, description="passengers' destination")
    kind: Literal["delay", "cancellation"]
    delay_min: int | None = Field(None, ge=1, le=600, description="required for kind=delay: how late the train "
                                                                  "runs (the disruption, never a hold time)")


class AnalyseDisruptionArgs(StrictArgs):
    origin_station_id: str | None = Field(None, description="default: resolved origin")
    destination_station_id: str | None = Field(None, description="default: resolved destination")
    earliest_departure: str | None = Field(None, pattern=r"^\d{1,2}:\d{2}$",
                                           description="default: scheduled departure of the disrupted train")
    max_results: int = Field(3, ge=1, le=5)


class SimulateRecoveryArgs(StrictArgs):
    origin_station_id: str | None = Field(None, description="default: resolved origin")
    destination_station_id: str | None = Field(None, description="default: resolved destination")

    @model_validator(mode="before")
    @classmethod
    def _policy_only(cls, data):
        if isinstance(data, dict) and "max_hold_min" in data:
            raise ValueError(f"max_hold_min is not an argument: holding is limited by application policy to "
                             f"{HOLD_POLICY_MIN} min (hard safety limit {HOLD_LIMIT_MAX_MIN} min). Call again without it.")
        return data


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args: type[BaseModel]
    run: Callable[[RunContext, BaseModel, dict], ToolResult] | None = None    # None = control tool


def _disruption(state: dict) -> Disruption:
    if not state.get("disruption"):
        raise ValueError("no disruption defined yet: call define_disruption first")
    return Disruption(**state["disruption"])


def _define(ctx: RunContext, a: DefineDisruptionArgs, state: dict) -> ToolResult:
    return define_disruption(ctx, a.kind, a.trip_id, a.from_station_id, a.delay_min)


def _validate(ctx: RunContext, a: ValidateRouteArgs, state: dict) -> ToolResult:
    j = state.get("candidate_routes", {}).get(a.journey_id)
    if j is None:
        raise KeyError(f"unknown journey_id {a.journey_id}")
    return validate_route(ctx, Journey(**j), Disruption(**state["disruption"]) if state.get("disruption") else None)


def _user_numbers(state: dict) -> set[int]:
    text = " ".join(m["content"] for m in state.get("messages") or []
                    if m.get("role") == "user" and isinstance(m.get("content"), str))
    return {int(n) for n in re.findall(r"\d+", text)}


def _simulate(ctx: RunContext, a: SimulateStrategyArgs, state: dict) -> ToolResult:
    overrides = {k: v for k in ("per_transfer_group", "onboard_held_train", "requested_od_group")
                 if (v := getattr(a, k)) is not None}
    # Passenger numbers may only come from the user's own words; otherwise the configured SYNTHETIC
    # defaults apply. Live req_e1817d9b sent onboard_held_train=1, which nobody had stated.
    invented = {k: v for k, v in overrides.items() if v not in _user_numbers(state)}
    if invented:
        raise ValueError(f"passenger numbers {invented} do not appear in the user's request: omit them to use "
                         "the configured SYNTHETIC demand defaults")
    # max_hold_min is deliberately not passed: the agent always simulates under the policy allowance
    return simulate_strategy(ctx, _disruption(state), a.strategies, SyntheticDemand(**overrides),
                             origin_station_id=a.origin_station_id,
                             destination_station_id=a.destination_station_id)


def _ctx(ctx, a, s):
    return composites.resolve_disruption_context(ctx, a.origin, a.departure_from, a.departure_to, a.line,
                                                 a.destination, a.kind, a.delay_min)


SPECS = [
    ToolSpec("resolve_disruption_context", "Composite: resolve origin (and destination) station, identify the "
             "disrupted train departing in the given window and declare the SIMULATED disruption. Returns "
             "AMBIGUOUS with candidates if the station or train is not unique.", ResolveDisruptionContextArgs, _ctx),
    ToolSpec("analyse_disruption", "Composite: connections broken by the declared disruption plus alternative "
             "journeys (CSA) for the passengers. Returns journey_ids as evidence.", AnalyseDisruptionArgs,
             lambda c, a, s: composites.analyse_disruption(c, s, a.origin_station_id, a.destination_station_id,
                                                           a.earliest_departure, a.max_results)),
    ToolSpec("simulate_recovery_strategies", "Composite: simulate ALL strategies A, B, C (hold allowance and "
             "SYNTHETIC passenger numbers are fixed by policy) and rank them. Its result_id is the evidence for "
             "submit_recommendation.", SimulateRecoveryArgs,
             lambda c, a, s: composites.simulate_recovery_strategies(c, s, a.origin_station_id,
                                                                     a.destination_station_id)),
    ToolSpec("resolve_station", "Find a station by name. Returns station_id or AMBIGUOUS candidates.",
             ResolveStationArgs, lambda c, a, s: resolve_station(c, a.query)),
    ToolSpec("find_departures", "Trains departing a station in a time window (max 6 h) on the service date.",
             FindDeparturesArgs, lambda c, a, s: find_departures(c, a.station_id, a.time_from, a.time_to, a.line,
                                                                 a.towards_station_id)),
    ToolSpec("get_train_schedule", "All calls of one train (trip_id) on the service date.",
             GetTrainScheduleArgs, lambda c, a, s: get_train_schedule(c, a.trip_id)),
    ToolSpec("define_disruption", "Declare the (simulated) disruption: which train, where it starts, delay "
             "minutes or cancellation. Required before affected connections, routing or simulation.",
             DefineDisruptionArgs, _define),
    ToolSpec("find_affected_connections", "Planned connections broken by the declared disruption.",
             NoArgs, lambda c, a, s: find_affected_connections(c, _disruption(s))),
    ToolSpec("find_alternative_routes", "Timetable-feasible journeys (CSA) between two stations.",
             FindAlternativeRoutesArgs,
             lambda c, a, s: find_alternative_routes(c, a.origin_station_id, a.destination_station_id,
                                                     a.earliest_departure,
                                                     _disruption(s) if a.apply_disruption and s.get("disruption")
                                                     else None, a.max_transfers, a.max_results)),
    ToolSpec("simulate_strategy", "Simulate strategies A (no intervention), B (rerouting), C (HYPOTHETICAL "
             f"holding of connecting trains, at most {HOLD_POLICY_MIN} min by fixed application policy; not an "
             "argument, and unrelated to the disruption delay) for the declared disruption with SYNTHETIC "
             "passenger groups.",
             SimulateStrategyArgs, _simulate),
    ToolSpec("validate_route", "Independently check a journey_id against the database.", ValidateRouteArgs,
             _validate),
    ToolSpec("calculate_passenger_delay", "Delay minutes and passenger-hours (arithmetic).", PassengerDelayArgs,
             lambda c, a, s: calculate_passenger_delay(c, a.planned_arrival, a.actual_arrival, a.passengers)),
    ToolSpec("submit_recommendation", "Submit the chosen strategy. It is verified deterministically before "
             "anything is published.", SubmitRecommendationArgs),
    ToolSpec("request_clarification", "Ask the user for missing or ambiguous information.", ClarificationArgs),
    ToolSpec("report_unknown", "Stop: the request cannot be answered reliably with the available data.",
             UnknownArgs),
]
REGISTRY = {s.name: s for s in SPECS}
CONTROL_TOOLS = {s.name for s in SPECS if s.run is None}
COMPOSITE_TOOLS = {"resolve_disruption_context", "analyse_disruption", "simulate_recovery_strategies"}


def _clean(schema: dict) -> dict:
    if isinstance(schema, dict):
        return {k: _clean(v) for k, v in schema.items() if k != "title"}
    if isinstance(schema, list):
        return [_clean(v) for v in schema]
    return schema


# LLM-facing toolsets. Every tool stays registered and executable; a toolset only decides which schemas
# are offered to the model. "granular" is the Phase 3/4 architecture, kept for comparison.
TOOLSETS = {
    "granular": ["resolve_station", "find_departures", "get_train_schedule", "define_disruption",
                 "find_affected_connections", "find_alternative_routes", "simulate_strategy", "validate_route",
                 "calculate_passenger_delay", "submit_recommendation", "request_clarification", "report_unknown"],
    "optimized": ["resolve_disruption_context", "analyse_disruption", "simulate_recovery_strategies",
                  "resolve_station", "find_departures", "get_train_schedule", "validate_route",
                  "submit_recommendation", "request_clarification", "report_unknown"],
    "all": [s.name for s in SPECS],
}
DEFAULT_TOOLSET = "optimized"


def tool_schemas(toolset: str = DEFAULT_TOOLSET) -> list[dict]:
    return [{"type": "function", "function": {"name": s.name, "description": s.description,
                                              "parameters": _clean(s.args.model_json_schema())}}
            for s in SPECS if s.name in TOOLSETS[toolset]]


def summarize(result: ToolResult) -> str:
    """Compact JSON for the LLM: internal keys (leading '_') removed, size-capped."""
    def strip(x):
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if not str(k).startswith("_")}
        if isinstance(x, list):
            return [strip(v) for v in x]
        return x
    data = result.data
    if result.tool in COMPOSITE_TOOLS and data:      # compact: [op, status] per underlying step
        data = {**data, "steps": [[s["op"], s["status"]] for s in data.get("steps", [])]}
    if result.tool == "simulate_strategy" and data:
        data = {**data, "strategies": {k: strategy_summary(v) for k, v in data["strategies"].items()}}
    body = {"result_id": result.result_id, "status": result.status, "message": result.message,
            "data_class": result.data_class, "data": strip(data), "assumptions": result.assumptions}
    text = json.dumps(body, ensure_ascii=False, default=str)
    # BUG-009: never cut the JSON text. Shorten the longest top-level list in data (keeping a prefix,
    # items unchanged) and report what was omitted; the full result stays in backend state.
    totals: dict[str, int] = {}
    while len(text) > MAX_RESULT_CHARS and isinstance(body["data"], dict):
        lists = {k: v for k, v in body["data"].items() if isinstance(v, list) and v}
        if not lists:
            break
        k = max(lists, key=lambda key: len(json.dumps(lists[key], default=str)))
        totals.setdefault(k, len(lists[k]))
        body["data"][k] = lists[k][:len(lists[k]) // 2]
        body["truncated"] = {f: {"shown": len(body["data"][f]), "total": n} for f, n in totals.items()}
        text = json.dumps(body, ensure_ascii=False, default=str)
    return text
