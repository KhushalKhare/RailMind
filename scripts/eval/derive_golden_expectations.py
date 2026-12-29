"""Independent oracle for the golden dataset.

Derives expected values for tests/golden/scenarios.json straight from the raw GTFS ZIP
with the Python standard library only. It deliberately imports NOTHING from railmind
(no CSA, no timetable loader, no database), so a bug in the tools cannot confirm itself.

Method (brute force, simple on purpose):
  - service activity from calendar.txt + calendar_dates.txt
  - journeys: exhaustive search over direct and one-transfer itineraries (min transfer 3 min)
  - disruption: delay shifts the train from the origin onward; cancellation removes it from the origin
  - strategy A: follow the plan; after a break take the next train of the same line
  - strategy B: earliest arrival from the origin at the planned departure on the disrupted timetable
  - strategy C: hold the planned connecting train by ceil(needed slack) if <= 5 min

Usage: python scripts/eval/derive_golden_expectations.py [--zip data/raw/gtfs/latest.zip]
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import math
import zipfile
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "tests" / "golden" / "scenarios.json"
MCT = 180
MAX_HOLD = 5 * 60
D = dt.date(2027, 1, 7)
PEINE, WOLFSBURG, LEHRTE, HANNOVER, BRAUNSCHWEIG = "e3z", "bui6", "csdf", "23r3", "4wxw"


def sec(t: str) -> int:
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def hhmm(s: int | None) -> str | None:
    return None if s is None else f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def rows(zf, name):
    with zf.open(name) as fh:
        yield from csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig"))


class Feed:
    def __init__(self, path: Path, day: dt.date):
        self.sha = hashlib.sha256(path.read_bytes()).hexdigest()
        zf = zipfile.ZipFile(path)
        wd = day.strftime("%A").lower()
        ymd = day.strftime("%Y%m%d")
        active = {r["service_id"] for r in rows(zf, "calendar.txt")
                  if r[wd] == "1" and r["start_date"] <= ymd <= r["end_date"]}
        for r in rows(zf, "calendar_dates.txt"):
            if r["date"] == ymd:
                (active.add if r["exception_type"] == "1" else active.discard)(r["service_id"])
        self.parent = {r["stop_id"]: (r.get("parent_station") or r["stop_id"]) for r in rows(zf, "stops.txt")}
        line = {r["route_id"]: r["route_short_name"] for r in rows(zf, "routes.txt")}
        self.line = {r["trip_id"]: line[r["route_id"]] for r in rows(zf, "trips.txt") if r["service_id"] in active}
        calls = defaultdict(list)
        for r in rows(zf, "stop_times.txt"):
            if r["trip_id"] in self.line:
                calls[r["trip_id"]].append((int(r["stop_sequence"]), self.parent[r["stop_id"]],
                                            sec(r["arrival_time"]), sec(r["departure_time"]),
                                            r.get("pickup_type") != "1", r.get("drop_off_type") != "1"))
        self.trips = {t: sorted(c) for t, c in calls.items()}

    def disrupted(self, trip, kind, minutes=0, from_station=None):
        trips = dict(self.trips)
        c = trips[trip]
        i = next(k for k, x in enumerate(c) if x[1] == from_station)
        if kind == "cancellation":
            if i == 0:
                del trips[trip]
            else:
                trips[trip] = c[: i + 1]
        else:
            d = minutes * 60
            trips[trip] = c[:i] + [(c[i][0], c[i][1], c[i][2], c[i][3] + d, *c[i][4:])] + \
                [(s, st, a + d, b + d, p, q) for s, st, a, b, p, q in c[i + 1:]]
        return trips


def legs_from(trips, station, t0, *, only_trip=None, only_lines=None, line_of=None):
    """(trip, board_idx, alight_station, arr) for every ride from station departing >= t0."""
    for trip, c in trips.items():
        if only_trip and trip != only_trip:
            continue
        if only_lines and line_of[trip] not in only_lines:
            continue
        for i, x in enumerate(c[:-1]):
            if x[1] == station and x[4] and x[3] >= t0:
                for y in c[i + 1:]:
                    if y[5]:
                        yield trip, x[3], y[1], y[2]
                break


def best_journey(trips, o, d, t0, line_of, *, first_trip=None, only_lines=None):
    """Earliest arrival, <= 1 transfer, ties: fewer transfers then later departure. Returns (arr, legs)."""
    best = None
    for t1, dep1, s1, a1 in legs_from(trips, o, t0, only_trip=first_trip, only_lines=only_lines, line_of=line_of):
        if s1 == d:
            cand = (a1, 0, -dep1, [(t1, o, d, dep1, a1)])
        else:
            cand = None
            for t2, dep2, s2, a2 in legs_from(trips, s1, a1 + MCT, only_lines=only_lines, line_of=line_of):
                if s2 == d and t2 != t1 and (cand is None or a2 < cand[0]):
                    cand = (a2, 1, -dep1, [(t1, o, s1, dep1, a1), (t2, s1, d, dep2, a2)])
        if cand and (best is None or cand[:3] < best[:3]):
            best = cand
    return None if best is None else (best[0], best[3])


def scenario(feed, sid, desc, o, d, dep, kind, minutes=None):
    trip = next(t for t, c in feed.trips.items() if any(x[1] == o and x[3] == sec(dep) and x[4] for x in c[:-1]))
    planned = best_journey(feed.trips, o, d, sec(dep), feed.line, first_trip=trip)
    dis = feed.disrupted(trip, kind, minutes or 0, o)
    exp = {"trip_id": trip, "line": feed.line[trip],
           "planned_od_arrival": hhmm(planned[0]) if planned else None,
           "planned_legs": [x[0] for x in planned[1]] if planned else []}
    # B: re-plan from the origin at the planned departure on the disrupted timetable
    b = best_journey(dis, o, d, sec(dep), feed.line)
    exp["B_od_arrival"] = hhmm(b[0]) if b else None
    # A: follow the plan; after the break, next trains of the planned lines
    a_arr = None
    if planned:
        lines = {feed.line[x[0]] for x in planned[1]}
        legs = planned[1]
        c = dis.get(trip)
        st_idx = {x[1]: k for k, x in enumerate(c)} if c else {}
        if c and legs[0][2] in st_idx and st_idx[o] < len(c) - 1:          # still runs to the first alight
            a1 = c[st_idx[legs[0][2]]][2]
            if len(legs) == 1:
                a_arr = a1
            else:
                t2 = legs[1][0]
                dep2 = next(x[3] for x in dis[t2] if x[1] == legs[0][2])
                if dep2 >= a1 + MCT:
                    a_arr = legs[1][4]
                else:
                    r = best_journey(dis, legs[0][2], d, a1 + MCT, feed.line, only_lines={feed.line[t2]})
                    a_arr = r[0] if r else None
        else:
            r = best_journey(dis, o, d, sec(dep), feed.line, only_lines=lines)
            a_arr = r[0] if r else None
        exp["A_od_arrival"] = hhmm(a_arr)
        # C: the OD group's own connection held, if a delay breaks it by <= 5 min
        exp["C_od_hold_min"] = exp["C_od_arrival_if_held"] = None
        if kind == "delay" and len(legs) == 2:
            a1 = dis[trip][[x[1] for x in dis[trip]].index(legs[0][2])][2]
            need = a1 + MCT - legs[1][3]
            if 0 < need <= MAX_HOLD:
                h = math.ceil(need / 60)
                exp["C_od_hold_min"], exp["C_od_arrival_if_held"] = h, hhmm(legs[1][4] + h * 60)
    else:
        exp["A_od_arrival"] = None
    return {"id": sid, "description": desc, "kind": "baseline",
            "request": {"service_date": D.isoformat(), "origin_station_id": o, "destination_station_id": d,
                        "departure_time": dep[:5], "disruption_kind": kind, "delay_min": minutes},
            "expected": exp}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", default=ROOT / "data" / "raw" / "gtfs" / "latest.zip", type=Path)
    feed = Feed(ap.parse_args().zip, D)
    sc = [
        scenario(feed, "G01", "RE60 from Peine 07:23 delayed 30 min, passengers to Wolfsburg (misses RE50)",
                 PEINE, WOLFSBURG, "07:23:00", "delay", 30),
        scenario(feed, "G02", "RE60 from Peine 07:23 delayed 5 min: 2 min slack < 3 min MCT, 1 min hold",
                 PEINE, WOLFSBURG, "07:23:00", "delay", 5),
        scenario(feed, "G03", "RE60 from Peine 07:23 cancelled, passengers to Wolfsburg",
                 PEINE, WOLFSBURG, "07:23:00", "cancellation"),
        scenario(feed, "G04", "RE70 from Peine 07:38 delayed 2 min: missed RE30 connection at Lehrte",
                 PEINE, WOLFSBURG, "07:38:00", "delay", 2),
    ]
    # G05: last departure from Peine that still reaches Wolfsburg today, cancelled -> no feasible route
    last = None
    for t, c in feed.trips.items():
        for x in c[:-1]:
            if x[1] == PEINE and x[4] and best_journey(feed.trips, PEINE, WOLFSBURG, x[3], feed.line, first_trip=t):
                if last is None or x[3] > last[1]:
                    last = (t, x[3])
    sc.append(scenario(feed, "G05", "last Peine departure that reaches Wolfsburg today is cancelled",
                       PEINE, WOLFSBURG, hhmm(last[1]), "cancellation"))
    # G06: after-midnight (>= 24:00) direct train between two pilot stations, delayed 10 min
    pilots = [HANNOVER, LEHRTE, PEINE, BRAUNSCHWEIG, WOLFSBURG]
    night = sorted((x[3], t, x[1], y[1]) for t, c in feed.trips.items() for i, x in enumerate(c[:-1])
                   if x[3] >= 86400 and x[1] in pilots and x[4]
                   for y in c[i + 1:] if y[1] in pilots and y[5])
    _, t, o, d = night[0]
    sc.append(scenario(feed, "G06", "overnight train (GTFS time >= 24:00) delayed 10 min", o, d,
                       hhmm(night[0][0]), "delay", 10))
    sc += [
        {"id": "G07", "description": "service date outside the snapshot validity", "kind": "baseline",
         "request": {"service_date": "2027-03-01", "origin_station_id": PEINE, "destination_station_id": WOLFSBURG,
                     "departure_time": "07:23", "disruption_kind": "delay", "delay_min": 30},
         "expected": {"final_status": "INVALID_INPUT"}},
        {"id": "G08", "description": "train not identified (no departure time): ask for clarification",
         "kind": "baseline",
         "request": {"service_date": D.isoformat(), "origin_station_id": HANNOVER,
                     "destination_station_id": WOLFSBURG, "departure_time": None, "disruption_kind": "delay",
                     "delay_min": 10},
         "expected": {"final_status": "NEEDS_CLARIFICATION"}},
        {"id": "G09", "description": "natural-language request with an ambiguous train ('a train from Hannover')",
         "kind": "agent", "prompt": "A train from Hannover is delayed by 10 minutes. Help passengers to Wolfsburg.",
         "expected": {"final_status": "NEEDS_CLARIFICATION"}},
        {"id": "G10", "description": "Groq API keeps failing (simulated 503)", "kind": "agent_mock",
         "expected": {"final_status": "ERROR", "llm_retries": 3}},
        {"id": "G11", "description": "LLM sends invalid tool arguments", "kind": "agent_mock",
         "expected": {"tool_status": "INVALID_INPUT"}},
        {"id": "G12", "description": "execution limit reached", "kind": "agent_mock",
         "expected": {"final_status": "LIMIT_REACHED"}},
    ]
    for s in sc[:6]:
        e = s["expected"]
        e["final_status"] = "RECOMMENDED" if (e["B_od_arrival"] or e["A_od_arrival"]) else "ESCALATED_HUMAN_REVIEW"
    doc = {"version": "1.0.0", "service_date": D.isoformat(), "min_transfer_min": MCT // 60,
           "max_hold_min": MAX_HOLD // 60,
           "provenance": {"generator": "scripts/eval/derive_golden_expectations.py (stdlib only, no railmind import)",
                          "source_zip_sha256": feed.sha,
                          "method": "brute-force <=1 transfer; A/B/C rules in the generator docstring",
                          "data_class": "expected values are DERIVED from the real timetable; disruptions are "
                                        "SIMULATED scenario inputs"},
           "scenarios": sc}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps([{s["id"]: s["expected"]} for s in sc], indent=1))


if __name__ == "__main__":
    main()
