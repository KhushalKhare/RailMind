"""Single tool-calling agent as a LangGraph StateGraph.

  agent --tool calls--> tools --> agent ...                (bounded loop, model picks the tools)
    tools: submit_recommendation --> verify (mandatory, deterministic)
             verify PASS --> finalize --> END
             verify FAIL and replans < 2 --> agent (with the failure reasons)
             otherwise --> escalate (human review) --> END
    tools: request_clarification / report_unknown --> END
  Limits: 10 LLM calls, 15 tool calls, 120 s per turn; 3 invalid tool calls per run.
"""
from __future__ import annotations

import datetime as dt
import json
import time
from dataclasses import dataclass

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from railmind import tracing
from railmind.agent import metrics
from railmind.agent.llm import LLMError
from railmind.agent.prompts import NUDGE
from railmind.agent.registry import COMPOSITE_TOOLS, CONTROL_TOOLS, DEFAULT_TOOLSET, REGISTRY, summarize, tool_schemas
from railmind.agent.state import AgentState
from railmind.agent.verification import verify_submission
from railmind.agent.pricing import estimate_cost
from railmind.agent.prompts import SYSTEM_PROMPTS, prompt_version
from railmind.agent.telemetry import log_run
from railmind.recommendation import DATA_LABELS, strategy_summary
from railmind.tools.base import tool
from railmind.tools.context import InvalidServiceDate, RunContext
from railmind.tools.contracts import new_id


class TracedCheckpointer(BaseCheckpointSaver):
    """Delegating checkpointer: every call goes to the wrapped saver unchanged; checkpoint reads and
    writes are traced as railmind.checkpoint.load / railmind.checkpoint.save spans (best-effort)."""

    def __init__(self, inner: BaseCheckpointSaver):
        self.inner = inner            # not BaseCheckpointSaver.__init__: serde stays the inner saver's

    @property
    def serde(self):
        return self.inner.serde

    @serde.setter
    def serde(self, value):
        self.inner.serde = value

    @property
    def config_specs(self) -> list:
        return self.inner.config_specs

    def __getattr__(self, name):      # anything else (setup(), conn, ...) is the inner saver's
        if name == "inner":
            raise AttributeError(name)
        return getattr(self.inner, name)

    def _attrs(self, op: str) -> dict:
        return {"railmind.checkpoint.op": op, "railmind.checkpoint.backend": type(self.inner).__name__}

    def get_tuple(self, config):
        with tracing.span("railmind.checkpoint.load", **self._attrs("get_tuple")) as sp:
            tup = self.inner.get_tuple(config)
            sp.set(**{"railmind.checkpoint.found": tup is not None})
            return tup

    async def aget_tuple(self, config):
        with tracing.span("railmind.checkpoint.load", **self._attrs("get_tuple")) as sp:
            tup = await self.inner.aget_tuple(config)
            sp.set(**{"railmind.checkpoint.found": tup is not None})
            return tup

    def list(self, config, *, filter=None, before=None, limit=None):
        with tracing.detached_span("railmind.checkpoint.load", **self._attrs("list")):
            yield from self.inner.list(config, filter=filter, before=before, limit=limit)

    async def alist(self, config, *, filter=None, before=None, limit=None):
        with tracing.detached_span("railmind.checkpoint.load", **self._attrs("list")):
            async for item in self.inner.alist(config, filter=filter, before=before, limit=limit):
                yield item

    def put(self, config, checkpoint, metadata, new_versions):
        with tracing.span("railmind.checkpoint.save", **self._attrs("put")):
            return self.inner.put(config, checkpoint, metadata, new_versions)

    async def aput(self, config, checkpoint, metadata, new_versions):
        with tracing.span("railmind.checkpoint.save", **self._attrs("put")):
            return await self.inner.aput(config, checkpoint, metadata, new_versions)

    def put_writes(self, config, writes, task_id, task_path=""):
        with tracing.span("railmind.checkpoint.save", **{**self._attrs("put_writes"),
                                                         "railmind.checkpoint.writes": len(writes)}):
            return self.inner.put_writes(config, writes, task_id, task_path)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        with tracing.span("railmind.checkpoint.save", **{**self._attrs("put_writes"),
                                                         "railmind.checkpoint.writes": len(writes)}):
            return await self.inner.aput_writes(config, writes, task_id, task_path)

    def with_allowlist(self, extra_allowlist):
        inner = self.inner.with_allowlist(extra_allowlist)
        return self if inner is self.inner else TracedCheckpointer(inner)


def _delegate(name):
    def method(self, *args, **kwargs):
        return getattr(self.inner, name)(*args, **kwargs)
    method.__name__ = name
    return method


# The base class implements (or stubs) further public methods; route them to the wrapped saver.
for _name in [n for n in dir(BaseCheckpointSaver) if not n.startswith("_") and n not in vars(TracedCheckpointer)
              and n not in ("get", "aget")]:      # base get() calls the traced get_tuple()
    if callable(getattr(BaseCheckpointSaver, _name, None)):
        setattr(TracedCheckpointer, _name, _delegate(_name))


@dataclass(frozen=True)
class Limits:
    max_llm_calls: int = 10
    max_tool_calls: int = 15
    max_seconds: float = 120.0
    max_invalid_args: int = 3
    max_replans: int = 2


def build_graph(llm, url: str, limits: Limits = Limits(), checkpointer=None, toolset: str = DEFAULT_TOOLSET,
                requested=None):
    """toolset selects the tool schemas offered to the model ("optimized" composites by default,
    "granular" = Phase 3/4 architecture); every registered tool remains executable.
    requested (RequestedEvent) makes verification also check that the plan answers that event."""
    schemas = tool_schemas(toolset)
    ctx_cache: dict[tuple, RunContext] = {}

    def ctx_of(state) -> RunContext:
        key = (state["dataset_id"], state["service_date"])
        if key not in ctx_cache:
            ctx_cache[key] = RunContext.create(url, dt.date.fromisoformat(state["service_date"]),
                                               dataset_id=state["dataset_id"])
        return ctx_cache[key]

    # ------------------------------------------------------------------ nodes
    def agent(state: AgentState) -> dict:
        if state.get("llm_calls", 0) >= limits.max_llm_calls or state.get("tool_calls", 0) >= limits.max_tool_calls \
                or time.time() - state["started_at"] > limits.max_seconds:
            return {"final_status": "LIMIT_REACHED",
                    "errors": state.get("errors", []) + ["execution limit reached before a verified answer"]}
        try:
            with tracing.span("railmind.llm.call", **{"railmind.llm.round": state.get("llm_calls", 0) + 1,
                                                       "railmind.llm.model": getattr(llm, "model", None),
                                                       "railmind.toolset": toolset}) as call_span:
                resp = llm.chat(state["messages"], schemas, deadline=state["started_at"] + limits.max_seconds)
                call_span.set(**{"railmind.tokens.input": resp.input_tokens,
                                 "railmind.tokens.output": resp.output_tokens,
                                 "railmind.llm.retries": resp.retries, "railmind.llm.latency_ms": resp.latency_ms,
                                 "railmind.llm.tool_calls": len(resp.tool_calls)})
        except LLMError as exc:
            lat = dict(state.get("latency") or {"llm_ms": 0.0, "tool_ms": 0.0})
            lat["llm_ms"] = round(lat["llm_ms"] + exc.elapsed_ms, 1)          # failed calls take time too
            lat["wait_ms"] = round(lat.get("wait_ms", 0.0) + exc.wait_ms, 1)
            upd = {"latency": lat, "llm_retries": state.get("llm_retries", 0) + exc.retries,
                   "llm_retry_reasons": list(state.get("llm_retry_reasons") or []) + exc.retry_reasons,
                   "errors": state.get("errors", []) + [f"LLM: {exc}"]}
            if exc.kind == "tool_use_failed":
                # BUG-006: the provider rejected the generated tool call before we saw it. No assistant
                # message exists to answer with a tool result, so the protocol-compatible channel is a
                # user message with the sanitized validation detail. Shares the invalid-arguments budget.
                n = state.get("retry_count", 0) + 1
                upd.update(retry_count=n, llm_calls=state.get("llm_calls", 0) + 1,
                           provider_rejections=state.get("provider_rejections", 0) + 1)
                if n > limits.max_invalid_args:
                    metrics.RECOVERY.labels(outcome="exhausted").inc()
                    upd["final_status"] = "ESCALATED_HUMAN_REVIEW"
                    upd["errors"] = upd["errors"] + [f"provider tool-validation recovery exhausted after {n} "
                                                     "rejected tool calls"]
                else:
                    metrics.RECOVERY.labels(outcome="attempted").inc()
                    upd["messages"] = [{"role": "user", "content": (
                        f"Your previous tool call was rejected by schema validation before it ran: "
                        f"{exc.tool_feedback}. Call the tool again with arguments that match its schema "
                        f"(correction {n} of {limits.max_invalid_args}).")}]
                return upd
            upd["final_status"] = "LIMIT_REACHED" if exc.kind == "deadline" else "ERROR"
            return upd
        tu = dict(state.get("token_usage") or {"input": 0, "output": 0, "total": 0})
        tu["input"] += resp.input_tokens
        tu["output"] += resp.output_tokens
        tu["total"] = tu["input"] + tu["output"]
        lat = dict(state.get("latency") or {"llm_ms": 0.0, "tool_ms": 0.0})
        lat["llm_ms"] = round(lat["llm_ms"] + resp.latency_ms, 1)
        lat["wait_ms"] = round(lat.get("wait_ms", 0.0) + resp.wait_ms, 1)
        upd = {"messages": [resp.assistant_message()], "token_usage": tu, "latency": lat,
               "llm_calls": state.get("llm_calls", 0) + 1,
               "llm_retries": state.get("llm_retries", 0) + resp.retries,
               "llm_retry_reasons": list(state.get("llm_retry_reasons") or []) + resp.retry_reasons}
        if not resp.tool_calls:
            if state.get("nudged"):
                upd.update(final_status="UNKNOWN", errors=state.get("errors", []) + ["model answered without tools"])
            else:
                upd.update(nudged=True, messages=[resp.assistant_message(), {"role": "user", "content": NUDGE}])
        return upd

    def tools(state: AgentState) -> dict:
        ctx = ctx_of(state)
        last = state["messages"][-1]
        upd: dict = {"messages": []}
        tr = dict(state.get("tool_results") or {})
        routes = dict(state.get("candidate_routes") or {})
        sims = dict(state.get("simulation_results") or {})
        errors = list(state.get("errors") or [])
        called = list(state.get("tools_called") or [])
        trace = list(state.get("trace") or [])
        lat = dict(state.get("latency") or {"llm_ms": 0.0, "tool_ms": 0.0})
        n_calls, retries = state.get("tool_calls", 0), state.get("retry_count", 0)
        for call in last.get("tool_calls", []):
            name, cid = call["function"]["name"], call["id"]
            reply = lambda text: upd["messages"].append({"role": "tool", "tool_call_id": cid, "content": text})
            kind = "control" if name in CONTROL_TOOLS else "composite" if name in COMPOSITE_TOOLS else "granular"
            with tracing.span("railmind.tool", **{"railmind.tool.name": name if name in REGISTRY else "unregistered",
                                                   "railmind.tool.kind": kind}) as tool_span:
                spec = REGISTRY.get(name)
                label = name if spec else "unregistered"
                if name in called:
                    metrics.TOOL_REPEATS.labels(tool=label).inc()
                called.append(name)
                n_calls += 1
                metrics.TOOL_CALLS.labels(tool=label, kind=kind).inc()
                try:
                    raw_args = json.loads(call["function"]["arguments"] or "{}")
                except ValueError:
                    raw_args = call["function"]["arguments"]
                step = {"tool": name, "args": raw_args, "status": None}
                trace.append(step)
                try:
                    if spec is None:
                        raise ValueError(f"unknown tool {name}")
                    args = spec.args.model_validate(json.loads(call["function"]["arguments"] or "{}"))
                except (ValueError, ValidationError) as exc:          # JSONDecodeError is a ValueError
                    retries += 1
                    errors.append(f"invalid arguments for {name}")
                    step["status"] = "INVALID_ARGS"
                    tool_span.set(**{"railmind.tool.status": "INVALID_ARGS"})
                    metrics.TOOL_RESULTS.labels(tool=label, status="INVALID_ARGS").inc()
                    reply(json.dumps({"status": "INVALID_INPUT", "message": str(exc)[:800]}))
                    if retries > limits.max_invalid_args:
                        upd["final_status"] = "ERROR"
                        errors.append("too many invalid tool calls")
                    continue
                if name in CONTROL_TOOLS:
                    step["status"] = "CONTROL"
                    tool_span.set(**{"railmind.tool.status": "CONTROL"})
                    if name == "submit_recommendation":
                        upd["pending_recommendation"] = args.model_dump()
                        reply('{"status": "SUBMITTED", "message": "recommendation is being verified"}')
                    elif name == "request_clarification":
                        upd["final_status"] = "NEEDS_CLARIFICATION"
                        upd["clarification"] = args.model_dump()
                        reply('{"status": "ASKED_USER"}')
                    else:
                        errors.append(f"model reported unknown: {args.reason}")
                        reply('{"status": "STOPPED"}')
                        # BUG-008 guard: a "no route / unknown" conclusion is not accepted while the latest
                        # result of some tool is UNKNOWN_STATION (the evidence rests on an invalid id).
                        last = {t["tool"]: t["status"] for t in trace if t.get("status") not in (None, "CONTROL")}
                        bad = sorted(n for n, st in last.items() if st == "UNKNOWN_STATION")
                        if bad:
                            upd["final_status"] = "ESCALATED_HUMAN_REVIEW"
                            errors.append(f"unresolved UNKNOWN_STATION in {', '.join(bad)}: the model's conclusion "
                                          "is not supported by valid station ids")
                        else:
                            upd["final_status"] = "UNKNOWN"
                    continue
                t0 = time.perf_counter()
                res = tool(name)(spec.run)(ctx, args, {**state, "disruption": upd.get("disruption", state.get("disruption")),
                                           "context": upd.get("context", state.get("context")),
                                           "candidate_routes": routes})
                lat["tool_ms"] = round(lat["tool_ms"] + (time.perf_counter() - t0) * 1000, 1)
                metrics.TOOL_SECONDS.labels(tool=name).observe(time.perf_counter() - t0)   # name is a registered tool
                step.update(status=res.status, result_id=res.result_id, ms=res.elapsed_ms)
                tool_span.set(**{"railmind.tool.status": res.status, "railmind.tool.ms": res.elapsed_ms})
                if res.status == "ERROR":
                    tool_span.fail("ToolError", "tool_error")
                metrics.TOOL_RESULTS.labels(tool=name, status=res.status).inc()
                tr[res.result_id] = res.model_dump(mode="json", exclude={"data"}) | {"data_keys": list(res.data or {})}
                if res.status in ("INVALID_INPUT", "UNKNOWN_STATION", "ERROR"):
                    errors.append(f"{name}: {res.status}: {res.message}")
                if res.status == "OK":
                    if name == "define_disruption":
                        upd["disruption"] = res.data["disruption"]
                    elif name == "find_affected_connections":
                        upd["affected_connections"] = res.data
                    elif name == "find_alternative_routes":
                        routes.update({j["journey_id"]: j for j in res.data["_journeys"]})
                    elif name == "simulate_strategy":
                        sims[res.result_id] = {"disruption": upd.get("disruption", state.get("disruption")),
                                               "data": res.data}
                if name in COMPOSITE_TOOLS and isinstance(res.data, dict):
                    # partial results are kept even when a later step failed (evidence stays in state)
                    data = res.data
                    step["ops"] = [[s["op"], s["status"]] for s in data.get("steps", [])]
                    step["inputs"] = data.get("inputs")
                    for s in data.get("steps", []):
                        metrics.TOOL_OPERATIONS.labels(operation=s["op"]).inc()
                    tool_span.set(**{"railmind.tool.operations": len(data.get("steps", []))})
                    for j, s in enumerate(data.get("steps", [])):       # reported after the fact by the composite
                        tracing.point_span("railmind.tool.operation", **{"railmind.operation.name": s["op"],
                                                                         "railmind.operation.status": s["status"],
                                                                         "railmind.operation.index": j})
                    if data.get("disruption"):
                        upd["disruption"] = data["disruption"]
                        upd["context"] = data.get("_context")
                    if data.get("_affected") is not None:
                        upd["affected_connections"] = data["_affected"]
                    if data.get("_journeys"):
                        routes.update({j["journey_id"]: j for j in data["_journeys"]})
                    if data.get("_simulation"):
                        sims[res.result_id] = {"disruption": upd.get("disruption", state.get("disruption")),
                                               "data": data["_simulation"]}
                reply(summarize(res))
        upd.update(tool_results=tr, candidate_routes=routes, simulation_results=sims, errors=errors,
                   tools_called=called, trace=trace, latency=lat, tool_calls=n_calls, retry_count=retries)
        return upd

    def verify(state: AgentState) -> dict:
        t0 = time.perf_counter()
        with tracing.span("railmind.verification", **{"railmind.replans": state.get("replan_count", 0)}) as vspan:
            report, rec = verify_submission(ctx_of(state), state, requested)
            vspan.set(**{"railmind.verification.verdict": report.verdict,
                         "railmind.verification.checks_passed": sum(c.verdict == "PASS" for c in report.checks),
                         "railmind.verification.checks_total": len(report.checks)})
        metrics.record_verification(report, time.perf_counter() - t0)
        upd = {"verification_status": report.verdict, "verification_report": report.model_dump(),
               "pending_recommendation": None}
        if report.verdict == "PASS":
            upd["recommendation"] = rec | {"agent_rationale_unverified": state["pending_recommendation"]["rationale"]}
            sims = state.get("simulation_results") or {}
            sim_id = state["pending_recommendation"].get("simulation_result_id") or (list(sims)[-1] if sims else None)
            metrics.record_recommended(rec["strategy"], (sims.get(sim_id) or {}).get("data"),
                                       state.get("affected_connections"))
            return upd
        if report.verdict == "FAIL" and state.get("replan_count", 0) < limits.max_replans:
            reasons = [f"{c.check}: {c.detail}" for c in report.checks if c.verdict == "FAIL"]
            upd["replan_count"] = state.get("replan_count", 0) + 1
            upd["messages"] = [{"role": "user", "content": "Verification FAILED: " + "; ".join(reasons)[:1500]
                                + ". Re-plan with the tools and submit again, or call report_unknown."}]
        return upd

    def finalize(state: AgentState) -> dict:
        return {"final_status": "RECOMMENDED", "final_answer": _answer(state, "RECOMMENDED")}

    def escalate(state: AgentState) -> dict:
        return {"final_status": "ESCALATED_HUMAN_REVIEW", "final_answer": _answer(state, "ESCALATED_HUMAN_REVIEW")}

    def finish(state: AgentState) -> dict:
        return {"final_answer": _answer(state, state["final_status"])}

    # ------------------------------------------------------------------ routing
    def after_agent(state: AgentState) -> str:
        if state.get("final_status"):
            return "finish"
        return "agent" if state["messages"][-1]["role"] == "user" else "tools"     # user = nudge

    def after_tools(state: AgentState) -> str:
        if state.get("final_status"):
            return "finish"
        return "verify" if state.get("pending_recommendation") else "agent"

    def after_verify(state: AgentState) -> str:
        if state.get("verification_status") == "PASS":
            return "finalize"
        last = state["messages"][-1]          # verify appended a re-plan request only if replans remain
        return "agent" if last["role"] == "user" and last["content"].startswith("Verification FAILED") \
            else "escalate"

    g = StateGraph(AgentState)
    for name, fn in [("agent", agent), ("tools", tools), ("verify", verify), ("finalize", finalize),
                     ("escalate", escalate), ("finish", finish)]:
        g.add_node(name, fn)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", after_agent, ["agent", "tools", "finish"])
    g.add_conditional_edges("tools", after_tools, ["agent", "verify", "finish"])
    g.add_conditional_edges("verify", after_verify, ["agent", "finalize", "escalate"])
    for n in ("finalize", "escalate", "finish"):
        g.add_edge(n, END)
    compiled = g.compile(checkpointer=TracedCheckpointer(checkpointer or InMemorySaver()))
    compiled.railmind_toolset = toolset
    return compiled


def _answer(state: AgentState, status: str) -> dict:
    """Final answer rendered by Python from tool results only (LLM prose is labelled unverified)."""
    sims = state.get("simulation_results") or {}
    latest = list(sims.values())[-1]["data"] if sims else None
    ans = {"request_id": state.get("request_id"), "thread_id": state.get("thread_id"),
           "architecture": "single_agent", "final_status": status, "dataset_id": state.get("dataset_id"),
           "service_date": state.get("service_date"), "disruption": state.get("disruption"),
           "affected_connections": {"count": (state.get("affected_connections") or {}).get("missed_connections_count"),
                                    "items": (state.get("affected_connections") or {}).get("missed_connections", [])},
           "strategies": {s: strategy_summary(r) for s, r in latest["strategies"].items()} if latest else {},
           "synthetic_demand": latest["synthetic_demand"] if latest else None,
           "verification": state.get("verification_report"),
           "data_labels": DATA_LABELS, "errors": state.get("errors", [])}
    if status == "RECOMMENDED":
        ans["recommendation"] = state.get("recommendation")
    if status == "NEEDS_CLARIFICATION":
        ans["clarification"] = state.get("clarification")
    if status == "ESCALATED_HUMAN_REVIEW":
        ans["message"] = ("No verified feasible recommendation. Escalated to human review; "
                          "nothing below is published as feasible.")
    return ans


def run_turn(graph, llm, url: str, text: str, *, service_date: dt.date, thread_id: str | None = None,
             secrets: list[str] = (), log_path=None, log_extra: dict | None = None,
             capture: bool = False) -> dict:
    """One user turn. A new thread pins the active dataset; a resumed thread keeps its pinned dataset.
    Traced as the root span railmind.run (a child of the caller's span, if one is active); the answer
    carries "trace_id" (32 hex characters, None when tracing is off)."""
    toolset = getattr(graph, "railmind_toolset", DEFAULT_TOOLSET)
    with tracing.span("railmind.run", **{"railmind.toolset": toolset,
                                         "railmind.llm.model": getattr(llm, "model", None)}) as root:
        ans = _run_turn(graph, llm, url, text, service_date=service_date, thread_id=thread_id, secrets=secrets,
                        log_path=log_path, log_extra=log_extra, capture=capture)
        m = ans.get("metrics") or {}
        root.set(**{"railmind.final_status": str(ans.get("final_status")),
                    "railmind.verification.verdict": (ans.get("verification") or {}).get("verdict"),
                    "railmind.llm_calls": m.get("llm_calls"), "railmind.tool_calls": m.get("tool_calls"),
                    "railmind.llm.retries": m.get("llm_retries"), "railmind.replans": m.get("replans"),
                    "railmind.tokens.input": (m.get("token_usage") or {}).get("input"),
                    "railmind.tokens.output": (m.get("token_usage") or {}).get("output")})
        if ans.get("final_status") in ("ERROR", "LIMIT_REACHED"):
            root.fail(str(ans["final_status"]))
        ans["trace_id"] = tracing.current_trace_id()
        return ans


def _run_turn(graph, llm, url: str, text: str, *, service_date: dt.date, thread_id: str | None,
              secrets, log_path, log_extra: dict | None, capture: bool) -> dict:
    t0 = time.perf_counter()
    request_id = new_id("req")
    toolset = getattr(graph, "railmind_toolset", DEFAULT_TOOLSET)
    pversion = prompt_version(toolset)
    config = {"configurable": {"thread_id": thread_id or new_id("thr")}, "recursion_limit": 80}
    thread_id = config["configurable"]["thread_id"]
    prev = graph.get_state(config).values
    if not prev.get("dataset_id"):      # only the first input was saved (BUG-019): not an earlier turn
        prev = {}
    tracing.set_attributes(**{"railmind.resumed": bool(prev), "railmind.request_id": request_id,
                              "railmind.thread_id": thread_id})
    turn = {"final_status": None, "final_answer": None, "llm_calls": 0, "tool_calls": 0, "nudged": False,
            "started_at": time.time(), "request_id": request_id, "pending_recommendation": None,
            "verification_status": None, "replan_count": 0, "clarification": None}
    if prev:
        inp = turn | {"messages": [{"role": "user", "content": text}]}
        dataset_id = prev["dataset_id"]
    else:
        try:
            ctx = RunContext.create(url, service_date)
        except InvalidServiceDate as exc:
            ans = {"request_id": request_id, "thread_id": thread_id, "final_status": "INVALID_INPUT",
                   "message": str(exc)}
            log_run({**ans, "model": llm.model, "prompt_version": pversion, "toolset": toolset, "llm_calls": 0,
                     **(log_extra or {})}, secrets=list(secrets),
                    **({"path": log_path} if log_path else {}))
            return ans
        dataset_id = ctx.dataset_id
        inp = turn | {"thread_id": thread_id, "dataset_id": dataset_id, "service_date": service_date.isoformat(),
                      "disruption": None, "context": None, "retry_count": 0, "llm_retries": 0, "llm_retry_reasons": [], "provider_rejections": 0, "errors": [], "tools_called": [], "trace": [],
                      "tool_results": {}, "candidate_routes": {}, "simulation_results": {},
                      "token_usage": {"input": 0, "output": 0, "total": 0},
                      "latency": {"llm_ms": 0.0, "tool_ms": 0.0},
                      "messages": [{"role": "system", "content": SYSTEM_PROMPTS[toolset].format(
                          service_date=service_date.isoformat(), dataset_id=dataset_id)},
                          {"role": "user", "content": text}]}
    tu0 = (prev or {}).get("token_usage") or {"input": 0, "output": 0}
    lat0 = (prev or {}).get("latency") or {"llm_ms": 0.0, "tool_ms": 0.0}
    n_tools0 = len((prev or {}).get("tools_called") or [])
    n_msgs0 = len((prev or {}).get("messages") or [])
    err0 = len((prev or {}).get("errors") or [])
    retries0 = (prev or {}).get("llm_retries", 0)
    reasons0 = len((prev or {}).get("llm_retry_reasons") or [])
    rej0 = (prev or {}).get("provider_rejections", 0)
    st = graph.invoke(inp, config)
    ans = dict(st["final_answer"] or {}) | {"request_id": request_id}
    tu = st["token_usage"]
    turn_in, turn_out = tu["input"] - tu0["input"], tu["output"] - tu0["output"]
    ans["metrics"] = {
        "token_usage": {"input": turn_in, "output": turn_out, "total": turn_in + turn_out},
        "estimated_cost": estimate_cost(llm.model, turn_in, turn_out),
        "latency_ms": {"llm": round(st["latency"]["llm_ms"] - lat0["llm_ms"], 1),
                       "tools": round(st["latency"]["tool_ms"] - lat0["tool_ms"], 1),
                       "end_to_end": round((time.perf_counter() - t0) * 1000, 1)},
        "llm_calls": st.get("llm_calls", 0), "tool_calls": st.get("tool_calls", 0),
        "llm_retries": st.get("llm_retries", 0) - retries0,
        "llm_retry_reasons": (st.get("llm_retry_reasons") or [])[reasons0:],
        "llm_retry_wait_ms": round(st["latency"].get("wait_ms", 0.0) - lat0.get("wait_ms", 0.0), 1),
        "provider_tool_rejections": st.get("provider_rejections", 0) - rej0, "invalid_tool_args": st.get("retry_count", 0),
        "replans": st.get("replan_count", 0), "tools_called": st["tools_called"][n_tools0:],
        "errors": st.get("errors", [])[err0:]}
    if capture:      # evaluation only: trace, LLM prose and the evidence it may cite (this turn)
        new = st["messages"][n_msgs0:]
        prose = [m["content"] for m in new if m["role"] == "assistant" and m.get("content")]
        rec = st.get("recommendation") or {}
        prose += [x for x in (rec.get("agent_rationale_unverified"),
                              (st.get("clarification") or {}).get("question")) if x]
        ans["eval"] = {"trace": st["trace"][n_tools0:], "prose": prose,
                       "evidence": [m["content"] for m in st["messages"] if m["role"] in ("tool", "user")],
                       "disruption": st.get("disruption"), "nudged": bool(st.get("nudged"))}
    m = ans["metrics"]
    new_steps = st["trace"][n_tools0:]
    m["composite_calls"] = sum(1 for t in new_steps if t["tool"] in COMPOSITE_TOOLS)
    m["tool_operations"] = sum(len(t["ops"]) if t.get("ops") else (0 if t["tool"] in CONTROL_TOOLS else 1)
                               for t in new_steps if t.get("status") not in (None, "INVALID_ARGS"))
    metrics.LLM_ROUNDS.labels(toolset=toolset).observe(m["llm_calls"])
    metrics.RUN_SECONDS.labels(final_status=str(ans.get("final_status"))).observe(m["latency_ms"]["end_to_end"] / 1000)
    metrics.TOKENS.labels(direction="input").inc(turn_in)
    metrics.TOKENS.labels(direction="output").inc(turn_out)
    if m["estimated_cost"].get("usd"):
        metrics.COST_USD.inc(m["estimated_cost"]["usd"])
    if m["provider_tool_rejections"] and ans.get("final_status") == "RECOMMENDED":
        metrics.RECOVERY.labels(outcome="succeeded").inc()
    log_run({"request_id": request_id, "thread_id": thread_id, "dataset_id": dataset_id, "model": llm.model,
             "prompt_version": pversion, "toolset": toolset, **(log_extra or {}),
             "final_status": ans.get("final_status"),
             "verification_status": st.get("verification_status"), **ans["metrics"],
             # sanitized diagnostics: tool name, arguments (station ids/times/lines only) and status
             "tool_trace": [{"tool": t["tool"], "args": t["args"], "status": t["status"]}
                            for t in st["trace"][n_tools0:]]},
            secrets=list(secrets), **({"path": log_path} if log_path else {}))
    return ans
