"""Golden dataset: deterministic baseline vs the independent oracle (scripts/eval/derive_golden_expectations.py).

Runs against the main database's active dataset, read-only, and only if it is the exact snapshot the
oracle used (SHA-256 match); otherwise the test is skipped with that reason.
"""
import datetime as dt
import json

import psycopg
import pytest

from railmind.baseline import BaselineRequest, run_baseline
from railmind.config import PROJECT_ROOT, load_settings
from railmind.recommendation import rank_strategies
from railmind.tools.context import PILOT_STATIONS

pytestmark = pytest.mark.golden
GOLDEN = json.loads((PROJECT_ROOT / "tests" / "golden" / "scenarios.json").read_text(encoding="utf-8"))
BASELINE = [s for s in GOLDEN["scenarios"] if s["kind"] == "baseline"]
NAMES = {"23r3": "Hannover Hbf", "csdf": "Lehrte", "e3z": "Peine", "4wxw": "Braunschweig Hbf",
         "bui6": "Wolfsburg Hbf"}


@pytest.fixture(scope="module")
def url():
    url = load_settings().database_url
    try:
        with psycopg.connect(url, connect_timeout=5) as conn:
            sha = conn.execute("SELECT v.sha256 FROM railmind.active_dataset a JOIN railmind.dataset_version v "
                               "USING (dataset_id)").fetchone()
    except psycopg.Error as exc:
        pytest.skip(f"main database not reachable: {exc}")
    if not sha or sha[0] != GOLDEN["provenance"]["source_zip_sha256"]:
        pytest.skip("active dataset is not the snapshot the golden expectations were derived from")
    return url


def hh(t):
    return None if t is None else t[:8]


@pytest.mark.parametrize("sc", BASELINE, ids=[s["id"] for s in BASELINE])
def test_baseline_matches_oracle(url, sc):
    assert set(NAMES) == set(PILOT_STATIONS)
    rq, exp = sc["request"], sc["expected"]
    ans = run_baseline(url, BaselineRequest(
        service_date=dt.date.fromisoformat(rq["service_date"]), origin=NAMES[rq["origin_station_id"]],
        destination=NAMES[rq["destination_station_id"]], departure_time=rq["departure_time"],
        disruption_kind=rq["disruption_kind"], delay_min=rq["delay_min"]), min_transfer_min=GOLDEN["min_transfer_min"])
    assert ans["final_status"] == exp["final_status"], ans.get("message")
    if "trip_id" not in exp:
        return
    assert ans["disruption"]["trip_id"] == exp["trip_id"]
    st = ans["strategies"]
    od = lambda s: (st[s].get("od_group") or {}).get("actual_arrival") if st[s].get("applicable") else None
    assert od("A") == hh(exp["A_od_arrival"]), "strategy A"
    assert od("B") == hh(exp["B_od_arrival"]), "strategy B (re-routing earliest arrival)"
    assert st["A"]["od_group"]["planned_arrival"] == exp["planned_od_arrival"]
    if exp["C_od_arrival_if_held"]:
        assert od("C") == exp["C_od_arrival_if_held"]
        held = {h["trip_id"]: h["minutes"] for h in st["C"]["holds"]}
        assert held[exp["planned_legs"][1]] == exp["C_od_hold_min"]
        assert max(h["minutes"] for h in st["C"]["holds"]) <= GOLDEN["max_hold_min"]
    if rq["disruption_kind"] == "cancellation":
        assert st["C"]["applicable"] is False

    if exp["final_status"] == "RECOMMENDED":
        rec = ans["recommendation"]
        assert rec["verification"]["verdict"] == "PASS"
        assert rec["journey"]["arrival"] == od(rec["strategy"])
        ranked = rank_strategies({"strategies": st})
        assert rec["strategy"] == next(a["strategy"] for a in ans["verification_attempts"] if a["verdict"] == "PASS")
        assert ans["verification_attempts"][0]["strategy"] == ranked[0]
    else:
        assert "recommendation" not in ans
        assert ans["alternatives"] == []


def test_golden_file_is_versioned_and_sourced():
    assert GOLDEN["version"] and GOLDEN["provenance"]["source_zip_sha256"]
    assert len(GOLDEN["scenarios"]) >= 12
    assert len({s["id"] for s in GOLDEN["scenarios"]}) == len(GOLDEN["scenarios"])
