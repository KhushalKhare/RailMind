"""Duplicate-event prevention (sequential and concurrent) and bounded concurrent execution."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from qa_support import (TERMINAL_RUN, api_client, assert_error, client, corridor_url, event,  # noqa: F401
                        no_real_groq_key, post_event, uid, wait_run)

pytestmark = pytest.mark.integration
MAX_CONCURRENT = 2


def _runs_for(client, event_id: str) -> set[str]:
    items = client.get("/api/v1/disruptions", params={"limit": 200}).json()["items"]
    return {d["run_id"] for d in items if d["event_id"] == event_id}


def test_same_event_twice_returns_existing_record_and_no_second_run(client):
    eid = uid("qa-dup-seq")
    ev = event(event_id=eid)
    first = post_event(client, ev)
    assert first.status_code == 202, first.text
    again = post_event(client, ev)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"] and again.json()["run_id"] == first.json()["run_id"]
    assert _runs_for(client, eid) == {first.json()["run_id"]}
    wait_run(client, first.json()["run_id"])
    after = post_event(client, ev)                          # still idempotent after completion
    assert after.status_code == 200 and after.json()["run_id"] == first.json()["run_id"]


def test_same_event_id_with_different_payload_is_409(client):
    eid = uid("qa-dup-diff")
    assert post_event(client, event(event_id=eid)).status_code == 202
    err = assert_error(post_event(client, event(event_id=eid, delay_min=31)), 409,
                       "DUPLICATE_EVENT_CONFLICT")
    assert "31" not in err["message"]
    assert len(_runs_for(client, eid)) == 1


def test_concurrent_identical_posts_create_exactly_one_run(client, corridor_url):
    ev = event(event_id=uid("qa-dup-concurrent"))
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(lambda _: post_event(client, ev), range(8)))
    codes = sorted(r.status_code for r in responses)
    assert codes == [200] * 7 + [202], [(r.status_code, r.text[:200]) for r in responses]
    assert len({r.json()["run_id"] for r in responses}) == 1
    assert len({r.json()["id"] for r in responses}) == 1
    with psycopg.connect(corridor_url) as conn:                 # database level: one event row, one run row
        n_events = conn.execute("SELECT count(*) FROM ops.disruption_event WHERE event_id = %s",
                                (ev["event_id"],)).fetchone()[0]
        n_runs = conn.execute("SELECT count(*) FROM ops.agent_run r JOIN ops.disruption_event e "
                              "ON e.id = r.disruption_id WHERE e.event_id = %s", (ev["event_id"],)).fetchone()[0]
    assert (n_events, n_runs) == (1, 1)
    wait_run(client, responses[0].json()["run_id"])


def test_runs_execute_concurrently_but_bounded(corridor_url):
    """Six distinct events: all finish RECOMMENDED; never more than MAX_CONCURRENT run at once; the API stays
    responsive (health answers quickly) while runs execute in the background."""
    with api_client(corridor_url, {"RAILMIND_API_MAX_CONCURRENT_RUNS": str(MAX_CONCURRENT)}) as c:
        t0 = time.monotonic()
        posted = [post_event(c, event(event_id=uid(f"qa-conc-{i}"))) for i in range(6)]
        post_s = time.monotonic() - t0
        assert all(r.status_code == 202 for r in posted), [r.text for r in posted]
        assert post_s < 5.0, f"POSTs blocked for {post_s:.1f}s: execution is not in the background"
        run_ids = [r.json()["run_id"] for r in posted]
        max_running, deadline = 0, time.monotonic() + 120
        h = c.get("/health")
        assert h.status_code == 200 and h.elapsed.total_seconds() < 1.0
        # Sample all six statuses in ONE query: reading them one by one over HTTP is not a snapshot, so a run
        # finishing and the next starting during one sweep were both counted as running (false 3-4 > 2).
        with psycopg.connect(corridor_url, autocommit=True) as conn:
            while True:
                states = [r[0] for r in conn.execute(
                    "SELECT status FROM ops.agent_run WHERE id = ANY(%s::uuid[])", (run_ids,)).fetchall()]
                assert len(states) == len(run_ids), states
                max_running = max(max_running, states.count("running"))
                if all(s in TERMINAL_RUN for s in states):
                    break
                assert time.monotonic() < deadline, states
                time.sleep(0.05)
        assert max_running <= MAX_CONCURRENT, max_running
        seen = c.app.state.runner.max_running_seen            # the runner's own high-water mark
        assert seen == MAX_CONCURRENT, f"runs were not executed concurrently (max {seen})"
        finals = [c.get(f"/api/v1/runs/{rid}").json() for rid in run_ids]
        assert [f["final_status"] for f in finals] == ["RECOMMENDED"] * 6, [(f["status"], f["error"]) for f in finals]
        assert len({f["thread_id"] for f in finals}) == 6                     # one checkpoint thread per run
