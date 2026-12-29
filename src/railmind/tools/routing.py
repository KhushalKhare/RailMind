"""find_alternative_routes: timetable-aware journeys via CSA on the (disrupted) timetable."""
from __future__ import annotations

from railmind.tools import csa
from railmind.tools.base import parse_hhmm, tool
from railmind.tools.context import RunContext
from railmind.tools.contracts import Disruption, Source, ToolResult
from railmind.tools.stations import check_station_ids
from railmind.tools.timetable import load_timetable


@tool("find_alternative_routes")
def find_alternative_routes(ctx: RunContext, origin_station_id: str, destination_station_id: str,
                            earliest_departure: str, disruption: Disruption | None = None,
                            max_transfers: int = 2, max_results: int = 3) -> ToolResult:
    if origin_station_id == destination_station_id:
        raise ValueError("origin and destination must differ")
    if not (0 <= max_transfers <= 2 and 1 <= max_results <= 5):
        raise ValueError("max_transfers must be 0..2 and max_results 1..5")
    check_station_ids(ctx, origin_station_id=origin_station_id, destination_station_id=destination_station_id)
    tt = load_timetable(ctx).with_disruption(disruption)
    journeys = csa.alternatives(tt, origin_station_id, destination_station_id, parse_hhmm(earliest_departure),
                                max_transfers=max_transfers, max_results=max_results,
                                min_transfer_sec=ctx.min_transfer_sec)
    if not journeys:
        return ToolResult(tool="find_alternative_routes", status="NO_RESULT",
                          message="no feasible journey on this service date within the corridor scope "
                                  "(origin and destination are valid stations of the dataset)",
                          assumptions=list(ctx.assumptions), data_class="derived")
    return ToolResult(
        tool="find_alternative_routes", status="OK",
        data={"journeys": [j.summary(ctx.service_date) for j in journeys],
              "_journeys": [j.model_dump(mode="json") for j in journeys],
              "timetable_overlays": list(tt.overlays)},
        sources=[Source(dataset_id=ctx.dataset_id, table="gtfs.stop_times", keys={"trip_id": l.trip_id})
                 for j in journeys for l in j.legs],
        assumptions=list(ctx.assumptions) + ["routing limited to the corridor scope (bounding box)"],
        data_class="simulated" if disruption else "derived")
