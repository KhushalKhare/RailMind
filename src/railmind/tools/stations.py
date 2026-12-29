"""resolve_station: free-text station name -> station (parent stop) ids."""
from __future__ import annotations

from railmind.tools.base import UnknownStation, tool
from railmind.tools.context import PILOT_STATIONS, RunContext
from railmind.tools.contracts import Source, ToolResult

_SQL = """
SELECT COALESCE(p.stop_id, s.stop_id)                 AS station_id,
       mode() WITHIN GROUP (ORDER BY s.stop_name)     AS name,
       COALESCE(p.stop_name, s.stop_name)             AS parent_name,
       array_agg(s.stop_id ORDER BY s.stop_id)        AS platform_stop_ids,
       round(avg(s.stop_lat), 6), round(avg(s.stop_lon), 6)
  FROM gtfs.stops s
  LEFT JOIN gtfs.stops p ON p.dataset_id = s.dataset_id AND p.stop_id = s.parent_station
 WHERE s.dataset_id = %(ds)s AND s.location_type = 0
   AND (s.stop_name ILIKE ANY(%(pats)s) OR p.stop_name ILIKE ANY(%(pats)s))
 GROUP BY 1, 3
 LIMIT 50
"""


def _norm(s: str) -> str:
    return " ".join(s.lower().replace("hauptbahnhof", "hbf").replace(",", " ").split())


@tool("resolve_station")
def resolve_station(ctx: RunContext, query: str) -> ToolResult:
    q = query.strip()
    if len(q) < 2:
        raise ValueError("station query must have at least 2 characters")
    esc = q.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
    pats = [f"%{esc}%", f"%{esc.replace('Hauptbahnhof', 'Hbf').replace('hauptbahnhof', 'Hbf')}%"]
    lat0, lat1, lon0, lon1 = ctx.bbox
    with ctx.connect() as conn:
        rows = conn.execute(_SQL, {"ds": ctx.dataset_id, "pats": pats}).fetchall()
    cands = [{"station_id": sid, "name": name, "parent_name": pname, "platform_stop_ids": plats,
              "lat": float(lat), "lon": float(lon),
              "in_corridor_scope": lat0 <= lat <= lat1 and lon0 <= lon <= lon1,
              "pilot_station": sid in PILOT_STATIONS}
             for sid, name, pname, plats, lat, lon in rows]
    src = [Source(dataset_id=ctx.dataset_id, table="gtfs.stops", keys={"station_id": c["station_id"]})
           for c in cands]
    if not cands:
        return ToolResult(tool="resolve_station", status="NOT_FOUND", message=f"no station matches {q!r}")

    nq = _norm(q)
    exact = [c for c in cands if nq in (_norm(c["name"]), _norm(c["parent_name"]))]
    main = [c for c in cands if _norm(c["name"]) == f"{nq} hbf"]
    assumptions = []
    if len(exact) == 1:
        chosen = exact
    elif not exact and len(main) == 1:
        chosen = main
        assumptions.append(f"interpreted {q!r} as its main station {main[0]['name']!r}")
    else:
        cands.sort(key=lambda c: (not c["pilot_station"], not c["in_corridor_scope"], c["name"]))
        return ToolResult(tool="resolve_station", status="AMBIGUOUS", data={"candidates": cands[:8]},
                          sources=src, message=f"{len(cands)} stations match {q!r}; ask which one")
    return ToolResult(tool="resolve_station", status="OK", data={"station": chosen[0]}, sources=src[:1],
                      assumptions=assumptions)


_CHECK_SQL = """
SELECT s.stop_id, s.parent_station
  FROM gtfs.stops s
 WHERE s.dataset_id = %(ds)s AND s.stop_id = ANY(%(ids)s)
"""


def check_station_ids(ctx: RunContext, **ids: str | None) -> None:
    """Semantic validation (BUG-008): each given id must be a station-level id of the pinned dataset,
    i.e. what resolve_station returns as station_id. Raises UnknownStation with actionable feedback;
    without it, an invented or platform-level id silently produces an empty (NO_RESULT) answer."""
    given = {k: v for k, v in ids.items() if v is not None}
    if not given:
        return
    with ctx.connect() as conn:
        rows = dict(conn.execute(_CHECK_SQL, {"ds": ctx.dataset_id, "ids": list(given.values())}).fetchall())
    problems = []
    for field, sid in given.items():
        if sid not in rows:
            problems.append(f"{field}={sid!r} is not a station in dataset {ctx.dataset_id}")
        elif rows[sid] is not None:
            problems.append(f"{field}={sid!r} is a platform stop of station {rows[sid]!r}; "
                            f"use station_id {rows[sid]!r}")
    if problems:
        raise UnknownStation("UNKNOWN_STATION: " + "; ".join(problems)
                             + ". Call resolve_station for the station name and retry with its station_id.")
