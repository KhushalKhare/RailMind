"""BUG-018: accepted runs finish on their own after a database interruption, without an API restart.

Outages are real: the API reaches PostgreSQL through a small TCP proxy that the test cuts and restores.
"""
from __future__ import annotations

import socket
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from api_support import H, client, corridor_url, event, wait_ready, wait_run  # noqa: F401

pytestmark = pytest.mark.integration


class Proxy:
    def __init__(self, target):
        self.target, self.port, self.lock, self.socks = target, 0, threading.Lock(), []
        self.up()

    def up(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", self.port))
        self.srv.listen(50)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, args=(self.srv,), daemon=True).start()

    def _accept(self, srv):
        while True:
            try:
                a, _ = srv.accept()
                b = socket.create_connection(self.target)
            except OSError:
                return
            with self.lock:
                self.socks += [a, b]
            for x, y in ((a, b), (b, a)):
                threading.Thread(target=self._pump, args=(x, y), daemon=True).start()

    @staticmethod
    def _pump(x, y):
        try:
            while data := x.recv(65536):
                y.sendall(data)
        except OSError:
            pass
        for s in (x, y):
            s.close()

    def down(self):
        self.srv.close()
        with self.lock:
            for s in self.socks:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()
            self.socks = []

    def blip(self, seconds):
        self.down()
        threading.Timer(seconds, self.up).start()


@pytest.fixture
def proxied(corridor_url):
    u = urlsplit(corridor_url)
    p = Proxy((u.hostname, u.port or 5432))
    yield p, urlunsplit(u._replace(netloc=f"{u.netloc.rsplit('@', 1)[0]}@127.0.0.1:{p.port}"))
    p.down()


def post(c, **over) -> str:
    r = c.post("/api/v1/disruptions", headers=H, json=event(**over))
    assert r.status_code == 202, r.text
    return r.json()["run_id"]


def direct_wait(url, run_id, timeout=60) -> tuple:
    """Read the row directly: the API itself may still be reconnecting."""
    end = time.time() + timeout
    while time.time() < end:
        with psycopg.connect(url) as conn:
            row = conn.execute("SELECT status, final_status, error FROM ops.agent_run WHERE id = %s", (run_id,)).fetchone()
        if row[0] in ("completed", "failed"):
            return row
        time.sleep(0.2)
    raise AssertionError(f"run is still {row[0]} after {timeout} s")


def once(monkeypatch, obj, name, before):
    """Run `before` ahead of the first call of obj.name."""
    real, calls = getattr(obj, name), []

    def wrapper(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            before()
        return real(*a, **k)

    monkeypatch.setattr(obj, name, wrapper)
    return calls


def boom():
    raise psycopg.OperationalError("simulated: server closed the connection")


def test_outage_in_the_middle_of_a_run(corridor_url, proxied, tmp_path, monkeypatch):
    from railmind.api import mock_llm
    proxy, url = proxied
    IdealAgent, _ = mock_llm._scripts()
    real, calls = IdealAgent.__call__, []

    def call(self, body):
        calls.append(1)
        if len(calls) == 2:
            proxy.blip(3)
        return real(self, body)

    with client(url, tmp_path) as c:
        wait_ready(c)
        monkeypatch.setattr(IdealAgent, "__call__", call)
        run_id = post(c)
        assert direct_wait(corridor_url, run_id)[:2] == ("completed", "RECOMMENDED")


def test_outage_while_claiming(corridor_url, proxied, tmp_path, monkeypatch):
    proxy, url = proxied
    with client(url, tmp_path) as c:
        wait_ready(c)
        once(monkeypatch, c.app.state.repo, "claim_run", lambda: proxy.blip(3))
        assert direct_wait(corridor_url, post(c))[:2] == ("completed", "RECOMMENDED")


@pytest.mark.parametrize("step", ["claim_run", "get_event_payload"])
def test_one_failed_database_call_does_not_lose_the_run(corridor_url, tmp_path, monkeypatch, step):
    with client(corridor_url, tmp_path) as c:
        wait_ready(c)
        once(monkeypatch, c.app.state.repo, step, boom)
        assert direct_wait(corridor_url, post(c), 20)[:2] == ("completed", "RECOMMENDED")


def test_failed_save_is_repeated_without_running_the_agent_again(corridor_url, tmp_path, monkeypatch):
    ran = []

    def execute(run, ev):
        ran.append(run["id"])
        return "UNKNOWN", {"final_status": "UNKNOWN"}, None, None

    with client(corridor_url, tmp_path, execute=execute) as c:
        wait_ready(c)
        saves = once(monkeypatch, c.app.state.repo, "finish_run", boom)
        assert direct_wait(corridor_url, post(c), 20)[:2] == ("completed", "UNKNOWN")
    assert len(ran) == 1 and len(saves) == 2


def test_terminated_pool_connections_are_replaced(corridor_url, tmp_path):
    with client(corridor_url, tmp_path) as c:
        wait_ready(c)
        with psycopg.connect(corridor_url, autocommit=True) as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                         "WHERE datname = current_database() AND pid <> pg_backend_pid()")
        ids = [post(c) for _ in range(3)]
        assert [wait_run(c, i)["final_status"] for i in ids] == ["RECOMMENDED"] * 3


def test_repeated_interruptions_are_bounded(corridor_url, tmp_path):
    ran = []

    def execute(run, ev):
        ran.append(1)
        try:
            boom()
        except psycopg.OperationalError as exc:
            raise RuntimeError("wrapped by the graph") from exc

    with client(corridor_url, tmp_path, execute=execute) as c:
        wait_ready(c)
        status, _, error = direct_wait(corridor_url, post(c), 20)
    assert status == "failed" and error["code"] == "DATABASE_UNAVAILABLE" and len(ran) == 3


def test_agent_errors_are_not_retried(corridor_url, tmp_path):
    ran = []

    def execute(run, ev):
        ran.append(1)
        raise RuntimeError("bug")

    with client(corridor_url, tmp_path, execute=execute) as c:
        wait_ready(c)
        status, _, error = direct_wait(corridor_url, post(c), 20)
    assert status == "failed" and error["code"] == "AGENT_ERROR" and len(ran) == 1


@pytest.mark.parametrize("attempt", [1, 2])
def test_recovery_from_the_first_checkpoint_keeps_the_input(corridor_url, tmp_path, attempt):
    """The process stopped right after the turn's input was saved: cut the thread back to that checkpoint."""
    with client(corridor_url, tmp_path) as c:
        wait_ready(c)
        run_id = post(c, departure_time="07:23" if attempt == 1 else "07:24")
        run = wait_run(c, run_id)
        if attempt == 2:
            assert c.post(f"/api/v1/runs/{run_id}/resume", headers=H, json={"answer": "The 07:23 train."}).status_code == 202
            run = wait_run(c, run_id)
        assert run["final_status"] == "RECOMMENDED"
        with psycopg.connect(corridor_url) as conn:
            t = run["thread_id"]
            first = conn.execute("SELECT max(checkpoint_id) FROM checkpoint.checkpoints WHERE thread_id = %s "
                                 "AND metadata->>'source' = 'input'", (t,)).fetchone()[0]
            conn.execute("DELETE FROM checkpoint.checkpoints WHERE thread_id = %s AND checkpoint_id > %s", (t, first))
            conn.execute("DELETE FROM checkpoint.checkpoint_writes WHERE thread_id = %s AND checkpoint_id >= %s", (t, first))
            conn.execute("UPDATE ops.agent_run SET status = 'queued', final_status = NULL, result = NULL, "
                         "approval_state = 'not_applicable' WHERE id = %s", (run_id,))
        c.portal.call(c.app.state.runner.enqueue, run_id)
        run = wait_run(c, run_id, 30)
        assert (run["status"], run["final_status"]) == ("completed", "RECOMMENDED"), run
