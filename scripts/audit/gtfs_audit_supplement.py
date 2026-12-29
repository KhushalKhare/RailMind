"""RailMind Phase 1 - supplementary read-only checks.

Usage:  python -E gtfs_audit_supplement.py <extracted_gtfs_dir> <output_dir>
"""
import json
import os
import sys
from datetime import datetime, timedelta

import pandas as pd

SRC, OUT = sys.argv[1], sys.argv[2]
R = {}
L = lambda n: pd.read_csv(os.path.join(SRC, n + ".txt"), dtype=str, keep_default_na=False)
st, tr, stt, ro, ca, cd, ag = (L(n) for n in ["stops", "trips", "stop_times", "routes", "calendar", "calendar_dates", "agency"])

# encoding / BOM / line endings
enc = {}
for f in os.listdir(SRC):
    with open(os.path.join(SRC, f), "rb") as fh:
        b = fh.read(4096)
    enc[f] = {"utf8_bom": b.startswith(b"\xef\xbb\xbf"), "crlf": b"\r\n" in b}
    try:
        open(os.path.join(SRC, f), encoding="utf-8").read()
        enc[f]["valid_utf8"] = True
    except UnicodeDecodeError:
        enc[f]["valid_utf8"] = False
R["encoding"] = enc

# ID formats
R["id_formats"] = {
    c: {"len_min": int(df[c].str.len().min()), "len_max": int(df[c].str.len().max()),
        "pattern_alnum_lower": bool(df[c].str.fullmatch(r"[0-9a-z]+").all()), "examples": df[c].head(3).tolist()}
    for c, df in [("stop_id", st), ("trip_id", tr), ("route_id", ro), ("service_id", tr), ("agency_id", ag)]}

# calendar shape
ca["span_days"] = (pd.to_datetime(ca.end_date) - pd.to_datetime(ca.start_date)).dt.days + 1
R["calendar_span_days"] = ca["span_days"].describe().round(2).to_dict()
R["calendar_dates_only_services"] = int(len(set(cd.service_id) - set(ca.service_id)))

# time helpers
def sec(s):
    p = s.str.split(":", expand=True).astype(int)
    return p[0] * 3600 + p[1] * 60 + p[2]


stt["seq"] = stt.stop_sequence.astype(int)
stt["arr"] = sec(stt.arrival_time); stt["dep"] = sec(stt.departure_time)
stt.sort_values(["trip_id", "seq"], inplace=True)

# dwell > 30 min samples and consecutive same stop
long_dwell = stt[(stt.dep - stt.arr) > 1800].merge(st[["stop_id", "stop_name"]], on="stop_id")
R["long_dwell_samples"] = long_dwell.head(6)[["trip_id", "stop_name", "arrival_time", "departure_time"]].to_dict("records")
R["long_dwell_trips"] = int(long_dwell.trip_id.nunique())
same = stt[(stt.stop_id == stt.groupby("trip_id").stop_id.shift())]
R["same_stop_consecutive_samples"] = same.merge(st[["stop_id", "stop_name"]], on="stop_id")[
    ["trip_id", "stop_sequence", "stop_name", "arrival_time", "departure_time"]].to_dict("records")

# active days per service
days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
dates = pd.date_range("2026-12-26", "2027-01-25")
active = {}
for dt in dates:
    ds = dt.strftime("%Y%m%d")
    m = (ca.start_date <= ds) & (ca.end_date >= ds) & (ca[days[dt.weekday()]] == "1")
    s = set(ca.loc[m, "service_id"])
    ex = cd[cd.date == ds]
    s |= set(ex.loc[ex.exception_type == "1", "service_id"]); s -= set(ex.loc[ex.exception_type == "2", "service_id"])
    active[ds] = s
svc_days = {}
for ds, s in active.items():
    for x in s:
        svc_days.setdefault(x, set()).add(ds)
n_days = tr.service_id.map(lambda x: len(svc_days.get(x, ())))
R["active_days_per_trip"] = n_days.describe().round(2).to_dict()

# duplicate trip signatures: same parent-station sequence + same times, running on the same date
parent = st.set_index("stop_id").parent_station
stt["node"] = stt.stop_id.map(parent).where(lambda x: x != "", stt.stop_id)
sig = stt.groupby("trip_id").apply(lambda g: "|".join(g.node + "@" + g.departure_time))
tsig = tr.set_index("trip_id").assign(sig=sig)
dup_groups = tsig[tsig.duplicated("sig", keep=False)].reset_index()
overlap = 0; overlap_examples = []
for s_, grp in dup_groups.groupby("sig"):
    ids = grp.to_dict("records")
    for i in range(len(ids)):
        for j in range(i + 1, len(ids)):
            o = svc_days.get(ids[i]["service_id"], set()) & svc_days.get(ids[j]["service_id"], set())
            if o:
                overlap += 1
                if len(overlap_examples) < 5:
                    overlap_examples.append({"trip_a": ids[i]["trip_id"], "trip_b": ids[j]["trip_id"],
                                             "route_a": ids[i]["route_id"], "route_b": ids[j]["route_id"],
                                             "overlap_days": len(o)})
R["identical_signature_trips"] = int(len(dup_groups))
R["identical_signature_trip_pairs_running_same_day"] = overlap
R["identical_signature_examples"] = overlap_examples

# next-day duplicate check for >=24h trips: does a trip with the same signature minus 24h run on day+1?
def shift_sig(s):
    out = []
    for tok in s.split("|"):
        n, t = tok.split("@")
        h, m, x = t.split(":")
        out.append("%s@%02d:%s:%s" % (n, int(h) - 24, m, x))
    return "|".join(out)


late = tsig[stt.groupby("trip_id").dep.min().reindex(tsig.index) >= 86400]
sig_to_trips = tsig.reset_index().groupby("sig").trip_id.apply(list).to_dict()
late_dupes = 0
for tid, row in late.iterrows():
    cand = sig_to_trips.get(shift_sig(row.sig), [])
    for c in cand:
        sd = {(datetime.strptime(d, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")
              for d in svc_days.get(row.service_id, ())}
        if sd & svc_days.get(tsig.loc[c, "service_id"], set()):
            late_dupes += 1
            break
R["trips_starting_after_24h"] = int(len(late))
R["after_24h_trips_duplicated_as_next_day_early_trip"] = late_dupes

# child stop usage by line at the 5 target stations (direction-of-travel evidence)
targets = {"23r3": "Hannover Hbf", "csdf": "Lehrte", "e3z": "Peine", "4wxw": "Braunschweig Hbf", "bui6": "Wolfsburg Hbf"}
ch = st[st.parent_station.isin(targets)]
u = stt[stt.stop_id.isin(ch.stop_id)].merge(tr[["trip_id", "route_id"]], on="trip_id").merge(
    ro[["route_id", "route_short_name"]], on="route_id")
R["child_stop_line_usage"] = {
    targets[p]: {sid: u[u.stop_id == sid].route_short_name.value_counts().to_dict()
                 for sid in ch[ch.parent_station == p].stop_id}
    for p in targets}

# refday departures per station (2027-01-07)
run = set(tr[tr.service_id.isin(active["20270107"])].trip_id)
R["refday_trip_calls_per_station"] = {
    targets[p]: int(stt[stt.stop_id.isin(ch[ch.parent_station == p].stop_id) & stt.trip_id.isin(run)].shape[0])
    for p in targets}

with open(os.path.join(OUT, "audit_supplement.json"), "w", encoding="utf-8") as fh:
    json.dump(R, fh, ensure_ascii=False, indent=1, default=str)
sys.stdout.reconfigure(encoding="utf-8")
print(json.dumps(R, ensure_ascii=False, default=str)[:12000])
