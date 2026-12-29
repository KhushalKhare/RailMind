"""Pydantic contracts, arithmetic helpers and the DES executor (no database)."""
import datetime as dt

import pytest
from pydantic import ValidationError

from railmind.tools.base import parse_hhmm, tool
from railmind.tools.contracts import (CheckResult, Disruption, SyntheticDemand, ToolResult,
                                      VerificationReport, gtfs_time)
from railmind.tools.passengers import passenger_delay
from railmind.tools.simulation import ExecutionError, execute
from railmind.tools.timetable import Call, Timetable, TripRun


def test_disruption_validation():
    assert Disruption(kind="delay", trip_id="x", delay_min=5).data_class == "simulated"
    with pytest.raises(ValidationError):
        Disruption(kind="delay", trip_id="x")
    with pytest.raises(ValidationError):
        Disruption(kind="cancellation", trip_id="x", delay_min=5)
    with pytest.raises(ValidationError):
        Disruption(kind="delay", trip_id="x", delay_min=0)


def test_synthetic_demand_defaults_are_labelled():
    d = SyntheticDemand()
    assert (d.per_transfer_group, d.onboard_held_train, d.requested_od_group, d.data_class) == \
        (20, 150, 50, "synthetic")


def test_verification_report_aggregation():
    p, f, u = (CheckResult(check="c", verdict=v) for v in ("PASS", "FAIL", "UNKNOWN"))
    assert VerificationReport.from_checks([p, p]).verdict == "PASS"
    assert VerificationReport.from_checks([p, u]).verdict == "UNKNOWN"
    assert VerificationReport.from_checks([u, f]).verdict == "FAIL"
    assert VerificationReport.from_checks([]).verdict == "UNKNOWN"


def test_time_helpers():
    assert parse_hhmm("07:23") == 26580 and parse_hhmm("25:10:30") == 90630
    with pytest.raises(ValueError):
        parse_hhmm("7.23")
    assert gtfs_time(90630) == "25:10:30" and gtfs_time(-600) == "-00:10:00"


def test_passenger_delay():
    assert passenger_delay(3600, 5400, 20) == {"delay_min": 30.0, "passenger_hours": 10.0,
                                               "stranded": False, "passengers": 20}
    assert passenger_delay(3600, None, 20)["stranded"] is True


def test_tool_decorator_never_turns_errors_into_data():
    @tool("t")
    def bad_input():
        raise ValueError("nope")

    @tool("t")
    def crash():
        raise RuntimeError("db down")

    r1, r2 = bad_input(), crash()
    assert (r1.status, r1.data) == ("INVALID_INPUT", None)
    assert (r2.status, r2.data) == ("ERROR", None) and "db down" in r2.message
    assert isinstance(r1, ToolResult) and r1.elapsed_ms >= 0


def _tt():
    D = dt.date(2027, 1, 7)
    c = lambda n, st, a, d: Call(n, st, st, st, a, d, True, True, True)
    runs = [TripRun("t1", D, "X", (c(1, "a", 1000, 1000), c(2, "b", 2000, 2000))),
            TripRun("t2", D, "Y", (c(1, "b", 2100, 2100), c(2, "c", 3000, 3000)))]
    return Timetable(1, D, {r.key: r for r in runs})


def test_des_executes_feasible_itinerary():
    t = _tt()
    out = execute(t, {"g": [("t1@2027-01-07", 0, 1), ("t2@2027-01-07", 0, 1)], "s": None}, 60)
    assert (out["g"].arr, out["g"].waited) == (3000, 100)
    assert out["s"].steps is None


def test_des_rejects_infeasible_itinerary():
    with pytest.raises(ExecutionError):        # 100 s slack < 180 s minimum transfer time
        execute(_tt(), {"g": [("t1@2027-01-07", 0, 1), ("t2@2027-01-07", 0, 1)]}, 180)
