"""Persistent metrics (prometheus_client multiprocess store + exporter), dashboard and monitoring config.

All metric values here are SYNTHETIC TEST METRICS written by short-lived subprocesses that stand in for
CLI runs; no LLM is called.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
import yaml
from prometheus_client.parser import text_string_to_metric_families

from railmind.agent import metrics
from railmind.config import PROJECT_ROOT

EXPORTER = PROJECT_ROOT / "monitoring" / "exporter" / "exporter.py"
DASHBOARD = PROJECT_ROOT / "monitoring" / "grafana" / "dashboards" / "railmind_agent.json"

# One synthetic "run": n x (100 input tokens, one RECOMMENDED run of 1.5 s, one composite tool call).
WRITER = """
import sys
from prometheus_client import values
if len(sys.argv) > 2:                          # simulate pid reuse: fixed process identifier
    values.ValueClass = values.MultiProcessValue(lambda: int(sys.argv[2]))
from railmind.agent import metrics as m
for _ in range(int(sys.argv[1])):
    m.TOKENS.labels(direction="input").inc(100)
    m.RUN_SECONDS.labels(final_status="RECOMMENDED").observe(1.5)
    m.TOOL_CALLS.labels(tool="analyse_disruption", kind="composite").inc()
print(int(m.PERSISTENT), m.FAILURES)
"""


def _env(store: Path | None) -> dict:
    env = {k: v for k, v in os.environ.items() if k != "PROMETHEUS_MULTIPROC_DIR"}
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    env["GROQ_API_KEY"] = ""
    if store is not None:
        env["PROMETHEUS_MULTIPROC_DIR"] = str(store)
    return env


def write(store: Path, n: int = 1, pid: int | None = None, wait: bool = True):
    args = [sys.executable, "-c", WRITER, str(n)] + ([str(pid)] if pid else [])
    p = subprocess.Popen(args, env=_env(store), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if wait:
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0, err
        assert out.split() == ["1", "0"], (out, err)         # persistent mode on, no swallowed failures
    return p


def exporter():
    spec = importlib.util.spec_from_file_location("railmind_exporter", EXPORTER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def value(reg, name, labels=None):
    return reg.get_sample_value(name, labels or {})


def test_metrics_persist_and_accumulate_across_runs(tmp_path):
    reg = exporter().build_registry(str(tmp_path))
    totals = []
    for _ in range(3):                                     # three separate processes = three CLI runs
        write(tmp_path, 1)
        totals.append(value(reg, "railmind_llm_tokens_total", {"direction": "input"}))
    assert totals == [100.0, 200.0, 300.0]                  # cumulative, monotonic: no counter reset
    assert value(reg, "railmind_agent_run_seconds_count", {"final_status": "RECOMMENDED"}) == 3
    assert value(reg, "railmind_agent_run_seconds_sum", {"final_status": "RECOMMENDED"}) == pytest.approx(4.5)
    # histogram buckets are cumulative across processes: 1.5 s falls in le=2, not in le=1
    assert value(reg, "railmind_agent_run_seconds_bucket", {"final_status": "RECOMMENDED", "le": "1.0"}) == 0
    assert value(reg, "railmind_agent_run_seconds_bucket", {"final_status": "RECOMMENDED", "le": "2.0"}) == 3
    assert value(reg, "railmind_agent_run_seconds_bucket", {"final_status": "RECOMMENDED", "le": "+Inf"}) == 3
    assert value(reg, "railmind_tool_calls_total", {"tool": "analyse_disruption", "kind": "composite"}) == 3


def test_unchanged_store_is_never_counted_twice(tmp_path):
    write(tmp_path, 2)
    reg = exporter().build_registry(str(tmp_path))
    scrape = lambda: sorted((s.name, tuple(sorted(s.labels.items())), s.value)
                            for f in reg.collect() for s in f.samples if s.name.startswith("railmind_")
                            and "read_errors" not in s.name)
    first = scrape()
    assert first == scrape() == scrape()                   # state, not events: re-reading adds nothing
    assert value(reg, "railmind_llm_tokens_total", {"direction": "input"}) == 200


def test_pid_reuse_continues_the_file_instead_of_resetting(tmp_path):
    write(tmp_path, 1, pid=4242)
    write(tmp_path, 2, pid=4242)                           # a later process gets the same pid
    assert [p.name for p in tmp_path.glob("*.db") if "4242" in p.name]
    reg = exporter().build_registry(str(tmp_path))
    assert value(reg, "railmind_llm_tokens_total", {"direction": "input"}) == 300


def test_concurrent_runs_are_exact_and_reads_stay_monotonic(tmp_path):
    reg = exporter().build_registry(str(tmp_path))
    procs = [write(tmp_path, 300, wait=False) for _ in range(4)]
    seen = []
    while any(p.poll() is None for p in procs):
        v = value(reg, "railmind_llm_tokens_total", {"direction": "input"})
        if v is not None:                                  # None = an all-or-nothing read was skipped
            seen.append(v)
        time.sleep(0.01)
    for p in procs:
        out, err = p.communicate(timeout=60)
        assert p.returncode == 0 and out.split() == ["1", "0"], err
    assert seen == sorted(seen)                            # never decreases while processes write
    assert value(reg, "railmind_llm_tokens_total", {"direction": "input"}) == 4 * 300 * 100
    assert value(reg, "railmind_agent_run_seconds_count", {"final_status": "RECOMMENDED"}) == 1200


def test_unreadable_file_serves_nothing_rather_than_a_partial_sum(tmp_path):
    write(tmp_path, 1)
    (tmp_path / "counter_999999.db").write_bytes(b"\xff" * 64)
    reg = exporter().build_registry(str(tmp_path))
    assert value(reg, "railmind_llm_tokens_total", {"direction": "input"}) is None
    assert value(reg, "railmind_metrics_store_read_ok") == 0
    assert value(reg, "railmind_metrics_store_read_errors_total") == 3     # one per scrape (3 reads so far)


def test_exporter_http_scrape_of_deterministic_metrics(tmp_path):
    write(tmp_path, 2)
    server, thread = exporter().serve(str(tmp_path), 0, addr="127.0.0.1")
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/metrics", timeout=5).read().decode()
    finally:
        server.shutdown()
    fams = {f.name: f for f in text_string_to_metric_families(body)}
    tokens = [s for s in fams["railmind_llm_tokens"].samples if s.name == "railmind_llm_tokens_total"]
    assert [(s.labels, s.value) for s in tokens] == [({"direction": "input"}, 200.0)]
    assert fams["railmind_agent_run_seconds"].type == "histogram"
    assert fams["railmind_metrics_store_read_ok"].samples[0].value == 1
    assert fams["railmind_metrics_store_files"].samples[0].value >= 1


def test_unwritable_store_never_breaks_the_process(tmp_path):
    missing = tmp_path / "does-not-exist"                  # prometheus_client cannot create files here
    p = subprocess.run([sys.executable, "-c", "from railmind.agent import metrics as m\n"
                        "m.TOKENS.labels(direction='input').inc(5); m.RETRY_WAIT.observe(1)\n"
                        "m.record_recommended('B', {'strategies': {'B': {}}}, None)\n"
                        "print(m.FAILURES > 0)"], env=_env(missing), capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == "True"


def test_enable_persistent_metrics_is_best_effort(tmp_path):
    from railmind.observability import enable_persistent_metrics
    # in this test process prometheus_client is already imported: refused, nothing changed
    assert enable_persistent_metrics(tmp_path / "x") is False
    assert "PROMETHEUS_MULTIPROC_DIR" not in os.environ
    code = ("import sys; from railmind.observability import enable_persistent_metrics as e\n"
            "print(e(sys.argv[1]), e(None))\n"
            "from railmind.agent import metrics as m; print(m.PERSISTENT)")
    blocked = tmp_path / "file"
    blocked.write_text("not a directory")
    for target, expected in ((tmp_path / "store", "True False\nTrue"), (blocked / "sub", "False False\nFalse")):
        p = subprocess.run([sys.executable, "-c", code, str(target)], env=_env(None), capture_output=True,
                           text=True, timeout=60)
        assert p.returncode == 0, p.stderr
        assert p.stdout.strip() == expected


def test_safe_wrapper_swallows_and_counts_failures(monkeypatch):
    class Broken:
        def labels(self, *a, **k):
            raise OSError("disk full")

        def inc(self, *a):
            raise OSError("disk full")

        def observe(self, *a):
            raise OSError("disk full")

    before = metrics.FAILURES
    monkeypatch.setattr(metrics.TOOL_SECONDS, "_m", Broken())
    monkeypatch.setattr(metrics.RETRIES, "_m", Broken())
    metrics.TOOL_SECONDS.labels(tool="x").observe(1)
    metrics.RETRIES.inc()
    assert metrics.FAILURES == before + 2


def test_verification_check_labels_are_bounded():
    assert metrics.check_label("leg3:1234567890:trip_exists") == "leg:trip_exists"   # trip id dropped
    assert metrics.check_label("leg1:9876:times_match_timetable") == "leg:times_match_timetable"
    assert metrics.check_label("leg1:9876:invented_check") == "other"
    assert metrics.check_label("transfer12:min_transfer_time") == "transfer:min_transfer_time"
    assert metrics.check_label("best_ranked_strategy") == "best_ranked_strategy"
    assert metrics.check_label("e3z wolfsburg user text") == "other"


# ---- dashboard ----------------------------------------------------------------------------------------

def _metric_names() -> set[str]:
    names = {"up", "railmind_metrics_store_files", "railmind_metrics_store_read_ok",
             "railmind_metrics_store_read_errors_total"}
    for fam in metrics.REGISTRY.collect():
        if fam.type == "counter":
            names.add(fam.name + "_total")
        elif fam.type == "histogram":
            names |= {fam.name + s for s in ("_bucket", "_sum", "_count")}
    return names


def _dashboard() -> dict:
    return json.loads(DASHBOARD.read_text(encoding="utf-8"))


def test_dashboard_is_generated_and_up_to_date():
    sys.path.insert(0, str(PROJECT_ROOT / "scripts" / "monitoring"))
    import build_dashboard
    assert build_dashboard.build() == _dashboard()


def test_dashboard_queries_reference_only_real_metrics_and_datasource():
    d = _dashboard()
    ds_uid = yaml.safe_load((PROJECT_ROOT / "monitoring/grafana/provisioning/datasources/prometheus.yml")
                            .read_text())["datasources"][0]["uid"]
    known, ids = _metric_names(), [p["id"] for p in d["panels"]]
    assert len(ids) == len(set(ids)) and d["uid"] == "railmind-agent"
    exprs = []
    for p in d["panels"]:
        assert p["gridPos"]["x"] + p["gridPos"]["w"] <= 24
        for t in p.get("targets", []):
            assert p["datasource"]["uid"] == t["datasource"]["uid"] == ds_uid
            e = t["expr"]
            assert e.count("(") == e.count(")") and e.count("{") == e.count("}"), e
            unknown = set(re.findall(r"\b(railmind_\w+|up)\b(?=[\s{\[)]|$)", e)) - known
            assert not unknown, (p["title"], unknown)
            exprs.append(e)
    used = {n for e in exprs for n in re.findall(r"railmind_\w+", e)}
    for required in ("railmind_verification_seconds_bucket", "railmind_verification_checks_total",
                     "railmind_tool_results_total", "railmind_tool_repeated_calls_total",
                     "railmind_sim_passenger_hours_saved_sum", "railmind_llm_provider_attempts_total"):
        assert required in used


def test_dashboard_statistics_are_honest():
    d = _dashboard()
    for p in d["panels"]:
        exprs = [t["expr"] for t in p.get("targets", [])]
        for e in exprs:
            if "histogram_quantile" in e:          # percentiles gated by a minimum sample count
                assert re.search(r"and on\([a-z]*\) \(sum.*_count.*\) >= 5\)", e), (p["title"], e)
            if re.search(r"\) / \(", e):           # ratios: empty instead of division by zero
                assert re.search(r"/ \(.*> 0\)$", e), (p["title"], e)
        if any("histogram_quantile" in e for e in exprs) and p["type"] == "stat":
            assert any(t["legendFormat"] == "n" for t in p["targets"]), p["title"]
        if any("cost_usd" in e for e in exprs):
            assert "stimate" in p["title"], p["title"]
        if any("railmind_sim_" in e for e in exprs):
            assert "SIMULATED" in p["title"], p["title"]
    split = next(p for p in d["panels"] if p["title"].startswith("LLM time split"))
    assert "- (sum(railmind_llm_retry_wait_seconds_sum)" in split["targets"][0]["expr"]


# ---- Prometheus, Grafana provisioning and Compose -----------------------------------------------------

def test_prometheus_config_scrapes_the_exporter():
    cfg = yaml.safe_load((PROJECT_ROOT / "monitoring/prometheus/prometheus.yml").read_text())
    jobs = {j["job_name"]: j for j in cfg["scrape_configs"]}
    assert jobs["railmind"]["static_configs"][0]["targets"] == ["metrics-exporter:9464"]
    assert cfg["global"]["scrape_timeout"] < cfg["global"]["scrape_interval"]
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    assert "metrics-exporter" in compose["services"]
    assert "RAILMIND_EXPORTER_PORT=9464" in (PROJECT_ROOT / "monitoring/exporter/Dockerfile").read_text()


def test_compose_monitoring_is_local_pinned_healthy_and_credential_free():
    compose = yaml.safe_load((PROJECT_ROOT / "docker-compose.yml").read_text())
    svc = compose["services"]
    pg = svc["postgres"]                                       # existing service preserved
    assert pg["image"] == "postgres:17.6" and "pgdata:/var/lib/postgresql/data" in pg["volumes"]
    assert "profiles" not in pg
    for name in ("metrics-exporter", "prometheus", "grafana", "jaeger"):
        assert svc[name]["profiles"] == ["monitoring"]
    for name in ("api", "frontend"):
        assert svc[name]["profiles"] == ["app"]
    for name, s in svc.items():
        if name == "postgres":
            continue
        assert all(p.startswith("127.0.0.1:") for p in s.get("ports", [])), (name, s.get("ports"))
        assert "build" in s or "@sha256:" in s["image"], name
        assert "healthcheck" in s or s.get("restart") == "no", name      # one-shot init jobs excepted
    assert svc["api"]["environment"]["GROQ_API_KEY"] == "" and svc["api"]["environment"]["RAILMIND_LLM_MODE"] == "mock"
    assert svc["api"]["environment"]["RAILMIND_API_KEY"] == "${RAILMIND_API_KEY:-}"   # never a literal key
    assert {"prometheus-data", "grafana-data", "jaeger-data", "pgdata"} <= set(compose["volumes"])
    env = svc["grafana"]["environment"]
    assert "GF_SECURITY_ADMIN_PASSWORD" not in env
    assert env["GF_SECURITY_ADMIN_PASSWORD__FILE"].startswith("/run/secrets/")
    assert "monitoring/secrets/" in (PROJECT_ROOT / ".gitignore").read_text()
    prov = yaml.safe_load((PROJECT_ROOT / "monitoring/grafana/provisioning/dashboards/railmind.yml").read_text())
    assert prov["providers"][0]["options"]["path"] == "/etc/grafana/dashboards"
    assert "./monitoring/grafana/dashboards:/etc/grafana/dashboards:ro" in svc["grafana"]["volumes"]


def test_cli_can_enable_persistence_before_prometheus_client_is_imported(tmp_path):
    """The CLI enables the store inside main(); importing the CLI module must not import the client."""
    code = ("import sys, railmind.cli\n"
            "print('prometheus_client' in sys.modules)\n"
            "from railmind.config import load_settings; print(load_settings().metrics_dir)")
    env = _env(None)
    env.pop("RAILMIND_METRICS_DIR", None)
    p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60,
                       cwd=tmp_path)
    assert p.returncode == 0, p.stderr
    out = p.stdout.split()
    assert out[0] == "False" and len(out) == 2          # store path from .env or the default


def test_store_subdirectories_are_summed_so_namespaces_never_share_files(tmp_path):
    write(tmp_path, 1, pid=7)                      # host process with pid 7
    (tmp_path / "api").mkdir()
    write(tmp_path / "api", 2, pid=7)               # container process with the same pid 7
    reg = exporter().build_registry(str(tmp_path))
    assert value(reg, "railmind_llm_tokens_total", {"direction": "input"}) == 300
    assert value(reg, "railmind_metrics_store_files") == 4    # counter + histogram file per namespace
