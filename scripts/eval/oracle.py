"""Independent oracle v2 for the golden dataset (Python standard library only; imports NOTHING from railmind).

It re-implements, from the written specification (ADR-003, tool docstrings) and not from the code:
  - service activity (calendar + calendar_dates), trips of D and D-1 (shifted by -86400 s)
  - earliest arrival by naive round-based trip expansion (<= 3 trips), a different algorithm from CSA
  - planned connections (first departure per line+terminus within 60 min after arrival + MCT,
    no backtracking) and SYNTHETIC passenger groups (20 per transfer group, 50 OD, 150 onboard held)
  - strategies A (same lines), B (re-plan from origin), C (hold <= 5 min) and their passenger-hours
"""
from __future__ import annotations

import bisect
import csv
import datetime as dt
import hashlib
import io
import math
import zipfile
from collections import defaultdict
from dataclasses import dataclass, replace

MCT = 180
WINDOW = 3600
MAX_HOLD_MIN = 5
BBOX = (51.9, 52.7, 9.3, 11.2)
PAX = {"transfer": 20, "od": 50, "onboard": 150}
INF = float("inf")
ORACLE_VERSION = "2.0.0"


def sec(t: str) -> int:
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def hhmm(s) -> str | None:
    if s is None:
        return None
    sign = "-" if s < 0 else ""
    s = abs(int(s))
    return f"{sign}{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


@dataclass(frozen=True)
class C:
    seq: int
    stop: str
    st: str
    arr: int
    dep: int
    pu: bool
    do: bool
    box: bool


def _rows(zf, name):
    with zf.open(name) as fh:
        yield from csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig"))


def _active(zf, day: dt.date) -> set[str]:
    wd, ymd = day.strftime("%A").lower(), day.strftime("%Y%m%d")
    act = {r["service_id"] for r in _rows(zf, "calendar.txt") if r[wd] == "1" and r["start_date"] <= ymd <= r["end_date"]}
    for r in _rows(zf, "calendar_dates.txt"):
        if r["date"] == ymd:
            (act.add if r["exception_type"] == "1" else act.discard)(r["service_id"])
    return act


class Feed:
    """Trips of D (key 'trip@D') and D-1 shifted by -86400 s (key 'trip@D-1')."""

    def __init__(self, path, day: dt.date):
        self.sha = hashlib.sha256(open(path, "rb").read()).hexdigest()
        self.day = day
        zf = zipfile.ZipFile(path)
        stops = {r["stop_id"]: r for r in _rows(zf, "stops.txt")}
        self.parent = {k: (r.get("parent_station") or k) for k, r in stops.items()}
        self.name = {k: r["stop_name"] for k, r in stops.items()}
        lat0, lat1, lon0, lon1 = BBOX
        box = {k: lat0 <= float(r["stop_lat"]) <= lat1 and lon0 <= float(r["stop_lon"]) <= lon1 for k, r in stops.items()}
        rline = {r["route_id"]: r["route_short_name"] for r in _rows(zf, "routes.txt")}
        trips = {r["trip_id"]: (r["route_id"], r["service_id"]) for r in _rows(zf, "trips.txt")}
        days = {day: 0, day - dt.timedelta(days=1): -86400}
        act = {d: _active(zf, d) for d in days}
        runs_of = defaultdict(list)                       # trip_id -> [(date, shift)]
        for t, (_, sid) in trips.items():
            for d, sh in days.items():
                if sid in act[d]:
                    runs_of[t].append((d, sh))
        raw = defaultdict(list)
        for r in _rows(zf, "stop_times.txt"):
            if r["trip_id"] in runs_of:
                raw[r["trip_id"]].append((int(r["stop_sequence"]), r["stop_id"], sec(r["arrival_time"]),
                                          sec(r["departure_time"]), r.get("pickup_type") != "1",
                                          r.get("drop_off_type") != "1"))
        self.trips: dict[str, list[C]] = {}
        self.line: dict[str, str] = {}
        self.trip_id: dict[str, str] = {}
        self.raw_rows = {}
        for t, rows in raw.items():
            rows.sort()
            self.raw_rows[t] = rows
            for d, sh in runs_of[t]:
                calls = [C(q, s, self.parent[s], a + sh, b + sh, pu, do, box[s]) for q, s, a, b, pu, do in rows]
                if sh and calls[-1].arr < 0:
                    continue
                key = f"{t}@{d.isoformat()}"
                self.trips[key], self.line[key], self.trip_id[key] = calls, rline[trips[t][0]], t
        self.station_name = {}
        for k, r in stops.items():
            if not r.get("parent_station"):
                self.station_name[k] = r["stop_name"]

    def key_of(self, trip_id: str) -> str | None:
        own = f"{trip_id}@{self.day.isoformat()}"
        if own in self.trips:
            return own
        prev = f"{trip_id}@{(self.day - dt.timedelta(days=1)).isoformat()}"
        return prev if prev in self.trips else None


def index(trips: dict[str, list[C]]):
    idx = defaultdict(list)
    for k, calls in trips.items():
        for i, c in enumerate(calls[:-1]):
            if c.pu:
                idx[c.st].append((c.dep, k, i))
    for v in idx.values():
        v.sort()
    return idx


def earliest(trips, idx, o, d, t0, *, max_trips=3, allowed_lines=None, line=None, first_key=None):
    """Naive round-based trip expansion. Returns (arrival, legs[(key, i, j)]) or None."""
    best_arr: dict[str, float] = {o: -INF}
    ready = {o: (t0, [])}
    result = None
    for k in range(max_trips):
        new: dict[str, tuple] = {}
        for st, (tr, legs) in ready.items():
            lst = idx.get(st, [])
            for dep, key, i in lst[bisect.bisect_left(lst, (tr, "", -1)):]:
                if k == 0 and first_key and key != first_key:
                    continue
                if allowed_lines is not None and line[key] not in allowed_lines:
                    continue
                if k > 0 and st == o:
                    continue
                calls = trips[key]
                for j in range(i + 1, len(calls)):
                    c = calls[j]
                    if not c.do or c.st == o:
                        continue
                    if c.arr < best_arr.get(c.st, INF) and c.arr < new.get(c.st, (INF,))[0]:
                        new[c.st] = (c.arr, legs + [(key, i, j)])
        if not new:
            break
        if d in new and (result is None or new[d][0] < result[0]):
            result = new[d]
        for st, (a, _) in new.items():
            best_arr[st] = a
        ready = {st: (a + MCT, legs) for st, (a, legs) in new.items() if st != d}
    return result


def delayed(trips, key, start, minutes):
    out = dict(trips)
    c, d = trips[key], minutes * 60
    out[key] = c[:start] + [replace(c[start], dep=c[start].dep + d)] + \
        [replace(x, arr=x.arr + d, dep=x.dep + d) for x in c[start + 1:]]
    return out


def cancelled(trips, key, start):
    out = dict(trips)
    if start == 0:
        del out[key]
    else:
        out[key] = trips[key][: start + 1]
    return out


@dataclass
class Group:
    gid: str
    pax: int
    origin: str
    dest: str
    legs: list            # planned [(key, i, j)] on the base timetable
    planned_arr: int
    planned_dep: int


def planned_connections(feed: Feed, key: str, start: int, dis_trips):
    """[(feeder idx i, station, other key, j, dep, new_arr or None)] for broken planned connections."""
    run, seen, out = feed.trips[key], set(), []
    new_run = dis_trips.get(key)
    by_station = defaultdict(list)
    for k, calls in feed.trips.items():
        for j, c in enumerate(calls):
            by_station[c.st].append((k, j))
    for i in range(start + 1, len(run)):
        call = run[i]
        if not (call.do and call.box):
            continue
        new_arr = new_run[i].arr if new_run is not None and i < len(new_run) else None
        visited = {c.st for c in run[:i]}
        cands = []
        for k, j in by_station[call.st]:
            oc = feed.trips[k]
            if k == key or j >= len(oc) - 1 or not oc[j].pu or oc[j + 1].st in visited:
                continue
            if call.arr + MCT <= oc[j].dep <= call.arr + WINDOW:
                cands.append((oc[j].dep, k, j))
        cands.sort()
        first = set()
        for dep, k, j in cands:
            dirn = (feed.line[k], feed.trips[k][-1].st)
            if k in seen or dirn in first:
                continue
            first.add(dirn)
            seen.add(k)
            if new_arr is None or dep < new_arr + MCT:
                out.append((i, call.st, k, j, dep, new_arr))
    return out


def groups_for(feed: Feed, idx, key, start, broken, origin=None, dest=None):
    run = feed.trips[key]
    gs = []
    for n, (i, st, k, j, dep, _) in enumerate(broken, 1):
        oc = feed.trips[k]
        di = next((x for x in range(len(oc) - 1, j, -1) if oc[x].box and oc[x].do), None)
        if di is None or start >= i:
            continue
        gs.append(Group(f"T{n}", PAX["transfer"], run[start].st, oc[di].st, [(key, start, i), (k, j, di)],
                        oc[di].arr, run[start].dep))
    if origin and dest:
        oi = next(x for x, c in enumerate(run) if c.st == origin)
        r = earliest(feed.trips, idx, origin, dest, run[oi].dep, first_key=key)
        if r is None:
            raise ValueError("no planned OD journey on this train")
        gs.append(Group("OD", PAX["od"], origin, dest, r[1], r[0], run[oi].dep))
    return gs


def policy_a(trips, idx, line, g: Group, *, replan_lines=True):
    pos, ready = g.origin, None
    for key, i, j in g.legs:
        calls = trips.get(key)
        if calls is None or i >= len(calls) - 1 or (ready is not None and calls[i].dep < ready):
            break
        if j >= len(calls):
            pos, ready = calls[-1].st, calls[-1].arr + MCT
            break
        pos, ready = calls[j].st, calls[j].arr + MCT
    else:
        return trips[g.legs[-1][0]][g.legs[-1][2]].arr
    lines = {line[k] for k, _, _ in g.legs} if replan_lines else None
    r = earliest(trips, idx, pos, g.dest, ready if ready is not None else g.planned_dep, allowed_lines=lines, line=line)
    return None if r is None else r[0]


def policy_b(trips, idx, line, g: Group):
    r = earliest(trips, idx, g.origin, g.dest, g.planned_dep, line=line)
    return None if r is None else r[0]


def evaluate(feed: Feed, trip_id: str, origin: str, dest: str, kind: str, minutes: int | None):
    """Oracle outcome for one scenario (disruption starts at the origin, as in the golden requests)."""
    key = feed.key_of(trip_id)
    run = feed.trips[key]
    start = next(x for x, c in enumerate(run) if c.st == origin)
    base_idx = index(feed.trips)
    dis = delayed(feed.trips, key, start, minutes) if kind == "delay" else cancelled(feed.trips, key, start)
    broken = planned_connections(feed, key, start, dis)
    groups = groups_for(feed, base_idx, key, start, broken, origin, dest)
    dis_idx = index(dis)
    out = {"trip_key": key, "broken_connections": [
        {"station": st, "trip_id": feed.trip_id[k], "dep": hhmm(dep), "new_arr": hhmm(na),
         "hold_needed_min": None if na is None else max(0, math.ceil((na + MCT - dep) / 60))}
        for i, st, k, j, dep, na in broken], "groups": len(groups), "strategies": {}}
    od = next(g for g in groups if g.gid == "OD")
    out["planned_od_arrival"] = hhmm(od.planned_arr)
    out["planned_od_legs"] = [feed.trip_id[k] for k, _, _ in od.legs]

    def metrics(arrs, downstream_pax_min=0):
        stranded = sum(g.pax for g in groups if arrs[g.gid] is None)
        ph = sum(g.pax * (arrs[g.gid] - g.planned_arr) / 3600 for g in groups if arrs[g.gid] is not None)
        return {"stranded_passengers": stranded, "total_passenger_hours": round(ph + downstream_pax_min / 60, 3),
                "od_arrival": hhmm(arrs["OD"])}

    out["strategies"]["A"] = metrics({g.gid: policy_a(dis, dis_idx, feed.line, g) for g in groups})
    out["strategies"]["B"] = metrics({g.gid: policy_b(dis, dis_idx, feed.line, g) for g in groups})
    if kind == "cancellation":
        out["strategies"]["C"] = {"applicable": False}
    else:
        held, holds = dis, []
        for i, st, k, j, dep, na in broken:
            h = math.ceil((na + MCT - dep) / 60)
            if 1 <= h <= MAX_HOLD_MIN:
                held = delayed(held, k, j, h)
                holds.append({"trip_id": feed.trip_id[k], "station": st, "minutes": h})
        if not holds:
            out["strategies"]["C"] = {"applicable": False}
        else:
            h_idx = index(held)
            m = metrics({g.gid: policy_a(held, h_idx, feed.line, g) for g in groups},
                        sum(h["minutes"] for h in holds) * PAX["onboard"])
            out["strategies"]["C"] = m | {"holds": holds}
    for s in out["strategies"].values():
        s.setdefault("applicable", True)
    ranked = sorted((s for s, r in out["strategies"].items() if r["applicable"]),
                    key=lambda s: (out["strategies"][s]["stranded_passengers"],
                                   out["strategies"][s]["total_passenger_hours"], s))
    out["ranking"] = ranked
    rec = next((s for s in ranked if out["strategies"][s]["od_arrival"] is not None), None)
    out["expected_strategy"] = rec
    # near-ties (< 0.05 passenger-hours, rounding of the system) are accepted as equally correct
    if rec:
        r0 = out["strategies"][rec]
        out["acceptable_strategies"] = sorted(
            s for s in ranked if out["strategies"][s]["od_arrival"] is not None
            and out["strategies"][s]["stranded_passengers"] == r0["stranded_passengers"]
            and abs(out["strategies"][s]["total_passenger_hours"] - r0["total_passenger_hours"]) < 0.05)
        out["expected_od_arrival"] = r0["od_arrival"]
    else:
        out["acceptable_strategies"], out["expected_od_arrival"] = [], None
    out["expected_status"] = "RECOMMENDED" if rec else "ESCALATED_HUMAN_REVIEW"
    return out
