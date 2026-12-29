"""Builds RunResultOut from the agent answer and the verified graph state.

Every number is copied from tool results / the verified simulation (never from LLM text). Map
coordinates and scheduled times come from the pinned GTFS dataset (REAL). Strategy outcomes are
SIMULATED with SYNTHETIC demand.
"""
from __future__ import annotations

from railmind.recommendation import DATA_LABELS, rank_strategies

_STOPS_SQL = """
SELECT st.stop_sequence, p.stop_id AS station_id, p.stop_name, p.stop_lat, p.stop_lon,
       st.arrival_sec, st.departure_sec
FROM gtfs.stop_times st
JOIN gtfs.stops s ON s.dataset_id = st.dataset_id AND s.stop_id = st.stop_id
JOIN gtfs.stops p ON p.dataset_id = s.dataset_id AND p.stop_id = COALESCE(s.parent_station, s.stop_id)
WHERE st.dataset_id = %s AND st.trip_id = %s
ORDER BY st.stop_sequence"""
_LINE_SQL = """SELECT r.route_short_name FROM gtfs.trips t JOIN gtfs.routes r
               ON r.dataset_id = t.dataset_id AND r.route_id = t.route_id
               WHERE t.dataset_id = %s AND t.trip_id = %s"""


def hhmm(t) -> str | None:
    if t is None:
        return None
    if isinstance(t, int):
        return f"{t // 3600:02d}:{t % 3600 // 60:02d}"
    return str(t)[:5]


def _calls(conn, dataset_id: int, trip_id: str) -> list[dict]:
    return conn.execute(_STOPS_SQL, (dataset_id, trip_id)).fetchall()


def _stop(row, first: bool, last: bool) -> dict:
    return {"station_id": row["station_id"], "name": row["stop_name"], "lat": float(row["stop_lat"]),
            "lon": float(row["stop_lon"]), "arrival": None if first else hhmm(row["arrival_sec"]),
            "departure": None if last else hhmm(row["departure_sec"])}


def _leg_rows(conn, dataset_id: int, leg: dict) -> list[dict]:
    rows = _calls(conn, dataset_id, leg["trip_id"])
    b, a = leg["board_seq"], leg["alight_seq"]
    by_value = [r for r in rows if b <= r["stop_sequence"] <= a]
    if by_value and by_value[0]["station_id"] == leg["board_station_id"] \
            and by_value[-1]["station_id"] == leg["alight_station_id"]:
        return by_value
    by_index = rows[b:a + 1]                       # sequence numbers given as call indexes
    return by_index if by_index and by_index[0]["station_id"] == leg["board_station_id"] else by_value


def journey_stops(conn, dataset_id: int, journey: dict) -> list[dict]:
    rows: list[dict] = []
    for leg in journey.get("legs", []):
        part = _leg_rows(conn, dataset_id, leg)
        if rows and part and rows[-1]["station_id"] == part[0]["station_id"]:
            part = part[1:]                        # transfer station appears once
        rows += part
    return [_stop(r, i == 0, i == len(rows) - 1) for i, r in enumerate(rows)]


def _trip_key(journey: dict) -> tuple:
    return tuple((l["trip_id"], l["board_station_id"], l["alight_station_id"]) for l in journey.get("legs", []))


def build_result(conn, run_id: str, llm_mode: str, ans: dict, values: dict) -> dict:
    status = ans.get("final_status")
    dataset_id = ans.get("dataset_id") or values.get("dataset_id")
    d = ans.get("disruption") or values.get("disruption")
    disruption = None
    original = None
    if d and dataset_id:
        calls = _calls(conn, dataset_id, d["trip_id"])
        line = conn.execute(_LINE_SQL, (dataset_id, d["trip_id"])).fetchone()
        at = next((c for c in calls if c["station_id"] == d.get("from_station_id")), None)
        disruption = {"kind": d["kind"], "delay_min": d.get("delay_min"), "trip_id": d["trip_id"],
                      "line": line["route_short_name"] if line else None,
                      "from_station": at["stop_name"] if at else None,
                      "scheduled_departure": hhmm(at["departure_sec"]) if at else None}
        if calls:
            original = {"label": f"disrupted train {disruption['line'] or d['trip_id']}",
                        "stops": [_stop(c, i == 0, i == len(calls) - 1) for i, c in enumerate(calls)]}

    aff = ans.get("affected_connections")
    affected = None if not aff or aff.get("count") is None else \
        {"missed_connections_count": aff.get("count"), "items": aff.get("items") or []}

    strategies_in = ans.get("strategies") or {}
    ranking = rank_strategies({"strategies": strategies_in}) if strategies_in else []
    strategies = [{"strategy": s, "name": r.get("name", s), "applicable": bool(r.get("applicable")),
                   "reason": r.get("reason"), "total_passenger_hours": r.get("total_passenger_hours"),
                   "stranded_passengers": r.get("stranded_passengers"),
                   "average_delay_min": r.get("average_delay_min"),
                   "affected_passengers": r.get("affected_passengers"),
                   "improvement_vs_A_passenger_hours": 0.0 if s == "A" and r.get("applicable")
                   else r.get("improvement_vs_A_passenger_hours"),
                   "rank": ranking.index(s) + 1 if s in ranking else None}
                  for s, r in sorted(strategies_in.items())]

    recommendation = recommended = None
    rec = ans.get("recommendation") if status == "RECOMMENDED" else None
    if rec:
        s = rec["strategy"]
        j = rec["journey"]
        saved = 0.0 if s == "A" else (strategies_in.get(s) or {}).get("improvement_vs_A_passenger_hours")
        recommendation = {
            "strategy": s, "name": rec.get("name", s),
            "journey": {"departure": hhmm(j["departure"]), "arrival": hhmm(j["arrival"]),
                        "legs": [{"trip_id": l["trip_id"], "line": l.get("line"), "from": l["from"], "to": l["to"],
                                  "dep": hhmm(l["dep"]), "arr": hhmm(l["arr"])} for l in j["legs"]]},
            "passenger_hours_saved_vs_A": saved, "verification": rec["verification"]}
        if dataset_id and rec.get("_journey"):
            recommended = {"label": f"strategy {s} ({rec.get('name', s)})",
                           "stops": journey_stops(conn, dataset_id, rec["_journey"])}

    alternatives = []
    if dataset_id:
        rec_key = _trip_key(rec["_journey"]) if rec and rec.get("_journey") else None
        for jid, journey in list((values.get("candidate_routes") or {}).items()):
            if _trip_key(journey) == rec_key or len(alternatives) >= 5:
                continue
            alternatives.append({"journey_id": jid, "label": f"alternative {len(alternatives) + 1}",
                                 "stops": journey_stops(conn, dataset_id, journey)})

    v = ans.get("verification")
    verification = None if not v else {"verdict": v["verdict"], "checks": [
        {"check": c["check"], "verdict": c["verdict"], "detail": c.get("detail") or ""} for c in v.get("checks", [])]}
    clar = ans.get("clarification")
    return {"run_id": run_id, "final_status": status, "llm_mode": llm_mode, "data_labels": DATA_LABELS,
            "disruption": disruption, "affected_connections": affected, "strategies": strategies,
            "recommendation": recommendation, "verification": verification,
            "routes": {"original": original, "recommended": recommended, "alternatives": alternatives},
            "clarification": {"question": clar["question"]} if clar and clar.get("question") else None,
            "message": ans.get("message")}
