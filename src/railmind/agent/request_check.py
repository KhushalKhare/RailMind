"""Does the analysed disruption answer the submitted event? (BUG-017)

Journey verification proves that a plan is feasible; these checks bind it to the request. They use only the
structured event, the pinned timetable and the operator's own clarification answer, never LLM text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from railmind.tools.context import RunContext
from railmind.tools.contracts import CheckResult, Disruption, Journey, gtfs_time
from railmind.tools.disruption import disruption_start
from railmind.tools.stations import resolve_station
from railmind.tools.timetable import load_timetable


@dataclass(frozen=True)
class RequestedEvent:
    kind: str
    delay_min: int | None
    origin: str
    destination: str
    departure_time: str                 # HH:MM, scheduled departure at the origin
    line: str | None = None
    clarification: str | None = None    # the operator's answer, if this turn resumes a clarification


def _is_station(ctx: RunContext, name: str, station_id: str | None, clarified: bool) -> bool:
    """The named station; for an ambiguous name, one of its matches, and only after a clarification."""
    r = resolve_station(ctx, name)
    if r.status == "OK":
        return r.data["station"]["station_id"] == station_id
    return clarified and r.status == "AMBIGUOUS" and station_id in {c["station_id"] for c in r.data["candidates"]}


def _names(answer: str | None, departure: str, line: str | None) -> bool:
    """The answer states this departure time (7:23 = 07:23) or this line."""
    if not answer:
        return False
    times = {f"{int(h):02d}:{m}" for h, m in re.findall(r"\b(\d{1,2}):(\d{2})\b", answer)}
    return departure in times or bool(line and re.search(rf"\b{re.escape(line)}\b", answer, re.I))


def check_request(ctx: RunContext, req: RequestedEvent, d: Disruption, journey: Journey | None) -> list[CheckResult]:
    checks: list[CheckResult] = []

    def add(name: str, ok: bool, requested, analysed) -> None:
        checks.append(CheckResult(check=name, verdict="PASS" if ok else "FAIL",
                                  detail=f"requested {requested}, analysed {analysed}"))

    clarified = req.clarification is not None
    run, i = disruption_start(load_timetable(ctx), d)
    call = run.calls[i]
    departure = gtfs_time(call.dep)[:5]
    add("request_kind", d.kind == req.kind, req.kind, d.kind)
    add("request_delay", d.delay_min == req.delay_min, f"{req.delay_min} min", f"{d.delay_min} min")
    add("request_origin", _is_station(ctx, req.origin, call.station_id, clarified)
        and (journey is None or journey.origin_station_id == call.station_id), req.origin, call.station_name)
    if journey is not None:
        add("request_destination", _is_station(ctx, req.destination, journey.destination_station_id, clarified),
            req.destination, journey.legs[-1].alight_station_name)
    same = departure == req.departure_time and (req.line is None or (run.line or "").lower() == req.line.lower())
    add("request_train", same or _names(req.clarification, departure, run.line),
        f"{req.line or 'train'} at {req.departure_time}", f"{run.line or 'train'} at {departure}")
    return checks
