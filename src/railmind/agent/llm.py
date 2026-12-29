"""Groq chat client with bounded retries, timeouts and actual token-usage capture.

Retry policy: at most 3 retries with exponential backoff + jitter, honouring the provider's
retry-after-ms / retry-after guidance, on 429, 5xx, timeouts and connection errors.
400/401/403/404/422 are not retried. The SDK's own retries are disabled (max_retries=0), so this
policy is the only one in effect. An optional absolute deadline bounds the whole call: no request
starts, and no wait is begun, that would end after it.

Provider-side tool validation (BUG-006): Groq validates tool-call *arguments* against the JSON schema
and rejects a non-conforming generation with HTTP 400 code=tool_use_failed. `disable_tool_validation`
does NOT turn that off: per the SDK (groq 1.7.0, completion_create_params.py) it only skips the check
that the called tool *name* is present in request.tools. Such 400s are raised as LLMError with
kind="tool_use_failed" and a sanitized `tool_feedback`, so the graph can return it to the model.
"""
from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import groq

from railmind import tracing
from railmind.agent import metrics

MAX_RETRIES = 3
MAX_WAIT_S = 20.0
_RATE_HEADERS = ("retry-after-ms", "retry-after", "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens",
                 "x-ratelimit-remaining-requests", "x-ratelimit-reset-requests")


class LLMError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool, retries: int = 0,
                 retry_reasons: list[str] | None = None, kind: str = "client_error",
                 tool_feedback: str | None = None, elapsed_ms: float = 0.0, wait_ms: float = 0.0):
        super().__init__(message)
        self.retryable = retryable
        self.retries = retries
        self.retry_reasons = retry_reasons or []
        self.kind = kind                    # metrics.error_kind value, or "deadline"
        self.tool_feedback = tool_feedback  # sanitized provider validation detail (tool_use_failed only)
        self.elapsed_ms = elapsed_ms
        self.wait_ms = wait_ms


@dataclass
class LLMResponse:
    content: str | None
    tool_calls: list[dict] = field(default_factory=list)     # [{"id", "name", "arguments"(json str)}]
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0
    retries: int = 0
    retry_reasons: list[str] = field(default_factory=list)   # e.g. ["RateLimitError:429 retry-after=2"]
    wait_ms: float = 0.0

    def assistant_message(self) -> dict:
        msg: dict[str, Any] = {"role": "assistant", "content": self.content or ""}
        if self.tool_calls:
            msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": c["arguments"]}}
                                 for c in self.tool_calls]
        return msg


def is_retryable(exc: Exception) -> bool:
    if isinstance(exc, (groq.APITimeoutError, groq.APIConnectionError, groq.RateLimitError,
                        groq.InternalServerError)):
        return True
    return isinstance(exc, groq.APIStatusError) and exc.status_code >= 500


def _headers(exc: Exception):
    resp = getattr(exc, "response", None)
    return resp.headers if resp is not None else None


def _retry_after(exc: Exception) -> float | None:
    """Provider retry guidance in seconds; same precedence as the SDK (retry-after-ms, then retry-after)."""
    h = _headers(exc)
    if h is None:
        return None
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        try:
            return float(h.get(name)) * scale
        except (TypeError, ValueError):
            continue
    return None


def retry_reason(exc: Exception) -> str:
    """Sanitized reason: exception class, HTTP status and whitelisted rate-limit headers (no bodies)."""
    status = getattr(exc, "status_code", None)
    reason = f"{type(exc).__name__}:{status}" if status is not None else type(exc).__name__
    h = _headers(exc)
    if status == 429 and h is not None:
        extra = [f"{n}={h.get(n)}" for n in _RATE_HEADERS if h.get(n) is not None]
        if extra:
            reason += " " + " ".join(re.sub(r"[^\w.:=-]", "", e)[:60] for e in extra)
    return reason


def _provider_error(exc: Exception) -> dict:
    body = getattr(exc, "body", None)
    err = body.get("error", body) if isinstance(body, dict) else None
    return err if isinstance(err, dict) else {}


def _tool_feedback(err: dict) -> str:
    """Only the tool name and the schema-violation paths from the provider message. The model's
    rejected generation (failed_generation) is deliberately not echoed."""
    msg = str(err.get("message", ""))
    tool = re.search(r"parameters for tool (\w+)", msg)
    errs = re.search(r"errors: \[(.*)\]", msg, re.S)
    detail = (errs.group(1) if errs else "arguments did not match the tool's JSON schema").replace("`", "")
    return (f"tool {tool.group(1) if tool else '?'}: {detail}")[:400]


def sanitized_error(exc: Exception) -> str:
    """Short terminal error for logs and the CLI: class, status, provider code and a capped message.
    Never includes the request, headers, or the model's failed generation."""
    status = getattr(exc, "status_code", None)
    err = _provider_error(exc)
    code = err.get("code") or err.get("type")
    if metrics.error_kind(exc) == "tool_use_failed":
        detail = "provider rejected the tool call: " + _tool_feedback(err)
    else:
        detail = str(err.get("message") or getattr(exc, "message", "") or type(exc).__name__)
    head = type(exc).__name__ + (f" HTTP {status}" if status is not None else "") + (f" {code}" if code else "")
    return f"{head}: {detail[:300]}"


def call_with_retries(fn: Callable[[], Any], *, max_retries: int = MAX_RETRIES,
                      sleep: Callable[[float], None] = time.sleep,
                      reasons: list[str] | None = None, deadline: float | None = None,
                      waits: list[float] | None = None) -> tuple[Any, int]:
    """`reasons` receives one sanitized entry per retried failure, `waits` each wait in seconds.
    `deadline` is an absolute time.time() value."""
    reasons = [] if reasons is None else reasons
    waits = [] if waits is None else waits
    t0 = time.time()

    def fail(msg, exc, *, retryable, attempt, kind, feedback=None):
        metrics.PROVIDER_ERRORS.labels(kind=kind).inc()
        return LLMError(msg, retryable=retryable, retries=attempt, retry_reasons=reasons, kind=kind,
                        tool_feedback=feedback, elapsed_ms=round((time.time() - t0) * 1000, 1),
                        wait_ms=round(sum(waits) * 1000, 1))

    for attempt in range(max_retries + 1):
        try:
            # one span per provider HTTP attempt; failures are recorded with class, status and kind only
            with tracing.span("railmind.llm.attempt", **{"railmind.llm.attempt": attempt}) as att:
                try:
                    return fn(), attempt
                except Exception as exc:
                    att.set(**{"http.response.status_code": getattr(exc, "status_code", None),
                               "railmind.error.kind": getattr(exc, "kind", None) if isinstance(exc, LLMError)
                               else metrics.error_kind(exc)})
                    raise
        except LLMError:           # already classified (e.g. deadline before the request)
            raise
        except Exception as exc:   # classified below; nothing is swallowed silently
            kind = metrics.error_kind(exc)
            if not is_retryable(exc):
                prefix = "PROVIDER_TOOL_VALIDATION: " if kind == "tool_use_failed" else ""
                raise fail(prefix + sanitized_error(exc), exc, retryable=False, attempt=attempt, kind=kind,
                           feedback=_tool_feedback(_provider_error(exc)) if kind == "tool_use_failed"
                           else None) from exc
            if attempt == max_retries:
                raise fail(f"{sanitized_error(exc)} (after {max_retries} retries)", exc, retryable=True,
                           attempt=attempt, kind=kind) from exc
            delay = min(_retry_after(exc) or min(8.0, 0.5 * 2 ** attempt), MAX_WAIT_S) + random.uniform(0, 0.25)
            if deadline is not None and time.time() + delay >= deadline:
                metrics.PROVIDER_ERRORS.labels(kind=kind).inc()
                raise fail(f"execution deadline reached: provider asked to wait {delay:.1f} s after "
                           f"{retry_reason(exc)}", exc, retryable=True, attempt=attempt, kind="deadline") from exc
            metrics.PROVIDER_ERRORS.labels(kind=kind).inc()
            metrics.RETRIES.inc()
            metrics.RETRY_WAIT.observe(delay)
            reasons.append(retry_reason(exc))
            waits.append(delay)
            with tracing.span("railmind.llm.retry_wait", **{"railmind.retry.wait_s": round(delay, 3),
                                                            "railmind.retry.after_kind": kind,
                                                            "railmind.llm.attempt": attempt}):
                sleep(delay)
    raise AssertionError("unreachable")


class GroqClient:
    def __init__(self, api_key: str, model: str, timeout_s: float = 30.0, *,
                 sleep: Callable[[float], None] = time.sleep, client: Any = None):
        self.model = model
        self.timeout_s = timeout_s
        self._sleep = sleep
        self._client = client or groq.Groq(api_key=api_key, timeout=timeout_s, max_retries=0)

    def check_model(self) -> None:
        with tracing.span("railmind.llm.check_model", **{"railmind.llm.model": self.model}):
            ids, _ = call_with_retries(lambda: [m.id for m in self._client.models.list().data], sleep=self._sleep)
        if self.model not in ids:
            raise LLMError(f"model {self.model} is not available for this API key", retryable=False)

    def chat(self, messages: list[dict], tools: list[dict], *, deadline: float | None = None) -> LLMResponse:
        t0 = time.perf_counter()
        reasons: list[str] = []
        waits: list[float] = []

        def request():
            kw = {}
            if deadline is not None:      # never let one request run past the execution deadline
                remaining = deadline - time.time()
                if remaining <= 0.5:
                    raise LLMError("execution deadline reached before the LLM request", retryable=False,
                                   kind="deadline")
                kw["timeout"] = min(self.timeout_s, remaining)
            metrics.PROVIDER_ATTEMPTS.inc()
            # disable_tool_validation only skips the tool-NAME check (see module docstring); unknown
            # tool names then reach the graph's own validation instead of failing the request.
            return self._client.chat.completions.create(
                model=self.model, messages=messages, tools=tools, tool_choice="auto", temperature=0,
                disable_tool_validation=True, **kw)

        try:
            resp, retries = call_with_retries(request, sleep=self._sleep, reasons=reasons, deadline=deadline,
                                              waits=waits)
        except LLMError as exc:
            if exc.kind == "deadline" and not exc.elapsed_ms:
                metrics.PROVIDER_ERRORS.labels(kind="deadline").inc()
            exc.elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            metrics.LLM_SECONDS.labels(outcome="error").observe(exc.elapsed_ms / 1000)
            raise
        msg = resp.choices[0].message
        calls = [{"id": c.id, "name": c.function.name, "arguments": c.function.arguments or "{}"}
                 for c in (msg.tool_calls or [])]
        u = resp.usage
        latency = round((time.perf_counter() - t0) * 1000, 1)
        metrics.LLM_SECONDS.labels(outcome="ok").observe(latency / 1000)
        return LLMResponse(content=msg.content, tool_calls=calls,
                           input_tokens=getattr(u, "prompt_tokens", 0) or 0,
                           output_tokens=getattr(u, "completion_tokens", 0) or 0,
                           latency_ms=latency, retries=retries, retry_reasons=reasons,
                           wait_ms=round(sum(waits) * 1000, 1))
