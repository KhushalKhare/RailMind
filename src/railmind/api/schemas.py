"""Pydantic request/response models of the RailMind API (docs/API_CONTRACT.md v1).

Inputs forbid extra fields. Every disruption is SIMULATED; passenger numbers are SYNTHETIC; timetable
data is REAL (pinned GTFS dataset). An approval records a decision only.
"""
from __future__ import annotations

import datetime as dt
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from railmind.api.guardrails import agent_text, clean_text

FinalStatus = Literal["RECOMMENDED", "ESCALATED_HUMAN_REVIEW", "NEEDS_CLARIFICATION", "UNKNOWN", "ERROR",
                      "LIMIT_REACHED", "INVALID_INPUT"]
RunStatus = Literal["queued", "running", "completed", "failed"]
ApprovalState = Literal["not_applicable", "pending", "approved", "rejected"]
DECISION_NOTE = "Decision recorded only. No railway operation was executed."

# Station names go into the agent request text: letters (any script), digits, space and . , ' ( ) / -
_NAME = r"^[\w .,'()/-]+$"
# guardrails.py: AgentText reaches the LLM (phrase-screened); StoredText is only stored and displayed
AgentText = Annotated[str, AfterValidator(agent_text)]
StoredText = Annotated[str, AfterValidator(lambda v: clean_text(v, multiline=True))]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class DisruptionEventIn(_In):
    """A SIMULATED disruption event (never observed railway data)."""
    event_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$",
                          description="Client idempotency key")
    source: Literal["simulator", "operator"]
    service_date: dt.date = Field(description="Must be covered by the active timetable dataset")
    origin: AgentText = Field(min_length=1, max_length=80, pattern=_NAME, description="Station name")
    destination: AgentText = Field(min_length=1, max_length=80, pattern=_NAME, description="Station name")
    departure_time: str = Field(pattern=r"^([0-3][0-9]|4[0-7]):[0-5][0-9]$",
                                description="Scheduled departure at origin, HH:MM (GTFS hours 00..47)")
    line: str | None = Field(None, min_length=1, max_length=16, pattern=r"^[A-Za-z0-9 ]+$")
    kind: Literal["delay", "cancellation"]
    delay_min: int | None = Field(None, ge=1, le=240, description="Required for a delay; null for a cancellation")

    @model_validator(mode="after")
    def _delay_rule(self) -> "DisruptionEventIn":
        if self.kind == "delay" and self.delay_min is None:
            raise ValueError("delay_min is required for kind 'delay'")
        if self.kind == "cancellation" and self.delay_min is not None:
            raise ValueError("delay_min must be null or absent for kind 'cancellation'")
        return self


class ApprovalIn(_In):
    operator: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._ -]+$")
    comment: StoredText | None = Field(None, max_length=500)


class ResumeIn(_In):
    answer: AgentText = Field(min_length=1, max_length=500,
                        description="The operator's answer to the clarification question")


# ------------------------------------------------------------------ responses
class ErrorBody(BaseModel):
    code: str
    message: str
    request_id: str
    details: list[Any] | None = None


class ErrorOut(BaseModel):
    error: ErrorBody


class DisruptionOut(BaseModel):
    id: str
    event_id: str
    source: Literal["simulator", "operator"]
    data_class: Literal["simulated"] = "simulated"
    event: DisruptionEventIn
    status: Literal["accepted", "processing", "processed", "failed"]
    run_id: str
    created_at: dt.datetime


class DisruptionList(BaseModel):
    items: list[DisruptionOut]
    total: int


class RunMetrics(BaseModel):
    llm_calls: int
    tool_calls: int
    tokens_total: int = Field(description="Provider-reported tokens; 0 in mock mode (scripted, not measured)")
    latency_ms: float = Field(description="Measured end-to-end latency of the agent turn")
    estimated_cost_usd: float = Field(description="Estimated at list price; 0.0 in mock mode")


class RunError(BaseModel):
    code: str
    message: str


class ApprovalDecisionOut(BaseModel):
    id: str
    run_id: str
    decision: Literal["approved", "rejected"]
    operator: str
    comment: str | None
    recommendation_sha256: str
    decided_at: dt.datetime
    note: str = DECISION_NOTE


class RunOut(BaseModel):
    id: str
    disruption_id: str
    thread_id: str
    status: RunStatus
    final_status: FinalStatus | None
    approval_state: ApprovalState
    llm_mode: Literal["mock", "groq"]
    trace_id: str | None
    attempt: int
    metrics: RunMetrics | None
    error: RunError | None
    decisions: list[ApprovalDecisionOut]
    created_at: dt.datetime
    started_at: dt.datetime | None
    finished_at: dt.datetime | None


class DisruptionSummary(BaseModel):
    kind: Literal["delay", "cancellation"]
    delay_min: int | None
    trip_id: str
    line: str | None
    from_station: str | None
    scheduled_departure: str | None


class AffectedConnections(BaseModel):
    missed_connections_count: int | None
    items: list[dict[str, Any]] = Field(description="As reported by the find_affected_connections tool")


class StrategyOut(BaseModel):
    strategy: str
    name: str
    applicable: bool
    reason: str | None = None
    total_passenger_hours: float | None = None
    stranded_passengers: int | None = None
    average_delay_min: float | None = None
    affected_passengers: int | None = None
    improvement_vs_A_passenger_hours: float | None = None
    rank: int | None = Field(None, description="1 = best (fewest stranded, then fewest passenger-hours)")


class JourneyLeg(BaseModel):
    trip_id: str
    line: str | None
    from_: str = Field(alias="from")
    to: str
    dep: str
    arr: str
    model_config = ConfigDict(populate_by_name=True)


class JourneyOut(BaseModel):
    departure: str
    arrival: str
    legs: list[JourneyLeg]


class VerificationSummary(BaseModel):
    verdict: Literal["PASS", "FAIL", "UNKNOWN"]
    checks_passed: int
    checks_total: int


class RecommendationOut(BaseModel):
    strategy: str
    name: str
    journey: JourneyOut
    passenger_hours_saved_vs_A: float | None = Field(description="SIMULATED with SYNTHETIC demand")
    verification: VerificationSummary


class CheckOut(BaseModel):
    check: str
    verdict: Literal["PASS", "FAIL", "UNKNOWN"]
    detail: str


class VerificationOut(BaseModel):
    verdict: Literal["PASS", "FAIL", "UNKNOWN"]
    checks: list[CheckOut]


class RouteStop(BaseModel):
    station_id: str
    name: str
    lat: float
    lon: float
    arrival: str | None = Field(description="Scheduled timetable time HH:MM (REAL; hours may exceed 23)")
    departure: str | None = Field(description="Scheduled timetable time HH:MM (REAL; hours may exceed 23)")


class RouteOut(BaseModel):
    label: str
    stops: list[RouteStop]


class AlternativeRouteOut(RouteOut):
    journey_id: str


class RoutesOut(BaseModel):
    original: RouteOut | None
    recommended: RouteOut | None
    alternatives: list[AlternativeRouteOut]


class Clarification(BaseModel):
    question: str


class RunResultOut(BaseModel):
    run_id: str
    final_status: FinalStatus
    llm_mode: Literal["mock", "groq"]
    data_labels: dict[str, str]
    disruption: DisruptionSummary | None
    affected_connections: AffectedConnections | None
    strategies: list[StrategyOut]
    recommendation: RecommendationOut | None
    verification: VerificationOut | None
    routes: RoutesOut
    clarification: Clarification | None
    message: str | None


class HealthOut(BaseModel):
    status: Literal["ok"] = "ok"


class ReadyChecks(BaseModel):
    database: bool
    migrations: bool
    checkpointer: bool
    dataset: bool


class ReadyOut(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: ReadyChecks
    llm_mode: Literal["mock", "groq"]
    error: ErrorBody | None = Field(None, description="Present (code NOT_READY) when status is not_ready")
