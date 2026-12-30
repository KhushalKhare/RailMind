"""PostgreSQL persistence of events, runs and the append-only decision history (schema ops).

Synchronous psycopg 3 with a connection pool; the async API calls it through asyncio.to_thread
(psycopg's async mode does not support the Windows Proactor event loop). Every write is one short
transaction; state transitions are conditional UPDATEs, so concurrent requests cannot both succeed.
"""
from __future__ import annotations

import hashlib
import json
import uuid

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from railmind.db.migrate import MIGRATIONS_DIR

DISRUPTION_STATUS = {"queued": "accepted", "running": "processing", "completed": "processed", "failed": "failed"}
APPROVABLE = ("RECOMMENDED", "ESCALATED_HUMAN_REVIEW")


class InvalidTransition(Exception):
    pass


class DuplicateConflict(Exception):
    pass


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def sha256(obj) -> str:
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


_RUN_COLS = ("r.id, r.disruption_id, r.thread_id, r.status, r.final_status, r.approval_state, r.llm_mode, "
             "r.input_text, r.attempt, r.result, r.metrics, r.trace_id, r.error, r.created_at, r.started_at, "
             "r.finished_at")


class Repository:
    def __init__(self, url: str, min_size: int = 1, max_size: int = 8):
        self.url = url
        self.pool = ConnectionPool(url, min_size=min_size, max_size=max_size, open=False,
                                   check=ConnectionPool.check_connection,      # replace dead connections (BUG-018)
                                   kwargs={"row_factory": dict_row})

    def open(self) -> None:
        self.pool.open(wait=False)

    def close(self) -> None:
        self.pool.close()

    # ---------------------------------------------------------------- events
    def create_event_and_run(self, event: dict, *, llm_mode: str, input_text: str) -> tuple[bool, dict]:
        """(created, disruption). Same event_id + same payload -> (False, existing); a different payload
        raises DuplicateConflict. Race-safe: the unique constraint decides (ON CONFLICT DO NOTHING)."""
        digest = sha256(event)
        with self.pool.connection() as conn, conn.transaction():
            row = conn.execute(
                "INSERT INTO ops.disruption_event (id, event_id, source, payload, payload_sha256) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (event_id) DO NOTHING RETURNING id",
                (uuid.uuid4(), event["event_id"], event["source"], json.dumps(event), digest)).fetchone()
            if row is not None:
                conn.execute("INSERT INTO ops.agent_run (id, disruption_id, thread_id, llm_mode, input_text) "
                             "VALUES (%s, %s, %s, %s, %s)",
                             (uuid.uuid4(), row["id"], "thr_" + uuid.uuid4().hex[:16], llm_mode, input_text))
                created = True
            else:
                existing = conn.execute("SELECT payload_sha256 FROM ops.disruption_event WHERE event_id = %s",
                                        (event["event_id"],)).fetchone()
                if existing["payload_sha256"] != digest:
                    raise DuplicateConflict(event["event_id"])
                created = False
            d = self._disruptions(conn, "WHERE e.event_id = %s", (event["event_id"],))[0]
        return created, d

    @staticmethod
    def _disruptions(conn, where: str, params: tuple, tail: str = "") -> list[dict]:
        rows = conn.execute(
            "SELECT e.id, e.event_id, e.source, e.data_class, e.payload, e.created_at, r.id AS run_id, "
            f"r.status AS run_status FROM ops.disruption_event e JOIN ops.agent_run r ON r.disruption_id = e.id "
            f"{where} ORDER BY e.created_at DESC, e.id {tail}", params).fetchall()
        return [{"id": str(r["id"]), "event_id": r["event_id"], "source": r["source"], "data_class": r["data_class"],
                 "event": r["payload"], "status": DISRUPTION_STATUS[r["run_status"]], "run_id": str(r["run_id"]),
                 "created_at": r["created_at"]} for r in rows]

    def list_disruptions(self, limit: int, offset: int) -> tuple[list[dict], int]:
        with self.pool.connection() as conn:
            total = conn.execute("SELECT count(*) AS n FROM ops.disruption_event").fetchone()["n"]
            return self._disruptions(conn, "", (limit, offset), "LIMIT %s OFFSET %s"), total

    def get_disruption(self, disruption_id: str) -> dict | None:
        with self.pool.connection() as conn:
            rows = self._disruptions(conn, "WHERE e.id = %s", (disruption_id,))
        return rows[0] if rows else None

    def get_event_payload(self, run_id: str) -> dict:
        with self.pool.connection() as conn:
            return conn.execute("SELECT e.payload FROM ops.disruption_event e JOIN ops.agent_run r "
                                "ON r.disruption_id = e.id WHERE r.id = %s", (run_id,)).fetchone()["payload"]

    # ---------------------------------------------------------------- runs
    def get_run(self, run_id: str) -> dict | None:
        with self.pool.connection() as conn:
            run = conn.execute(f"SELECT {_RUN_COLS} FROM ops.agent_run r WHERE r.id = %s", (run_id,)).fetchone()
            if run is None:
                return None
            run["decisions"] = conn.execute(
                "SELECT id, run_id, decision, operator, comment, recommendation_sha256, decided_at "
                "FROM ops.approval_decision WHERE run_id = %s ORDER BY decided_at, id", (run_id,)).fetchall()
        return run

    def claim_run(self, run_id: str) -> dict | None:
        with self.pool.connection() as conn:
            return conn.execute(
                "UPDATE ops.agent_run r SET status = 'running', started_at = now(), updated_at = now() "
                f"WHERE r.id = %s AND r.status = 'queued' RETURNING {_RUN_COLS}", (run_id,)).fetchone()

    def release_run(self, run_id: str) -> None:
        """Give an interrupted run back to the queue (only for a run this process claimed)."""
        with self.pool.connection() as conn:
            conn.execute("UPDATE ops.agent_run SET status = 'queued', updated_at = now() "
                         "WHERE id = %s AND status = 'running'", (run_id,))

    def finish_run(self, run_id: str, *, final_status: str, result: dict, metrics: dict | None,
                   trace_id: str | None) -> None:
        approval = "pending" if final_status in APPROVABLE else "not_applicable"
        with self.pool.connection() as conn:
            conn.execute("UPDATE ops.agent_run SET status = 'completed', final_status = %s, approval_state = %s, "
                         "result = %s, metrics = %s, trace_id = %s, error = NULL, finished_at = now(), "
                         "updated_at = now() WHERE id = %s AND status = 'running'",
                         (final_status, approval, json.dumps(result), json.dumps(metrics) if metrics else None,
                          trace_id, run_id))

    def fail_run(self, run_id: str, *, code: str, message: str, trace_id: str | None) -> None:
        with self.pool.connection() as conn:
            conn.execute("UPDATE ops.agent_run SET status = 'failed', error = %s, trace_id = COALESCE(%s, trace_id), "
                         "finished_at = now(), updated_at = now() WHERE id = %s AND status = 'running'",
                         (json.dumps({"code": code, "message": message}), trace_id, run_id))

    def resume_run(self, run_id: str, answer: str) -> dict | None:
        with self.pool.connection() as conn:
            return conn.execute(
                "UPDATE ops.agent_run r SET status = 'queued', final_status = NULL, approval_state = 'not_applicable', "
                "attempt = attempt + 1, input_text = %s, result = NULL, metrics = NULL, error = NULL, "
                "started_at = NULL, finished_at = NULL, updated_at = now() "
                f"WHERE r.id = %s AND r.status = 'completed' AND r.final_status = 'NEEDS_CLARIFICATION' RETURNING {_RUN_COLS}",
                (answer, run_id)).fetchone()

    def decide(self, run_id: str, decision: str, operator: str, comment: str | None) -> dict:
        """Record one final human decision (approved | rejected) in the same transaction as the state change."""
        with self.pool.connection() as conn, conn.transaction():
            run = conn.execute("SELECT status, final_status, approval_state, result FROM ops.agent_run "
                               "WHERE id = %s FOR UPDATE", (run_id,)).fetchone()
            if run is None:
                raise LookupError(run_id)
            if run["approval_state"] != "pending":
                raise InvalidTransition(f"approval_state is {run['approval_state']}, not pending")
            if decision == "approved" and run["final_status"] != "RECOMMENDED":
                raise InvalidTransition(f"only a verified RECOMMENDED result can be approved "
                                        f"(final_status {run['final_status']})")
            result = run["result"] or {}
            subject = result.get("recommendation") if run["final_status"] == "RECOMMENDED" else result
            conn.execute("UPDATE ops.agent_run SET approval_state = %s, updated_at = now() WHERE id = %s",
                         (decision, run_id))
            return conn.execute(
                "INSERT INTO ops.approval_decision (id, run_id, decision, operator, comment, recommendation_sha256) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, run_id, decision, operator, comment, "
                "recommendation_sha256, decided_at",
                (uuid.uuid4(), run_id, decision, operator, comment, sha256(subject))).fetchone()

    def recover_open_runs(self) -> list[str]:
        """Crash recovery: runs left running go back to queued; returns all queued run ids, oldest first."""
        with self.pool.connection() as conn:
            conn.execute("UPDATE ops.agent_run SET status = 'queued', updated_at = now() WHERE status = 'running'")
            return [str(r["id"]) for r in conn.execute(
                "SELECT id FROM ops.agent_run WHERE status = 'queued' ORDER BY created_at, id").fetchall()]

    # ---------------------------------------------------------------- readiness and dataset
    def active_validity(self):
        with self.pool.connection() as conn:
            return conn.execute("SELECT d.validity_start, d.validity_end FROM railmind.active_dataset a "
                                "JOIN railmind.dataset_version d ON d.dataset_id = a.dataset_id").fetchone()

    def unknown_stations(self, names: list[str]) -> list[str]:
        """Names with no stop in the active dataset, matched as resolve_station does (substring, case
        ignored, 'Hauptbahnhof' = 'Hbf'). Ambiguous names are known: the agent asks which one is meant."""
        unknown = []
        with self.pool.connection() as conn:
            for name in dict.fromkeys(names):
                esc = name.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
                pats = [f"%{esc}%", f"%{esc.replace('Hauptbahnhof', 'Hbf').replace('hauptbahnhof', 'Hbf')}%"]
                if not conn.execute("SELECT EXISTS (SELECT 1 FROM gtfs.stops s JOIN railmind.active_dataset a "
                                    "ON a.dataset_id = s.dataset_id WHERE s.stop_name ILIKE ANY(%s)) AS ok",
                                    (pats,)).fetchone()["ok"]:
                    unknown.append(name)
        return unknown

    def open_run_count(self) -> int:
        with self.pool.connection() as conn:
            return conn.execute("SELECT count(*) AS n FROM ops.agent_run "
                                "WHERE status IN ('queued', 'running')").fetchone()["n"]

    def ready_checks(self) -> dict:
        checks = {"database": False, "migrations": False, "checkpointer": False, "dataset": False}
        try:
            with self.pool.connection(timeout=3) as conn:
                conn.execute("SELECT 1")
                checks["database"] = True
                on_disk = {p.name for p in MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql")}
                applied = {r["filename"] for r in conn.execute(
                    "SELECT filename FROM railmind.schema_migrations").fetchall()} \
                    if conn.execute("SELECT to_regclass('railmind.schema_migrations') AS t").fetchone()["t"] else set()
                checks["migrations"] = on_disk <= applied
                checks["checkpointer"] = bool(conn.execute(
                    "SELECT to_regclass('checkpoint.checkpoints') IS NOT NULL AND "
                    "to_regclass('checkpoint.checkpoint_migrations') IS NOT NULL AS ok").fetchone()["ok"])
                if conn.execute("SELECT to_regclass('railmind.active_dataset') AS t").fetchone()["t"]:
                    checks["dataset"] = conn.execute("SELECT count(*) AS n FROM railmind.active_dataset"
                                                     ).fetchone()["n"] > 0
        except Exception:
            pass
        return checks
