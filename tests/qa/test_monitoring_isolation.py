"""Monitoring failure isolation: a broken metrics backend never changes a business outcome."""
from __future__ import annotations

import pytest

from qa_support import api_client, corridor_url, event, no_real_groq_key, post_event, uid, wait_run  # noqa: F401
from test_tracing import _run

pytestmark = pytest.mark.integration


@pytest.fixture
def broken_prometheus(monkeypatch):
    """Every Prometheus metric operation raises (as with a corrupt or unwritable store)."""
    from prometheus_client import metrics as pm

    def boom(*a, **k):
        raise OSError("metrics store unavailable")

    for cls, name in ((pm.Counter, "inc"), (pm.Histogram, "observe"), (pm.Gauge, "set"), (pm.Gauge, "inc"),
                      (pm.MetricWrapperBase, "labels")):
        monkeypatch.setattr(cls, name, boom)
    from railmind.agent import metrics
    return metrics


def test_agent_run_survives_broken_metrics(corridor_url, tmp_path, broken_prometheus):
    before = broken_prometheus.FAILURES
    ans = _run(corridor_url, tmp_path)
    assert ans["final_status"] == "RECOMMENDED"
    assert ans["recommendation"]["verification"]["verdict"] == "PASS"
    assert broken_prometheus.FAILURES > before, "the breakage was not exercised"


def test_api_run_survives_broken_metrics(corridor_url, broken_prometheus):
    with api_client(corridor_url) as c:
        r = post_event(c, event(event_id=uid("qa-broken-metrics")))
        assert r.status_code == 202, r.text
        run = wait_run(c, r.json()["run_id"])
        assert run["status"] == "completed" and run["final_status"] == "RECOMMENDED", run
        res = c.get(f"/api/v1/runs/{run['id']}/result").json()
        assert res["recommendation"]["verification"]["verdict"] == "PASS"
        assert c.get("/health").status_code == 200
