"""Build the test fixture: a real subset of the pinned GTFS snapshot.

Selects every trip that calls at Hannover Hbf, Lehrte, Peine, Braunschweig Hbf
or Wolfsburg Hbf (parent stations from docs/DATA_AUDIT.md section 6.1), with all of
their stop_times, the stops and parent stations they use, and their routes,
agencies and service calendars. Rows are copied verbatim; nothing is invented.

Usage: python scripts/fixtures/build_corridor_fixture.py <gtfs.zip> <output_dir>
"""
from __future__ import annotations

import csv
import hashlib
import io
import sys
import zipfile
from pathlib import Path

PARENTS = {"23r3": "Hannover Hbf", "csdf": "Lehrte", "e3z": "Peine",
           "4wxw": "Braunschweig Hbf", "bui6": "Wolfsburg Hbf"}


def read(zf: zipfile.ZipFile, name: str) -> tuple[list[str], list[list[str]]]:
    with zf.open(name) as fh:
        rows = list(csv.reader(io.TextIOWrapper(fh, encoding="utf-8", newline="")))
    return rows[0], rows[1:]


def write(out: Path, name: str, header: list[str], rows: list[list[str]]) -> None:
    with open(out / name, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def main(src: Path, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src) as zf:
        t = {n: read(zf, n) for n in zf.namelist()}

    def col(name: str, c: str) -> int:
        return t[name][0].index(c)

    sh, srows = t["stops.txt"]
    child_ids = {r[col("stops.txt", "stop_id")] for r in srows
                 if r[col("stops.txt", "parent_station")] in PARENTS}
    sth, strows = t["stop_times.txt"]
    trip_ids = {r[col("stop_times.txt", "trip_id")] for r in strows
                if r[col("stop_times.txt", "stop_id")] in child_ids}
    st_sel = [r for r in strows if r[col("stop_times.txt", "trip_id")] in trip_ids]
    used_stops = {r[col("stop_times.txt", "stop_id")] for r in st_sel}
    parents = {r[col("stops.txt", "parent_station")] for r in srows
               if r[col("stops.txt", "stop_id")] in used_stops} - {""}
    stops_sel = [r for r in srows if r[col("stops.txt", "stop_id")] in used_stops | parents]

    th, trows = t["trips.txt"]
    trips_sel = [r for r in trows if r[col("trips.txt", "trip_id")] in trip_ids]
    route_ids = {r[col("trips.txt", "route_id")] for r in trips_sel}
    service_ids = {r[col("trips.txt", "service_id")] for r in trips_sel}
    rh, rrows = t["routes.txt"]
    routes_sel = [r for r in rrows if r[col("routes.txt", "route_id")] in route_ids]
    agency_ids = {r[col("routes.txt", "agency_id")] for r in routes_sel}
    ah, arows = t["agency.txt"]

    selected = {
        "agency.txt": [r for r in arows if r[col("agency.txt", "agency_id")] in agency_ids],
        "stops.txt": stops_sel,
        "routes.txt": routes_sel,
        "trips.txt": trips_sel,
        "stop_times.txt": st_sel,
        "calendar.txt": [r for r in t["calendar.txt"][1] if r[col("calendar.txt", "service_id")] in service_ids],
        "calendar_dates.txt": [r for r in t["calendar_dates.txt"][1]
                               if r[col("calendar_dates.txt", "service_id")] in service_ids],
        "feed_info.txt": t["feed_info.txt"][1],
        "attributions.txt": t["attributions.txt"][1],
    }
    for name, rows in selected.items():
        write(out, name, t[name][0], rows)

    src_sha = hashlib.sha256(src.read_bytes()).hexdigest()
    counts = "\n".join(f"| {n} | {len(r):,} |" for n, r in selected.items())
    (out / "PROVENANCE.md").write_text(
        "# Test fixture provenance\n\n"
        "Real subset of the pinned GTFS snapshot. Rows are copied verbatim; nothing is invented.\n\n"
        f"- Source: `data/raw/gtfs/{src.name}`\n"
        f"- Source SHA-256: `{src_sha}`\n"
        "- Generator: `scripts/fixtures/build_corridor_fixture.py`\n"
        f"- Selection: all trips calling at a child stop of parent stations {sorted(PARENTS)} "
        f"({', '.join(PARENTS.values())}), plus their stop_times, stops, parent stations, routes, "
        "agencies, calendar and calendar_dates rows; feed_info and attributions copied whole.\n\n"
        "| file | rows |\n|---|---:|\n" + counts + "\n",
        encoding="utf-8",
    )
    print(f"trips={len(trips_sel)} stop_times={len(st_sel)} stops={len(stops_sel)} "
          f"routes={len(routes_sel)} agencies={len(selected['agency.txt'])}")


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
