"""Background agent execution with bounded concurrency (asyncio queue + N workers + to_thread).

Each run reuses the existing LangGraph agent unchanged: build_graph(...) with the persistent Postgres
checkpointer and run_turn(...) on the run's thread. A run interrupted mid-turn (process crash) is
continued from its last checkpoint instead of being restarted. A run interrupted by a database error is
retried by this process once the database answers again. No Celery/Redis: one process, bounded
by RAILMIND_API_MAX_CONCURRENT_RUNS.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time

import psycopg
from psycopg_pool import PoolClosed, PoolTimeout

from railmind import tracing
from railmind.tools.base import connection_errors_raised

log = logging.getLogger("railmind.api")


MAX_INTERRUPTED = 3          # executions of one run that a database error may interrupt


class DatabaseInterrupted(Exception):
    """The database failed while a run was handled: the run is retried, it did not fail (BUG-018)."""


def is_database_error(exc: BaseException | None) -> bool:
    while exc is not None:
        if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError, PoolTimeout, PoolClosed)):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class Runner:
    def __init__(self, settings, repo, checkpointer=None, execute=None):
        self.settings, self.repo, self.checkpointer = settings, repo, checkpointer
        self.execute = execute or self._execute
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self._pending: set[str] = set()
        self._workers: list[asyncio.Task] = []
        self._retries: set[asyncio.Task] = set()
        self._interrupted: dict[str, int] = {}      # run id -> executions interrupted by a database error
        self._unsaved: dict[str, dict] = {}         # run id -> finished outcome that could not be saved yet
        self.retry_delay_s, self.retry_delay_max_s = 1.0, 15.0
        self.running = 0
        self.max_running_seen = 0

    def enqueue(self, run_id: str) -> None:
        if run_id not in self._pending:
            self._pending.add(run_id)
            self.queue.put_nowait(run_id)

    def start(self) -> None:
        self._workers = [asyncio.create_task(self._worker(), name=f"railmind-run-{i}")
                         for i in range(self.settings.max_concurrent_runs)]

    async def stop(self) -> None:
        tasks = [*self._workers, *self._retries]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _worker(self) -> None:
        while True:
            run_id = await self.queue.get()
            self.running += 1
            self.max_running_seen = max(self.max_running_seen, self.running)
            done = True
            try:
                await asyncio.to_thread(self.process, run_id)
            except DatabaseInterrupted:
                done = False                               # stays pending until the retry has settled it
                task = asyncio.create_task(self._retry(run_id), name=f"railmind-retry-{run_id}")
                self._retries.add(task)
                task.add_done_callback(self._retries.discard)
            except Exception as exc:                       # never kill the worker
                log.error("run %s: worker error %s", run_id, type(exc).__name__)
            finally:
                self.running -= 1
                if done:
                    self._forget(run_id)
                self.queue.task_done()

    def _forget(self, run_id: str) -> None:
        self._pending.discard(run_id)
        self._interrupted.pop(run_id, None)
        self._unsaved.pop(run_id, None)

    async def _retry(self, run_id: str) -> None:
        """Wait until the database answers again, then save the outcome or queue the run again.
        Runs outside the workers, so an outage does not block them."""
        delay = self.retry_delay_s
        while True:
            await asyncio.sleep(delay)
            try:
                again = await asyncio.to_thread(self._settle, run_id)
            except Exception as exc:
                if is_database_error(exc):
                    delay = min(delay * 2, self.retry_delay_max_s)
                    continue
                log.error("run %s: retry error %s", run_id, type(exc).__name__)
                again = False
            if again:
                self.queue.put_nowait(run_id)
            else:
                self._forget(run_id)
            return

    def _settle(self, run_id: str) -> bool:
        """True if the run must be executed (again)."""
        if run_id in self._unsaved:
            self.repo.finish_run(run_id, **self._unsaved[run_id])
            return False
        if self._interrupted.get(run_id, 0) >= MAX_INTERRUPTED:
            self.repo.fail_run(run_id, code="DATABASE_UNAVAILABLE", trace_id=None,
                               message=f"the database interrupted this run {MAX_INTERRUPTED} times")
            return False
        self.repo.release_run(run_id)
        return True

    def process(self, run_id: str) -> None:
        claimed, trace_id = False, None
        try:
            run = self.repo.claim_run(run_id)
            if run is None:                                # already taken or no longer queued
                return
            claimed = True
            event = self.repo.get_event_payload(run_id)
            with tracing.span("railmind.api.run", **{"railmind.attempt": run["attempt"],
                                                     "railmind.llm_mode": run["llm_mode"]}):
                trace_id = tracing.current_trace_id()
                with connection_errors_raised():
                    final_status, result, metrics, tid = self.execute(run, event)
            self._unsaved[run_id] = dict(final_status=final_status, result=result, metrics=metrics,
                                         trace_id=tid or trace_id)
            self.repo.finish_run(run_id, **self._unsaved[run_id])
        except Exception as exc:
            if is_database_error(exc):
                if claimed and run_id not in self._unsaved:
                    self._interrupted[run_id] = self._interrupted.get(run_id, 0) + 1
                log.warning("run %s interrupted by the database (%s); will retry", run_id, type(exc).__name__)
                raise DatabaseInterrupted(run_id) from exc
            log.error("run %s failed: %s", run_id, type(exc).__name__)
            self._unsaved.pop(run_id, None)
            try:
                self.repo.fail_run(run_id, code="AGENT_ERROR", trace_id=trace_id,
                                   message=f"agent execution failed ({type(exc).__name__})")
            except Exception as exc2:
                if is_database_error(exc2):
                    raise DatabaseInterrupted(run_id) from exc2
                raise

    # ---------------------------------------------------------------- default execution
    def _execute(self, run: dict, event: dict):
        from railmind.agent.graph import build_graph, run_turn
        from railmind.agent.request_check import RequestedEvent
        from railmind.api.mock_llm import make_llm
        from railmind.api.results import build_result

        s = self.settings
        answer = run["input_text"] if run["attempt"] > 1 else None
        llm = make_llm(s, event, answer)
        requested = RequestedEvent(**{k: event.get(k) for k in ("kind", "delay_min", "origin", "destination",
                                                                "departure_time", "line")}, clarification=answer)
        graph = build_graph(llm, s.database_url, checkpointer=self.checkpointer, requested=requested)
        config = {"configurable": {"thread_id": run["thread_id"]}, "recursion_limit": 80}
        snap = graph.get_state(config)
        # interrupted mid-turn: continue from the checkpoint. At __start__ only the input was saved and nothing
        # ran yet: start the turn normally, because update_state would replace that input (BUG-019).
        if snap.next and snap.next != ("__start__",):
            graph.update_state(config, {"started_at": time.time()})
            t0 = time.perf_counter()
            st = graph.invoke(None, config)
            ans = dict(st.get("final_answer") or {"final_status": st.get("final_status") or "ERROR"})
            ans["metrics"] = {"llm_calls": st.get("llm_calls", 0), "tool_calls": st.get("tool_calls", 0),
                              "token_usage": {"total": (st.get("token_usage") or {}).get("total", 0)},
                              "latency_ms": {"end_to_end": round((time.perf_counter() - t0) * 1000, 1)},
                              "estimated_cost": {"usd": 0.0}}
            ans["trace_id"] = tracing.current_trace_id()
        else:
            secrets = [s.groq_api_key] if s.llm_mode == "groq" and s.groq_api_key else []
            from railmind.api.guardrails import as_operator_data
            text = as_operator_data(run["input_text"]) if answer is not None else run["input_text"]
            ans = run_turn(graph, llm, s.database_url, text,
                           service_date=dt.date.fromisoformat(event["service_date"]), thread_id=run["thread_id"],
                           secrets=secrets, log_path=s.run_log_path,
                           log_extra={"api_run_id": str(run["id"]), "llm_mode": s.llm_mode})
        values = graph.get_state(config).values or {}
        final_status = ans.get("final_status") or "ERROR"
        with self.repo.pool.connection() as conn:
            result = build_result(conn, str(run["id"]), s.llm_mode, ans, values)
        m = ans.get("metrics") or {}
        mock = s.llm_mode == "mock"
        metrics = None if not m else {
            "llm_calls": m.get("llm_calls", 0), "tool_calls": m.get("tool_calls", 0),
            "tokens_total": 0 if mock else (m.get("token_usage") or {}).get("total", 0),
            "latency_ms": (m.get("latency_ms") or {}).get("end_to_end", 0.0),
            "estimated_cost_usd": 0.0 if mock else ((m.get("estimated_cost") or {}).get("usd") or 0.0)}
        return final_status, result, metrics, ans.get("trace_id")
