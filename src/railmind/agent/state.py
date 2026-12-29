"""LangGraph state. Only `messages` has a reducer (append); every other key is replaced on update."""
from __future__ import annotations

import operator
from typing import Annotated, TypedDict


class AgentState(TypedDict, total=False):
    request_id: str
    thread_id: str
    dataset_id: int
    service_date: str                       # ISO date, validated against the dataset at request start
    disruption: dict | None                 # Disruption.model_dump(), set by define_disruption (simulated)
    context: dict | None                    # resolved origin/destination ids + scheduled departure (composites)
    messages: Annotated[list[dict], operator.add]
    tool_results: dict[str, dict]           # result_id -> ToolResult (dumped)
    affected_connections: dict | None
    candidate_routes: dict[str, dict]       # journey_id -> Journey (dumped)
    simulation_results: dict[str, dict]     # result_id -> simulate_strategy data
    pending_recommendation: dict | None     # {strategy, rationale, simulation_result_id}
    recommendation: dict | None
    verification_status: str | None
    verification_report: dict | None
    retry_count: int
    replan_count: int
    nudged: bool
    llm_calls: int
    tool_calls: int
    llm_retries: int
    llm_retry_reasons: list[str]
    provider_rejections: int
    tools_called: list[str]
    trace: list[dict]                       # per tool call: tool, args, status, result_id, ms
    token_usage: dict[str, int]             # actual API usage: input, output, total
    latency: dict[str, float]               # llm_ms, tool_ms
    started_at: float
    errors: list[str]
    clarification: dict | None
    final_status: str | None
    final_answer: dict | None
