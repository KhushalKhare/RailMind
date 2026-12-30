"""FastAPI application factory (docs/API_CONTRACT.md v1).

Every disruption is SIMULATED input. Approval records a human decision only: nothing is executed on a
railway. The agent and deterministic backend are reused unchanged (see runner.py).
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from railmind import tracing
from railmind.api.errors import ApiError, RequestContextMiddleware, envelope, install_handlers, request_id_of
from railmind.api.repository import DuplicateConflict, InvalidTransition, Repository
from railmind.api.schemas import (DECISION_NOTE, ApprovalDecisionOut, ApprovalIn, DisruptionEventIn, DisruptionList,
                                  DisruptionOut, ErrorOut, HealthOut, ReadyOut, ResumeIn, RunOut, RunResultOut)
from railmind.api.settings import CORS_ORIGINS, ApiSettings
from railmind.config import PROJECT_ROOT
from railmind.observability import enable_persistent_metrics

log = logging.getLogger("railmind.api")
ERRORS = {s: {"model": ErrorOut} for s in (401, 404, 409, 413, 422, 429, 500)}


def request_text(e: dict) -> str:
    """Deterministic agent request built from the structured, validated event."""
    line = f" (line {e['line']})" if e.get("line") else ""
    what = f"is delayed by {e['delay_min']} minutes" if e["kind"] == "delay" else "is cancelled"
    return (f"The {e['departure_time']} train from {e['origin']}{line} {what}. "
            f"Find a recovery strategy for passengers travelling to {e['destination']}.")


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ApiError(404, "NOT_FOUND", "not found") from None


def _run_out(run: dict) -> dict:
    return {"id": str(run["id"]), "disruption_id": str(run["disruption_id"]), "thread_id": run["thread_id"],
            "status": run["status"], "final_status": run["final_status"], "approval_state": run["approval_state"],
            "llm_mode": run["llm_mode"], "trace_id": run["trace_id"], "attempt": run["attempt"],
            "metrics": run["metrics"], "error": run["error"],
            "decisions": [_decision_out(d) for d in run.get("decisions", [])],
            "created_at": run["created_at"], "started_at": run["started_at"], "finished_at": run["finished_at"]}


def _decision_out(d: dict) -> dict:
    return {**{k: str(v) if k in ("id", "run_id") else v for k, v in d.items()}, "note": DECISION_NOTE}


def create_app(settings: ApiSettings | None = None, *, execute=None) -> FastAPI:
    settings = settings or ApiSettings.from_env()
    # before anything imports prometheus_client (agent modules are imported lazily by the runner)
    enable_persistent_metrics(PROJECT_ROOT / settings.metrics_dir if settings.metrics_dir else None)
    repo = Repository(settings.database_url, max_size=settings.max_concurrent_runs + 6)
    state: dict = {"runner": None, "bootstrapped": False}

    def bootstrap() -> list[str]:
        """Checkpointer tables (schema checkpoint) and crash recovery. Needs migrations applied."""
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        if not repo.ready_checks()["migrations"]:
            raise RuntimeError("migrations not applied")
        with repo.pool.connection() as conn:
            conn.execute("CREATE SCHEMA IF NOT EXISTS checkpoint")
        pool = ConnectionPool(settings.database_url, min_size=1, max_size=settings.max_concurrent_runs + 2,
                              open=True, check=ConnectionPool.check_connection, kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row,
                                                 "options": "-c search_path=checkpoint"})
        saver = PostgresSaver(pool)
        saver.setup()
        state["cp_pool"], state["runner"].checkpointer = pool, saver
        return repo.recover_open_runs()

    async def bootstrap_loop():
        while True:
            try:
                for run_id in await asyncio.to_thread(bootstrap):
                    state["runner"].enqueue(run_id)
                state["bootstrapped"] = True
                state["runner"].start()
                return
            except Exception as exc:
                log.warning("API bootstrap waiting (%s); retrying", type(exc).__name__)
                await asyncio.sleep(settings.bootstrap_retry_s)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.tracing:
            tracing.init_tracing("railmind-api")
        repo.open()
        from railmind.api.runner import Runner
        state["runner"] = app.state.runner = Runner(settings, repo, execute=execute)
        task = asyncio.create_task(bootstrap_loop())
        try:
            yield
        finally:
            task.cancel()
            await state["runner"].stop()
            if state.get("cp_pool"):
                state["cp_pool"].close()
            repo.close()
            tracing.shutdown()

    app = FastAPI(title="RailMind API", version="1.0.0", lifespan=lifespan,
                  description="Decision support for SIMULATED railway disruptions (Hannover–Wolfsburg corridor). "
                              "Approval records a decision only; no railway operation is executed.")
    app.state.repo, app.state.settings = repo, settings
    install_handlers(app)
    app.add_middleware(CORSMiddleware, allow_origins=list(CORS_ORIGINS), allow_methods=["GET", "POST"],
                       allow_headers=["Content-Type", "X-Request-ID"], expose_headers=["X-Request-ID"])
    app.add_middleware(RequestContextMiddleware, max_body_bytes=settings.max_body_bytes)

    async def require_key(request: Request):
        given = request.headers.get("x-api-key", "")
        if not hmac.compare_digest(given.encode(), settings.api_key.encode()):
            raise ApiError(401, "UNAUTHORIZED", "missing or invalid API key")

    async def require_capacity():
        """Bound queued + running agent runs: each one costs LLM tokens in groq mode."""
        if await asyncio.to_thread(repo.open_run_count) >= settings.max_open_runs:
            raise ApiError(429, "TOO_MANY_RUNS", "too many runs are queued or running; retry later")

    api = APIRouter(prefix="/api/v1", dependencies=[Depends(require_key)], responses=ERRORS)

    @api.post("/disruptions", response_model=DisruptionOut, status_code=202,
              responses={200: {"model": DisruptionOut, "description": "Idempotent replay of the same event"}})
    async def post_disruption(event: DisruptionEventIn):
        validity = await asyncio.to_thread(repo.active_validity)
        if validity is None:
            raise ApiError(503, "NOT_READY", "no active timetable dataset")
        lo, hi = validity["validity_start"], validity["validity_end"]
        if not lo <= event.service_date <= hi:
            raise ApiError(422, "VALIDATION_ERROR", "request validation failed",
                           [{"loc": ["body", "service_date"], "msg": f"outside the timetable validity {lo}..{hi}",
                             "type": "value_error"}])
        unknown = await asyncio.to_thread(repo.unknown_stations, [event.origin, event.destination])
        if unknown:
            raise ApiError(422, "VALIDATION_ERROR", "request validation failed",
                           [{"loc": ["body", f], "msg": "no such station in the active timetable",
                             "type": "value_error"} for f in ("origin", "destination")
                            if getattr(event, f) in unknown])
        await require_capacity()
        payload = event.model_dump(mode="json")
        try:
            created, d = await asyncio.to_thread(repo.create_event_and_run, payload, llm_mode=settings.llm_mode,
                                                 input_text=request_text(payload))
        except DuplicateConflict:
            raise ApiError(409, "DUPLICATE_EVENT_CONFLICT",
                           "event_id already used with a different payload") from None
        if created:
            state["runner"].enqueue(d["run_id"])
            return JSONResponse(DisruptionOut(**d).model_dump(mode="json"), status_code=202)
        return JSONResponse(DisruptionOut(**d).model_dump(mode="json"), status_code=200)

    @api.get("/disruptions", response_model=DisruptionList)
    async def list_disruptions(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        items, total = await asyncio.to_thread(repo.list_disruptions, limit, offset)
        return {"items": items, "total": total}

    @api.get("/disruptions/{disruption_id}", response_model=DisruptionOut)
    async def get_disruption(disruption_id: str):
        d = await asyncio.to_thread(repo.get_disruption, _uuid(disruption_id))
        if d is None:
            raise ApiError(404, "NOT_FOUND", "disruption not found")
        return d

    async def _run(run_id: str) -> dict:
        run = await asyncio.to_thread(repo.get_run, _uuid(run_id))
        if run is None:
            raise ApiError(404, "NOT_FOUND", "run not found")
        return run

    @api.get("/runs/{run_id}", response_model=RunOut)
    async def get_run(run_id: str):
        return _run_out(await _run(run_id))

    @api.get("/runs/{run_id}/result", response_model=RunResultOut, response_model_by_alias=True)
    async def get_result(run_id: str):
        run = await _run(run_id)
        if run["status"] != "completed" or run["result"] is None:
            raise ApiError(409, "INVALID_STATE_TRANSITION", f"run is {run['status']}; the result is not available")
        return JSONResponse(RunResultOut(**run["result"]).model_dump(mode="json", by_alias=True))

    @api.post("/runs/{run_id}/resume", response_model=RunOut, status_code=202)
    async def resume(run_id: str, body: ResumeIn):
        await _run(run_id)
        await require_capacity()
        run = await asyncio.to_thread(repo.resume_run, _uuid(run_id), body.answer)
        if run is None:
            raise ApiError(409, "INVALID_STATE_TRANSITION", "only a completed NEEDS_CLARIFICATION run can be resumed")
        state["runner"].enqueue(str(run["id"]))
        return _run_out({**run, "decisions": []})

    async def _decide(run_id: str, decision: str, body: ApprovalIn) -> JSONResponse:
        await _run(run_id)
        try:
            d = await asyncio.to_thread(repo.decide, _uuid(run_id), decision, body.operator, body.comment)
        except InvalidTransition as exc:
            raise ApiError(409, "INVALID_STATE_TRANSITION", str(exc)) from None
        return JSONResponse(ApprovalDecisionOut(**_decision_out(d)).model_dump(mode="json"), status_code=201)

    @api.post("/runs/{run_id}/approve", response_model=ApprovalDecisionOut, status_code=201)
    async def approve(run_id: str, body: ApprovalIn):
        return await _decide(run_id, "approved", body)

    @api.post("/runs/{run_id}/reject", response_model=ApprovalDecisionOut, status_code=201)
    async def reject(run_id: str, body: ApprovalIn):
        return await _decide(run_id, "rejected", body)

    app.include_router(api)

    @app.get("/health", response_model=HealthOut)
    async def health():
        return {"status": "ok"}

    @app.get("/ready", response_model=ReadyOut, responses={503: {"model": ReadyOut}})
    async def ready(request: Request):
        checks = await asyncio.to_thread(repo.ready_checks)
        ok = all(checks.values()) and state["bootstrapped"]
        body = {"status": "ready" if ok else "not_ready", "checks": checks, "llm_mode": settings.llm_mode,
                "error": None if ok else {"code": "NOT_READY", "message": "service not ready",
                                          "request_id": request_id_of(request), "details": None}}
        return JSONResponse(body, status_code=200 if ok else 503)

    return app


__all__ = ["create_app", "request_text", "envelope"]
