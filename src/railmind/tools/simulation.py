"""simulate_strategy: compare recovery strategies with a deterministic SimPy discrete-event model.

  A  no intervention   - a passenger who misses a train waits for the next train of the lines of
                         their planned journey (no switch to other lines)
  B  rerouting         - a passenger who misses a train is re-planned by CSA on the disrupted timetable
  C  HYPOTHETICAL hold - each broken connecting train is held at the transfer station by the
                         minutes needed (<= max_hold_min); otherwise behaves like A.
                         Simulation only. Nothing is ever executed on a real railway.

Policies decide WHERE passengers go (CSA); SimPy then executes trains and passenger groups as
processes: trains fire arrival/departure events, groups wait for them. The executor raises if a
group would board a train that already left, so an inconsistent itinerary cannot produce numbers.
All inputs are identical for every strategy. No randomness: same input, same output.
"""
from __future__ import annotations

from dataclasses import dataclass

import simpy

from railmind.tools import csa
from railmind.tools.base import tool
from railmind.tools.context import RunContext
from railmind.tools.contracts import Disruption, Journey, SyntheticDemand, ToolResult, gtfs_time
from railmind.tools.disruption import compute_affected, disruption_start
from railmind.tools.passengers import PassengerGroup, build_groups, passenger_delay
from railmind.tools.stations import check_station_ids
from railmind.tools.timetable import Timetable, load_timetable

STRATEGY_NAMES = {"A": "no intervention", "B": "rerouting", "C": "HYPOTHETICAL connection holding"}
Step = tuple[str, int, int]          # (trip_key, board call index, alight call index)


class ExecutionError(RuntimeError):
    """The DES found an itinerary that cannot be executed (a bug, never data)."""


@dataclass
class Outcome:
    steps: list[Step] | None          # None = stranded
    arr: int | None = None
    waited: int = 0                   # seconds waited at transfer stations


def _idx(run, seq: int) -> int | None:
    return next((i for i, c in enumerate(run.calls) if c.seq == seq), None)


def _plan(T: Timetable, g: PassengerGroup, mode: str, mct: int, replan_at_origin: bool = False
          ) -> list[Step] | None:
    """Follow the planned journey on T while it works; at the first break, re-plan per mode.

    replan_at_origin (strategy B): the group has not boarded yet when the disruption becomes
    known (it starts at the disruption station), so it may re-plan before boarding.
    """
    steps: list[Step] = []
    pos, ready = g.origin_station_id, None
    if not replan_at_origin:
        for leg in g.planned.legs:
            key = f"{leg.trip_id}@{leg.trip_service_date.isoformat()}"
            run = T.trips.get(key)
            bi = _idx(run, leg.board_seq) if run else None
            if run is None or bi is None or bi == len(run.calls) - 1 or \
                    (ready is not None and run.calls[bi].dep < ready):
                break
            ai = _idx(run, leg.alight_seq)
            if ai is None:                               # cancelled part: ride to where the train ends
                last = len(run.calls) - 1
                steps.append((key, bi, last))
                pos, ready = run.calls[last].station_id, run.calls[last].arr + mct
                break
            steps.append((key, bi, ai))
            pos, ready = leg.alight_station_id, run.calls[ai].arr + mct
        else:
            return steps
    t0 = ready if ready is not None else g.planned.dep_sec
    exclude = frozenset() if mode == "B" else frozenset(k for k, r in T.trips.items() if r.line not in g.lines)
    js = csa.earliest_arrival(T, pos, g.destination_station_id, t0, max_transfers=2, min_transfer_sec=mct,
                              exclude_trips=exclude)
    if not js:
        return None
    best = min(js, key=lambda j: (j.arr_sec, j.transfers))
    for leg in best.legs:
        key = f"{leg.trip_id}@{leg.trip_service_date.isoformat()}"
        run = T.trips[key]
        steps.append((key, _idx(run, leg.board_seq), _idx(run, leg.alight_seq)))
    return steps


def execute(T: Timetable, plans: dict[str, list[Step] | None], mct: int) -> dict[str, Outcome]:
    """Run trains and passenger groups as SimPy processes."""
    out = {gid: Outcome(None) for gid, s in plans.items() if s is None}
    live = {gid: s for gid, s in plans.items() if s}
    if not live:
        return out
    keys = {k for s in live.values() for k, _, _ in s}
    t_min = min(c.arr for k in keys for c in T.trips[k].calls) - 120
    env = simpy.Environment(initial_time=t_min)
    events: dict[tuple, simpy.Event] = {}
    ev = lambda k, i, kind: events.setdefault((k, i, kind), env.event())

    def train(key):
        for i, c in enumerate(T.trips[key].calls):
            for kind, t in (("arr", c.arr), ("dep", c.dep)):
                if t > env.now:
                    yield env.timeout(t - env.now)
                ev(key, i, kind).succeed()

    def group(gid, steps):
        yield env.timeout(T.trips[steps[0][0]].calls[steps[0][1]].dep - 60 - env.now)
        waited = 0
        for n, (key, bi, ai) in enumerate(steps):
            dep_ev, t_at = ev(key, bi, "dep"), env.now
            prev_key = steps[n - 1][0] if n else None
            if dep_ev.triggered or (n and key != prev_key and env.now + mct > T.trips[key].calls[bi].dep):
                raise ExecutionError(f"group {gid} cannot board {key} at call {bi}")
            yield dep_ev
            if n and key != prev_key:
                waited += env.now - t_at
            yield ev(key, ai, "arr")
        out[gid] = Outcome(steps, env.now, waited)

    for k in sorted(keys):
        env.process(train(k))
    for gid in sorted(live):
        env.process(group(gid, live[gid]))
    env.run()
    missing = set(live) - set(out)
    if missing:
        raise ExecutionError(f"groups did not finish: {sorted(missing)}")
    return out


def _journey(T: Timetable, g: PassengerGroup, steps: list[Step]) -> Journey:
    return Journey(origin_station_id=g.origin_station_id, destination_station_id=g.destination_station_id,
                   legs=[csa.leg_between(T, k, i, j) for k, i, j in steps])


def _metrics(groups, planned: dict[str, Outcome], actual: dict[str, Outcome], downstream_pax_min: int) -> dict:
    per, delays, pax_h, add_wait, affected, stranded = [], [], 0.0, 0.0, 0, 0
    for g in groups:
        p, a = planned[g.group_id], actual[g.group_id]
        r = passenger_delay(p.arr, a.arr, g.pax)
        if r["stranded"]:
            stranded += g.pax
            affected += g.pax
        else:
            delays.append((r["delay_min"], g.pax))
            pax_h += r["passenger_hours"]
            add_wait += (a.waited - p.waited) / 60 * g.pax
            affected += g.pax if r["delay_min"] > 0 else 0
        per.append({"group_id": g.group_id, "description": g.description, "passengers_synthetic": g.pax,
                    "planned_arrival": gtfs_time(p.arr),
                    "actual_arrival": None if a.arr is None else gtfs_time(a.arr), **r})
    n = sum(p for _, p in delays)
    return {"affected_passengers": affected, "stranded_passengers": stranded,
            "average_delay_min": round(sum(d * p for d, p in delays) / n, 1) if n else None,
            "group_passenger_hours": round(pax_h, 2),
            "additional_waiting_passenger_min": round(add_wait, 1),
            "downstream_onboard_passenger_min": downstream_pax_min,
            "total_passenger_hours": round(pax_h + downstream_pax_min / 60, 2),
            "groups": per}


def run_simulation(ctx: RunContext, d: Disruption, strategies=("A", "B", "C"), demand: SyntheticDemand | None = None,
                   max_hold_min: int = 5, origin_station_id: str | None = None,
                   destination_station_id: str | None = None) -> dict:
    demand = demand or SyntheticDemand()
    mct = ctx.min_transfer_sec
    base = load_timetable(ctx)
    groups = build_groups(base, d, demand, mct, origin_station_id, destination_station_id)
    planned = execute(base, {g.group_id: [(f"{l.trip_id}@{l.trip_service_date.isoformat()}",
                                           _idx(base.trips[f"{l.trip_id}@{l.trip_service_date.isoformat()}"], l.board_seq),
                                           _idx(base.trips[f"{l.trip_id}@{l.trip_service_date.isoformat()}"], l.alight_seq))
                                          for l in g.planned.legs] for g in groups}, mct)
    run, start = disruption_start(base, d)
    start_st = run.calls[start].station_id
    disrupted = base.with_disruption(d)
    results = {}
    for s in strategies:
        T, holds, mode, note = disrupted, [], "A" if s == "C" else s, None
        if s == "C":
            if d.kind == "cancellation":
                results[s] = {"strategy": s, "name": STRATEGY_NAMES[s], "applicable": False,
                              "reason": "holding cannot help passengers of a cancelled train"}
                continue
            missed, _ = compute_affected(base, d, mct)
            for m in missed:
                h = m.hold_needed_min(mct)
                if h is not None and 1 <= h <= max_hold_min:
                    T = T.with_hold(m.connecting.trip_id, m.station_id, h)
                    holds.append({"trip_id": m.connecting.trip_id, "line": m.connecting.line,
                                  "station_id": m.station_id, "station": m.station_name, "minutes": h})
            if not holds:
                results[s] = {"strategy": s, "name": STRATEGY_NAMES[s], "applicable": False,
                              "reason": f"every broken connection needs a hold above max_hold_min={max_hold_min}"
                                        if missed else "no broken connection to hold"}
                continue
        plans = {g.group_id: _plan(T, g, mode, mct, replan_at_origin=(s == "B" and g.origin_station_id == start_st))
                 for g in groups}
        actual = execute(T, plans, mct)
        downstream = sum(h["minutes"] for h in holds) * demand.onboard_held_train
        m = _metrics(groups, planned, actual, downstream)
        results[s] = {"strategy": s, "name": STRATEGY_NAMES[s], "applicable": True, "holds": holds,
                      "trains_delayed_by_holds": len(holds),
                      "max_hold_min": max((h["minutes"] for h in holds), default=0), **m,
                      "_journeys": {g.group_id: _journey(T, g, actual[g.group_id].steps).model_dump(mode="json")
                                    for g in groups if actual[g.group_id].steps}}
    a = results.get("A")
    for r in results.values():
        if a and r.get("applicable") and a.get("applicable"):
            delta = round(a["total_passenger_hours"] - r["total_passenger_hours"], 2)
            r["improvement_vs_A_passenger_hours"] = delta
            r["improvement_vs_A_pct"] = round(100 * delta / a["total_passenger_hours"], 1) \
                if a["total_passenger_hours"] else None
    return {"groups": len(groups), "synthetic_demand": demand.model_dump(), "max_hold_min": max_hold_min,
            "strategies": results}


# Connection-holding policy (business constraint, not an LLM decision). HOLD_POLICY_MIN is the hold
# allowance used for strategy C; it equals the baseline and golden-oracle value. HOLD_LIMIT_MAX_MIN is
# the hard safety limit: no configuration or caller may simulate a longer hold. The disruption delay
# (Disruption.delay_min) is a separate scenario input and is never a hold time.
HOLD_POLICY_MIN = 5
HOLD_LIMIT_MAX_MIN = 15


@tool("simulate_strategy")
def simulate_strategy(ctx: RunContext, disruption: Disruption, strategies: list[str] = ("A", "B", "C"),
                      demand: SyntheticDemand | None = None, max_hold_min: int = HOLD_POLICY_MIN,
                      origin_station_id: str | None = None, destination_station_id: str | None = None) -> ToolResult:
    strategies = tuple(dict.fromkeys(strategies))
    if not strategies or any(s not in STRATEGY_NAMES for s in strategies):
        raise ValueError("strategies must be a non-empty subset of A, B, C")
    if not 1 <= max_hold_min <= HOLD_LIMIT_MAX_MIN:      # rejected, never clamped
        raise ValueError(f"max_hold_min must be 1..{HOLD_LIMIT_MAX_MIN} (hard safety limit)")
    check_station_ids(ctx, origin_station_id=origin_station_id, destination_station_id=destination_station_id)
    data = run_simulation(ctx, disruption, strategies, demand, max_hold_min, origin_station_id,
                          destination_station_id)
    if data["groups"] == 0:
        return ToolResult(tool="simulate_strategy", status="NO_RESULT", data=data,
                          message="no passenger group is affected by this disruption", data_class="simulated")
    return ToolResult(
        tool="simulate_strategy", status="OK", data=data, data_class="simulated",
        assumptions=list(ctx.assumptions) + [
            "passenger numbers are SYNTHETIC (no demand data in GTFS)",
            "disruption is SIMULATED; delay persists to the end of the trip (no recovery)",
            "strategy C is HYPOTHETICAL; downstream effect = onboard_held_train x hold minutes "
            "(no vehicle rotations in the feed, so knock-on effects on later trips are not modelled)",
            f"holds above {max_hold_min} min are not considered"])
