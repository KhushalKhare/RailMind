"""RailMind Phase 1 - read-only GTFS static feed audit.

Usage:  python -I gtfs_audit.py <extracted_gtfs_dir> <output_dir>

Reads the extracted GTFS text files, never modifies them, and writes
JSON/CSV evidence files into <output_dir>. Not application logic.
"""
import json
import os
import sys
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

SRC, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)
R = {}  # result accumulator


def load(name):
    p = os.path.join(SRC, name + ".txt")
    if not os.path.exists(p):
        return None
    return pd.read_csv(p, dtype=str, keep_default_na=False, na_values=[], encoding="utf-8")


FILES = ["agency", "attributions", "feed_info", "stops", "routes", "trips",
         "stop_times", "calendar", "calendar_dates"]
OPTIONAL_ABSENT = ["transfers", "shapes", "frequencies", "pathways", "levels",
                   "fare_attributes", "fare_rules", "translations", "booking_rules"]
D = {f: load(f) for f in FILES}
R["absent_files"] = [f for f in OPTIONAL_ABSENT if os.path.exists(os.path.join(SRC, f + ".txt")) is False]

PK = {
    "agency": ["agency_id"], "attributions": ["attribution_id"], "stops": ["stop_id"],
    "routes": ["route_id"], "trips": ["trip_id"], "stop_times": ["trip_id", "stop_sequence"],
    "calendar": ["service_id"], "calendar_dates": ["service_id", "date"],
}


def infer_type(s):
    v = s[s != ""]
    if v.empty:
        return "empty"
    if v.str.fullmatch(r"-?\d+").all():
        return "integer"
    if v.str.fullmatch(r"-?\d+(\.\d+)?").all():
        return "decimal"
    if v.str.fullmatch(r"\d{1,3}:\d{2}:\d{2}").all():
        return "gtfs_time (HH:MM:SS)"
    return "string"


# ---------------------------------------------------------------- 1. profile
profile = {}
for f, df in D.items():
    p = os.path.join(SRC, f + ".txt")
    cols = {}
    for c in df.columns:
        cols[c] = {
            "inferred_type": infer_type(df[c]),
            "empty": int((df[c] == "").sum()),
            "empty_pct": round(100 * (df[c] == "").mean(), 2) if len(df) else 0,
            "distinct": int(df[c].nunique()),
        }
    dup = None
    if f in PK:
        dup = int(df.duplicated(PK[f]).sum())
    profile[f] = {
        "bytes": os.path.getsize(p), "rows": len(df), "columns": cols,
        "primary_key": PK.get(f), "duplicate_pk_rows": dup,
        "fully_duplicated_rows": int(df.duplicated().sum()),
        "sample": df.head(3).to_dict("records"),
    }
R["profile"] = profile

ag, st, ro, tr, stt, ca, cd = (D[k] for k in
                               ["agency", "stops", "routes", "trips", "stop_times", "calendar", "calendar_dates"])

# value distributions
R["route_type_counts"] = ro["route_type"].value_counts().to_dict()
R["location_type_counts"] = st["location_type"].replace("", "<empty>").value_counts().to_dict()
R["pickup_type_counts"] = stt["pickup_type"].replace("", "<empty>").value_counts().to_dict()
R["drop_off_type_counts"] = stt["drop_off_type"].replace("", "<empty>").value_counts().to_dict()
R["exception_type_counts"] = cd["exception_type"].value_counts().to_dict()
R["agency_names_top"] = ag.merge(ro, on="agency_id").groupby("agency_name").size() \
    .sort_values(ascending=False).head(25).to_dict()

# ---------------------------------------------------------------- 2. FK checks
def fk(child, ccol, parent, pcol, label, ignore_empty=False):
    vals = child[ccol]
    if ignore_empty:
        vals = vals[vals != ""]
    bad = ~vals.isin(set(parent[pcol]))
    return {"check": label, "child_rows_checked": int(len(vals)), "violations": int(bad.sum()),
            "example_bad_values": vals[bad].unique()[:5].tolist()}


service_ids = pd.concat([ca["service_id"], cd["service_id"]]).unique()
svc = pd.DataFrame({"service_id": service_ids})
fks = [
    fk(ro, "agency_id", ag, "agency_id", "routes.agency_id -> agency.agency_id"),
    fk(tr, "route_id", ro, "route_id", "trips.route_id -> routes.route_id"),
    fk(tr, "service_id", svc, "service_id", "trips.service_id -> calendar ∪ calendar_dates"),
    fk(stt, "trip_id", tr, "trip_id", "stop_times.trip_id -> trips.trip_id"),
    fk(stt, "stop_id", st, "stop_id", "stop_times.stop_id -> stops.stop_id"),
    fk(st, "parent_station", st, "stop_id", "stops.parent_station -> stops.stop_id", ignore_empty=True),
    fk(cd, "service_id", tr, "service_id", "calendar_dates.service_id used by trips (reverse)"),
    fk(ca, "service_id", tr, "service_id", "calendar.service_id used by trips (reverse)"),
]
R["fk_checks"] = fks
# orphans / reverse coverage
R["orphans"] = {
    "trips_without_stop_times": int((~tr["trip_id"].isin(set(stt["trip_id"]))).sum()),
    "routes_without_trips": int((~ro["route_id"].isin(set(tr["route_id"]))).sum()),
    "agencies_without_routes": int((~ag["agency_id"].isin(set(ro["agency_id"]))).sum()),
    "stops_never_served_excluding_parents": int(((~st["stop_id"].isin(set(stt["stop_id"]))) &
                                                  (st["location_type"] != "1")).sum()),
    "calendar_service_ids_unused_by_trips": int((~ca["service_id"].isin(set(tr["service_id"]))).sum()),
}
# parent station semantic checks
par = st[st["parent_station"] != ""]
parent_rows = st.set_index("stop_id").loc[par["parent_station"].unique()]
R["parent_checks"] = {
    "child_stops": len(par),
    "distinct_parents": int(par["parent_station"].nunique()),
    "parents_location_type_values": parent_rows["location_type"].replace("", "<empty>").value_counts().to_dict(),
    "parents_that_themselves_have_parent": int((parent_rows["parent_station"] != "").sum()),
    "stop_times_referencing_location_type_1": int(stt["stop_id"].isin(set(st.loc[st.location_type == "1", "stop_id"])).sum()),
    "stops_without_parent_and_not_station": int(((st.parent_station == "") & (st.location_type != "1")).sum()),
}
lat = st["stop_lat"].astype(float); lon = st["stop_lon"].astype(float)
R["coord_checks"] = {
    "lat_range": [float(lat.min()), float(lat.max())], "lon_range": [float(lon.min()), float(lon.max())],
    "zero_or_missing": int(((lat == 0) | (lon == 0)).sum()),
    "outside_bbox_44_58N_2_20E": int(((lat < 44) | (lat > 58) | (lon < 2) | (lon > 20)).sum()),
}

# ---------------------------------------------------------------- 3. stop_times checks
def to_sec(s):
    p = s.str.split(":", expand=True).astype(int)
    return p[0] * 3600 + p[1] * 60 + p[2]


stt["seq"] = stt["stop_sequence"].astype(int)
stt["arr"] = to_sec(stt["arrival_time"])
stt["dep"] = to_sec(stt["departure_time"])
stt.sort_values(["trip_id", "seq"], inplace=True)
g = stt.groupby("trip_id", sort=False)
first_seq = g["seq"].transform("min")
prev_dep = g["dep"].shift()
n_stops = g.size()
seq_span = g["seq"].agg(lambda s: s.max() - s.min() + 1)
R["stop_times_checks"] = {
    "rows": len(stt),
    "missing_arrival_time": int((D["stop_times"]["arrival_time"] == "").sum()) if False else int((stt["arrival_time"] == "").sum()),
    "arrival_after_departure_same_stop": int((stt["arr"] > stt["dep"]).sum()),
    "dwell_gt_30min": int(((stt["dep"] - stt["arr"]) > 1800).sum()),
    "non_monotonic_time_vs_previous_stop": int((stt["arr"] < prev_dep).sum()),
    "zero_travel_time_between_consecutive_stops": int((stt["arr"] == prev_dep).sum()),
    "trips_with_lt_2_stops": int((n_stops < 2).sum()),
    "trips_first_sequence_not_0": int((g["seq"].min() != 0).sum()),
    "trips_with_gaps_in_sequence": int((seq_span != n_stops).sum()),
    "times_ge_24h_rows": int(((stt["arr"] >= 86400) | (stt["dep"] >= 86400)).sum()),
    "trips_with_times_ge_24h": int(stt.loc[(stt["dep"] >= 86400) | (stt["arr"] >= 86400), "trip_id"].nunique()),
    "max_time": "%02d:%02d:%02d" % (stt["dep"].max() // 3600, stt["dep"].max() % 3600 // 60, stt["dep"].max() % 60),
    "trips_starting_ge_24h": int((g["dep"].min() >= 86400).sum()),
    "stops_per_trip": {"min": int(n_stops.min()), "median": float(n_stops.median()), "max": int(n_stops.max())},
    "same_stop_consecutive_in_trip": int((stt["stop_id"] == g["stop_id"].shift()).sum()),
    "first_stop_dropoff_allowed": int(((stt["seq"] == first_seq) & (stt["drop_off_type"] != "1")).sum()),
}
last_seq = g["seq"].transform("max")
R["stop_times_checks"]["last_stop_pickup_allowed"] = int(((stt["seq"] == last_seq) & (stt["pickup_type"] != "1")).sum())
R["stop_times_checks"]["intermediate_rows_with_pickup_or_dropoff_restriction"] = int(
    ((stt["seq"] != first_seq) & (stt["seq"] != last_seq) &
     ((stt["pickup_type"].isin(["1", "2", "3"])) | (stt["drop_off_type"].isin(["1", "2", "3"])))).sum())
over24 = stt[stt["dep"] >= 86400].head(5)[["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"]]
R["sample_over_24h_rows"] = over24.to_dict("records")

# ---------------------------------------------------------------- 4. service validity
def d(s):
    return datetime.strptime(s, "%Y%m%d").date()


R["calendar_range"] = {"min_start": ca["start_date"].min(), "max_end": ca["end_date"].max(),
                       "start_dates_distinct": ca["start_date"].nunique(), "end_dates_distinct": ca["end_date"].nunique()}
R["calendar_dates_range"] = {"min": cd["date"].min(), "max": cd["date"].max()}
R["calendar_all_weekday_flags_zero"] = int((ca[["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]] == "0").all(axis=1).sum())
R["calendar_start_after_end"] = int((ca["start_date"] > ca["end_date"]).sum())

days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
lo = min(d(ca["start_date"].min()), d(cd["date"].min()))
hi = max(d(ca["end_date"].max()), d(cd["date"].max()))
active = {}  # date -> set(service_id)
cur = lo
while cur <= hi:
    ds = cur.strftime("%Y%m%d")
    m = (ca["start_date"] <= ds) & (ca["end_date"] >= ds) & (ca[days[cur.weekday()]] == "1")
    s = set(ca.loc[m, "service_id"])
    ex = cd[cd["date"] == ds]
    s |= set(ex.loc[ex.exception_type == "1", "service_id"])
    s -= set(ex.loc[ex.exception_type == "2", "service_id"])
    active[ds] = s
    cur += timedelta(days=1)
trips_per_service = tr.groupby("service_id").size()
trips_per_day = {ds: int(trips_per_service.reindex(list(s)).fillna(0).sum()) for ds, s in active.items()}
R["trips_per_service_day"] = trips_per_day
R["active_trip_ids_never_running"] = int((~tr["service_id"].isin(set().union(*active.values()))).sum())

# ---------------------------------------------------------------- 5. regional stations
TARGETS = ["Hannover Hbf", "Lehrte", "Peine", "Braunschweig Hbf", "Wolfsburg Hbf"]
st_idx = st.set_index("stop_id")
regional = {}
candidates = {}
for t in TARGETS:
    key = t.split()[0]
    candidates[t] = st[st["stop_name"].str.contains(key, case=False, regex=False)] \
        .groupby("stop_name").size().to_dict()
    exact = st[st["stop_name"] == t]
    parents = exact.loc[exact.location_type == "1", "stop_id"].tolist()
    parents += [p for p in exact["parent_station"].unique() if p and p not in parents]
    children = st[st["parent_station"].isin(parents)]
    members = set(children["stop_id"]) | set(parents) | set(exact["stop_id"])
    served = stt[stt["stop_id"].isin(members)]
    use = served.groupby("stop_id").size()
    regional[t] = {
        "parent_station_ids": parents,
        "parents": st[st.stop_id.isin(parents)].to_dict("records"),
        "children": children.assign(stop_times_rows=children["stop_id"].map(use).fillna(0).astype(int)).to_dict("records"),
        "stop_ids_all": sorted(members),
        "stop_times_rows": int(len(served)),
        "distinct_trips": int(served["trip_id"].nunique()),
    }
R["name_candidates"] = candidates
R["regional_stations"] = regional

station_of = {}
for t, v in regional.items():
    for sid in v["stop_ids_all"]:
        station_of[sid] = t
stt["station"] = stt["stop_id"].map(station_of)
reg = stt[stt["station"].notna()]
reg_trips = reg["trip_id"].unique()
trinfo = tr.merge(ro, on="route_id", how="left").merge(ag[["agency_id", "agency_name"]], on="agency_id", how="left")
trinfo["line"] = trinfo["route_short_name"]
R["regional_trip_count"] = int(len(reg_trips))
svc_tbl = trinfo[trinfo.trip_id.isin(reg_trips)].merge(
    reg[["trip_id", "station"]].drop_duplicates(), on="trip_id")
R["regional_lines_by_station"] = {
    t: svc_tbl[svc_tbl.station == t].groupby(["route_short_name", "agency_name", "route_type"]).size()
          .reset_index(name="trips").sort_values("trips", ascending=False).to_dict("records")
    for t in TARGETS}

# ---------------------------------------------------------------- 6. direct OD pairs on a reference day
def pick_ref_day():
    # first Tuesday-Thursday that is not 24 Dec - 6 Jan, inside the window
    for ds in sorted(trips_per_day):
        dd = d(ds)
        if dd.weekday() in (1, 2, 3) and not ((dd.month == 12 and dd.day >= 24) or (dd.month == 1 and dd.day <= 6)):
            return ds
    return max(trips_per_day, key=trips_per_day.get)


REF = pick_ref_day()
R["reference_day"] = REF
run_trips = set(tr.loc[tr.service_id.isin(active[REF]), "trip_id"])
regr = reg[reg.trip_id.isin(run_trips)].copy()
pairs = []
od_examples = {}
for tid, grp in regr.groupby("trip_id"):
    rows = grp.sort_values("seq").to_dict("records")
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if a["station"] == b["station"]:
                continue
            ok = a["pickup_type"] != "1" and b["drop_off_type"] != "1"
            pairs.append((a["station"], b["station"], tid, a["dep"], b["arr"], ok, a["stop_id"], b["stop_id"]))
P = pd.DataFrame(pairs, columns=["from", "to", "trip_id", "dep", "arr", "boardable", "from_stop", "to_stop"])
P = P.merge(trinfo[["trip_id", "route_short_name", "agency_name", "route_type"]], on="trip_id")
od = P[P.boardable].groupby(["from", "to"]).agg(
    direct_trips=("trip_id", "nunique"),
    first_dep=("dep", "min"), last_dep=("dep", "max"),
    min_runtime_min=("arr", lambda s: None), lines=("route_short_name", lambda s: sorted(s.unique().tolist())))
P["rt"] = (P.arr - P.dep) / 60
rt = P[P.boardable].groupby(["from", "to"])["rt"].agg(["min", "median", "max"])
od = od.drop(columns=["min_runtime_min"]).join(rt).reset_index()
fmt = lambda x: "%02d:%02d" % (x // 3600, x % 3600 // 60)
od["first_dep"] = od["first_dep"].map(fmt); od["last_dep"] = od["last_dep"].map(fmt)
R["direct_od_matrix_refday"] = od.to_dict("records")
R["non_boardable_pairs_refday"] = int((~P.boardable).sum())

# ---------------------------------------------------------------- 7. full sequence samples
def trip_sequence(tid):
    s = stt[stt.trip_id == tid].sort_values("seq")
    s = s.merge(st[["stop_id", "stop_name", "parent_station"]], on="stop_id", how="left")
    return s[["stop_sequence", "stop_id", "stop_name", "parent_station", "arrival_time", "departure_time",
              "pickup_type", "drop_off_type"]].to_dict("records")


samples = {}
for (a, b) in [("Hannover Hbf", "Braunschweig Hbf"), ("Hannover Hbf", "Wolfsburg Hbf"),
               ("Braunschweig Hbf", "Hannover Hbf"), ("Peine", "Hannover Hbf")]:
    sub = P[(P["from"] == a) & (P["to"] == b) & P.boardable].sort_values("dep")
    sub = sub[sub.dep >= 7 * 3600]
    if len(sub):
        # pick one per distinct line for diversity (max 2)
        for _, r in sub.drop_duplicates("route_short_name").head(2).iterrows():
            info = trinfo[trinfo.trip_id == r.trip_id].iloc[0]
            samples["%s -> %s | trip %s" % (a, b, r.trip_id)] = {
                "route_short_name": info.route_short_name, "agency": info.agency_name,
                "route_type": info.route_type, "service_id": info.service_id,
                "stops": trip_sequence(r.trip_id)}
R["sample_trip_sequences"] = samples

# ---------------------------------------------------------------- 8. one-transfer connections (ref day)
# ASSUMED minimum transfer time; GTFS feed provides none (no transfers.txt).
MIN_TRANSFER = 5 * 60
legs = P[P.boardable][["from", "to", "trip_id", "dep", "arr", "route_short_name"]]
conns = []
for (a, c) in [("Peine", "Wolfsburg Hbf"), ("Wolfsburg Hbf", "Peine"), ("Lehrte", "Braunschweig Hbf"),
               ("Hannover Hbf", "Wolfsburg Hbf"), ("Peine", "Lehrte")]:
    l1 = legs[legs["from"] == a]
    l2 = legs[legs["to"] == c]
    j = l1.merge(l2, left_on="to", right_on="from", suffixes=("_1", "_2"))
    j = j[(j["to_1"] != c) & (j["from_2"] != a) & (j.trip_id_1 != j.trip_id_2) &
          (j.dep_2 - j.arr_1 >= MIN_TRANSFER) & (j.dep_2 - j.arr_1 <= 60 * 60)]
    j = j.sort_values(["dep_1", "arr_2"]).drop_duplicates(["trip_id_1"], keep="first")
    # keep earliest-arrival per first leg, drop dominated
    j["transfer_min"] = (j.dep_2 - j.arr_1) / 60
    j["total_min"] = (j.arr_2 - j.dep_1) / 60
    direct = legs[(legs["from"] == a) & (legs["to"] == c)]
    conns.append({
        "od": "%s -> %s" % (a, c), "direct_trips": int(direct.trip_id.nunique()),
        "one_transfer_options_found": int(len(j)),
        "transfer_stations": j["to_1"].value_counts().to_dict(),
        "examples": [{"dep": fmt(r.dep_1), "line1": r.route_short_name_1, "trip1": r.trip_id_1,
                      "via": r.to_1, "arr_via": fmt(r.arr_1), "dep_via": fmt(r.dep_2),
                      "line2": r.route_short_name_2, "trip2": r.trip_id_2, "arr": fmt(r.arr_2),
                      "transfer_min": r.transfer_min, "total_min": r.total_min}
                     for r in j[(j.dep_1 >= 7 * 3600)].head(4).itertuples()]})
R["one_transfer_connections_refday"] = conns
R["assumed_min_transfer_seconds"] = MIN_TRANSFER

# ---------------------------------------------------------------- 9. regional subset data quality
reg_all = stt[stt.trip_id.isin(reg_trips)]
R["regional_subset"] = {
    "trips": int(len(reg_trips)), "stop_time_rows": int(len(reg_all)),
    "distinct_stops_touched": int(reg_all.stop_id.nunique()),
    "routes": int(trinfo[trinfo.trip_id.isin(reg_trips)].route_id.nunique()),
    "trips_with_times_ge_24h": int(reg_all.loc[reg_all.dep >= 86400, "trip_id"].nunique()),
    "pickup_type_counts": reg_all.pickup_type.replace("", "<empty>").value_counts().to_dict(),
    "drop_off_type_counts": reg_all.drop_off_type.replace("", "<empty>").value_counts().to_dict(),
    "trips_running_refday": int(len(set(reg_trips) & run_trips)),
}
# trips per day touching region
reg_svc = tr[tr.trip_id.isin(reg_trips)].groupby("service_id").size()
R["regional_trips_per_day"] = {ds: int(reg_svc.reindex(list(s)).fillna(0).sum()) for ds, s in active.items()}

with open(os.path.join(OUT, "audit_results.json"), "w", encoding="utf-8") as fh:
    json.dump(R, fh, ensure_ascii=False, indent=1, default=lambda o: o.item() if hasattr(o, "item") else str(o))
od.to_csv(os.path.join(OUT, "direct_od_matrix_refday.csv"), index=False)
print("OK", REF)
