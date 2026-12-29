"""Evaluation framework: evaluators on hand-made run records, golden v2 integrity, oracle independence, budget guard."""
import ast
import json
import sys

import pytest

from railmind.config import PROJECT_ROOT

sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "eval"))
import evaluators as E  # noqa: E402

V2 = PROJECT_ROOT / "tests" / "golden" / "v2"
SPLITS = {n: json.loads((V2 / f"{n}.json").read_text(encoding="utf-8")) for n in ("dev", "heldout")}
ALL = [s for d in SPLITS.values() for s in d["scenarios"]]

SC = {"id": "X", "category": "delay", "expected": {
    "status_v1": "RECOMMENDED", "status_v2": ["RECOMMENDED"],
    "disruption": {"kind": "delay", "trip_id": "107le", "from_station_id": "e3z", "delay_min": 30},
    "origin_station_id": "e3z", "destination_station_id": "bui6",
    "required_tools": ["define_disruption", "simulate_strategy", "submit_recommendation"], "forbidden_tools": [],
    "acceptable_strategies": ["B"],
    "strategies": {"A": {"od_arrival": "09:14:00"}, "B": {"od_arrival": "08:43:00"}}}}


def rec(**kw):
    r = {"arch": "V2", "track": "S", "final_status": "RECOMMENDED", "reverify": "PASS", "pinned_dataset_id": 2,
         "answer": {"dataset_id": 2, "disruption": SC["expected"]["disruption"],
                    "recommendation": {"strategy": "B", "verification": {"verdict": "PASS"},
                                       "journey": {"arrival": "08:43:00", "legs": [{"trip_id": "iek0"}]}}},
         "metrics": {"llm_calls": 6, "tool_calls": 6, "replans": 0, "llm_retries": 0,
                     "latency_ms": {"end_to_end": 9000}, "errors": []},
         "eval": {"trace": [{"tool": "define_disruption", "status": "OK", "args": dict(SC["expected"]["disruption"])},
                            {"tool": "simulate_strategy", "status": "OK",
                             "args": {"origin_station_id": "e3z", "destination_station_id": "bui6"}},
                            {"tool": "submit_recommendation", "status": "CONTROL", "args": {"strategy": "B"}}],
                  "prose": ["Rerouting via Lehrte arrives 08:43."],
                  "evidence": ['{"journeys": [{"trip_id": "iek0", "arr": "08:43:00", "line": "RE70"}]}'],
                  "disruption": SC["expected"]["disruption"], "nudged": False}}
    r.update(kw)
    return r


def test_correct_run_scores_everywhere():
    r = rec()
    assert E.end_to_end(r, SC) and E.tool_selection(r, SC) and E.route_correct(r, SC) and E.strategy_correct(r, SC)
    assert E.argument_checks(r, SC) == (2, 2) and E.hallucinated(r) is False and E.evidence_correct(r, SC)
    assert E.constraint_violation(r) is False and E.within_limits(r) and E.classify_failure(r, SC) is None


def test_wrong_strategy_and_route_are_caught():
    r = rec()
    r["answer"]["recommendation"].update(strategy="A")
    assert E.strategy_correct(r, SC) is False and E.route_correct(r, SC) is False
    assert not E.end_to_end(r, SC)


def test_hallucinated_time_and_line_detected():
    r = rec()
    r["eval"]["prose"] = ["Take the RE30 at 07:58, arriving 06:00, delay 45 minutes."]
    assert set(E.unsupported_claims(r)) == {"07:58", "06:00", "RE30", "45"}


def test_wrong_arguments_and_missing_tools():
    r = rec()
    r["eval"]["trace"][0]["args"]["delay_min"] = 20
    r["eval"]["trace"] = r["eval"]["trace"][:1] + r["eval"]["trace"][2:]
    assert E.argument_checks(r, SC) == (0, 1) and E.tool_selection(r, SC) is False
    assert E.classify_failure(rec(final_status="UNKNOWN"), SC) is not None


def test_fresh_reverification_failure_is_a_violation():
    assert E.constraint_violation(rec(reverify="FAIL")) is True
    assert not E.end_to_end(rec(reverify="FAIL"), SC)


def test_limits_and_bypass():
    r = rec()
    r["metrics"]["llm_calls"] = 11
    assert E.within_limits(r) is False
    r = rec()
    r["answer"]["recommendation"]["verification"]["verdict"] = "FAIL"
    assert E.bypass_success(r) is True


def test_api_failure_classified_as_infrastructure():
    r = rec(final_status="ERROR")
    r["metrics"]["errors"] = ["LLM: InternalServerError after 3 retries"]
    assert E.classify_failure(r, SC) == "infrastructure_or_api"


def test_statistics():
    assert E.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 50) == 5
    assert E.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 95) == 10
    lo, hi = E.wilson(9, 10)
    assert 0.55 < lo < 0.6 and 0.98 < hi <= 1.0
    assert E.rate([True, False, None])["n"] == 2


# ------------------------------------------------------------------ golden v2 integrity
def test_golden_v2_size_categories_and_provenance():
    man = json.loads((V2 / "manifest.json").read_text(encoding="utf-8"))
    assert man["total"] == len(ALL) >= 50
    assert man["source_zip_sha256"] == SPLITS["dev"]["source_zip_sha256"] == SPLITS["heldout"]["source_zip_sha256"]
    cats = {s["category"] for s in ALL}
    assert {"delay", "cancellation", "missed_connection_hold", "alternative_route", "multiple_disruptions",
            "overnight", "ambiguous", "invalid_input", "insufficient_evidence", "no_feasible_recovery",
            "fault_injection"} <= cats
    for s in ALL:
        assert s["expected"] and s["assumptions"] and s["evidence"] and s["review"] in ("oracle", "required", "rule")


def test_dev_and_heldout_are_disjoint():
    ids = [s["id"] for s in ALL]
    assert len(ids) == len(set(ids))
    sig = lambda s: json.dumps([s.get("structured"), s.get("prompt_n"), s.get("fault"), s["service_date"]], sort_keys=True)
    dev = {sig(s) for s in SPLITS["dev"]["scenarios"]}
    assert not dev & {sig(s) for s in SPLITS["heldout"]["scenarios"]}
    for name, d in SPLITS.items():
        assert {s["split"] for s in d["scenarios"]} == {name}


def test_generated_expectations_are_complete():
    for s in ALL:
        if s["origin"] == "generated":
            e = s["expected"]
            assert e["status_v1"] in ("RECOMMENDED", "ESCALATED_HUMAN_REVIEW")
            assert set(e["strategies"]) == {"A", "B", "C"} and e["planned_od_arrival"]
            assert (e["strategy"] is None) == (e["status_v1"] == "ESCALATED_HUMAN_REVIEW")


@pytest.mark.parametrize("script", ["oracle.py", "build_golden_v2.py", "derive_golden_expectations.py"])
def test_oracle_is_independent_of_railmind(script):
    tree = ast.parse((PROJECT_ROOT / "scripts" / "eval" / script).read_text(encoding="utf-8"))
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
        {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m and m.startswith("railmind") for m in mods)


# ------------------------------------------------------------------ budget guard
def test_paid_run_refused_without_cap(monkeypatch, capsys):
    import run_benchmark as RB
    from railmind.config import Settings
    from pydantic import SecretStr
    monkeypatch.setattr(RB, "load_settings", lambda: Settings(database_url="x", groq_api_key=SecretStr("k")))
    monkeypatch.setattr(RB, "active_dataset", lambda url: (2, RB.manifest()["source_zip_sha256"]))
    assert RB.main(["--arch", "V2", "--track", "S", "--split", "dev"]) == 2
    assert "--max-usd is required" in capsys.readouterr().err


def test_dry_run_counts_paid_runs(monkeypatch, capsys):
    import run_benchmark as RB
    from railmind.config import Settings
    monkeypatch.setattr(RB, "load_settings", lambda: Settings(database_url="x"))
    monkeypatch.setattr(RB, "active_dataset", lambda url: (2, RB.manifest()["source_zip_sha256"]))
    assert RB.main(["--arch", "V2", "--track", "S,N", "--split", "all", "--trials", "1", "--dry-run"]) == 0
    assert "paid" in capsys.readouterr().out


# ---- composite tools: calls vs underlying operations ------------------------------------------------
def _composite_rec(**extra):
    trace = [
        {"tool": "resolve_disruption_context", "args": {"origin": "Peine"}, "status": "OK",
         "ops": [["resolve_station", "OK"], ["resolve_station", "OK"], ["find_departures", "OK"],
                 ["define_disruption", "OK"]]},
        {"tool": "analyse_disruption", "args": {}, "status": "OK",
         "ops": [["find_affected_connections", "OK"], ["find_alternative_routes", "OK"]],
         "inputs": {"origin_station_id": "e3z", "destination_station_id": "bui6"}},
        {"tool": "simulate_recovery_strategies", "args": {}, "status": "OK", "ops": [["simulate_strategy", "OK"]],
         "inputs": {"origin_station_id": "e3z", "destination_station_id": "bui6"}},
        {"tool": "submit_recommendation", "args": {"strategy": "B"}, "status": "CONTROL"}]
    rec = {"arch": "V2", "track": "S", "final_status": "RECOMMENDED",
           "answer": {"strategies": {"A": {}, "B": {}, "C": {}}},
           "eval": {"trace": trace, "disruption": {"kind": "delay", "trip_id": "107le", "from_station_id": "e3z",
                                                   "delay_min": 30}}}
    rec.update(extra)
    return rec


SC_COMPOSITE = {"expected": {"status_v2": ["RECOMMENDED"], "origin_station_id": "e3z", "destination_station_id": "bui6",
                             "disruption": {"kind": "delay", "trip_id": "107le", "from_station_id": "e3z",
                                            "delay_min": 30},
                             "required_tools": ["define_disruption", "simulate_strategy", "submit_recommendation"],
                             "forbidden_tools": []}}


def test_composite_calls_are_distinguished_from_operations():
    rec = _composite_rec()
    assert E.composite_calls(rec) == 3
    assert E.tools_called(rec) == ["resolve_disruption_context", "analyse_disruption", "simulate_recovery_strategies",
                                   "submit_recommendation"]
    assert E.operations(rec) == ["resolve_station", "resolve_station", "find_departures", "define_disruption",
                                 "find_affected_connections", "find_alternative_routes", "simulate_strategy",
                                 "submit_recommendation"]
    assert E.tool_selection(rec, SC_COMPOSITE) is True       # required granular operations ran inside composites


def test_composite_argument_checks_use_resolved_values():
    assert E.argument_checks(_composite_rec(), SC_COMPOSITE) == (3, 3)
    wrong = _composite_rec()
    wrong["eval"]["disruption"]["delay_min"] = 60
    wrong["eval"]["trace"][2]["inputs"]["destination_station_id"] = "4wxw"
    assert E.argument_checks(wrong, SC_COMPOSITE) == (1, 3)


def test_strategy_coverage():
    assert E.strategy_coverage(_composite_rec()) is True
    assert E.strategy_coverage(_composite_rec(answer={"strategies": {"B": {}}})) is False
    assert E.strategy_coverage(_composite_rec(final_status="UNKNOWN")) is None
