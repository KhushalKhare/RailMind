"""Distributed tracing facade (OpenTelemetry -> OTLP/HTTP -> Jaeger).

  init_tracing(service_name, endpoint=None) -> bool   configure the exporter once per process
  span(name, **attributes)                            context manager; nests; records errors and status
  current_trace_id() -> str | None                    32-hex id of the active trace (for logs and API)
  shutdown(timeout_s=5.0)                             flush pending spans (CLI calls it before exit)

Every function is best-effort and never raises: tracing must not interrupt business execution.
Exceptions raised by the traced *business* code are recorded (span status ERROR, exception type only)
and re-raised unchanged. Spans are exported in a background thread (BatchSpanProcessor) with a short
export timeout, so an unreachable Jaeger does not slow runs down; its export-failure log message is
rate-limited to one per minute (not hidden).

Attributes are sanitized here as a second line of defence (callers pass only tool names, statuses,
counts, durations and ids): scalar values only, strings capped, keys that suggest free text or secrets
dropped, values that look like credentials redacted. Exception messages are never recorded, because
provider error bodies and user input can appear in them.

Configuration: RAILMIND_TRACING=off disables tracing; OTEL_EXPORTER_OTLP_TRACES_ENDPOINT (full URL) or
OTEL_EXPORTER_OTLP_ENDPOINT (base URL, "/v1/traces" appended) selects the collector, default
http://127.0.0.1:4318. See docs/TRACING.md.
"""
from __future__ import annotations

import logging
import os
import re
from contextlib import contextmanager

_log = logging.getLogger(__name__)

DEFAULT_ENDPOINT = "http://127.0.0.1:4318"
EXPORT_TIMEOUT_S = 2.0
MAX_STR = 128
ERROR_KINDS = frozenset({"timeout", "connection", "rate_limited", "server_error", "tool_use_failed",
                         "client_error", "deadline", "tool_error"})
_BLOCKED_KEY = re.compile(r"prompt|content|message|text|input_text|query|question|rationale|body|"
                          r"api_key|apikey|secret|password|token_value|authorization|cookie", re.I)
_SECRET_VALUE = re.compile(r"gsk_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{8,}|bearer\s+\S+|postgres(?:ql)?://\S+", re.I)

_provider = None        # TracerProvider owned by this module (None = tracing disabled, no-op)
_tracer = None


# ------------------------------------------------------------------ configuration
def _endpoint(endpoint: str | None) -> str:
    if endpoint is None:
        full = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        if full:
            return full
        endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or DEFAULT_ENDPOINT
    endpoint = endpoint.rstrip("/")
    return endpoint if endpoint.endswith("/v1/traces") else endpoint + "/v1/traces"


def _install(processor, service_name: str) -> bool:
    global _provider, _tracer
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(processor)
    old, _provider, _tracer = _provider, provider, provider.get_tracer("railmind")
    if old is not None:
        try:
            old.shutdown()
        except Exception:
            pass
    return True


class _RateLimitFilter(logging.Filter):
    """Lets one exporter failure record through per `interval_s` (an unreachable collector would
    otherwise log on every batch); other records pass unchanged."""

    def __init__(self, interval_s: float = 60.0):
        super().__init__()
        self.interval_s, self._last, self.suppressed = interval_s, None, 0

    def filter(self, record: logging.LogRecord) -> bool:
        import time

        if "Failed to export" not in str(record.msg):
            return True
        now = time.monotonic()
        if self._last is not None and now - self._last < self.interval_s:
            self.suppressed += 1
            return False
        self._last = now
        if self.suppressed:
            record.msg = f"{record.msg} ({self.suppressed} similar messages suppressed)"
            self.suppressed = 0
        return True


EXPORT_LOG_FILTER = _RateLimitFilter()
_EXPORTER_LOGGER = "opentelemetry.exporter.otlp.proto.http.trace_exporter"


def init_tracing(service_name: str = "railmind", endpoint: str | None = None) -> bool:
    """Configure OTLP/HTTP export once per process. False when disabled or on any setup failure."""
    if _provider is not None:
        return True
    if os.environ.get("RAILMIND_TRACING", "").strip().lower() in ("off", "0", "false", "no"):
        return False
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        lg = logging.getLogger(_EXPORTER_LOGGER)
        if EXPORT_LOG_FILTER not in lg.filters:
            lg.addFilter(EXPORT_LOG_FILTER)
        exporter = OTLPSpanExporter(endpoint=_endpoint(endpoint), timeout=EXPORT_TIMEOUT_S)
        return _install(BatchSpanProcessor(exporter, schedule_delay_millis=1000,
                                           export_timeout_millis=EXPORT_TIMEOUT_S * 1000), service_name)
    except Exception as exc:          # tracing is optional; never block startup
        _log.warning("tracing disabled: %s", type(exc).__name__)
        return False


def install_exporter(exporter, *, service_name: str = "railmind", batch: bool = False) -> bool:
    """Test/integration hook: export to the given SpanExporter (e.g. InMemorySpanExporter).
    batch=False exports synchronously at span end (deterministic tests)."""
    try:
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

        proc = BatchSpanProcessor(exporter, export_timeout_millis=EXPORT_TIMEOUT_S * 1000) if batch \
            else SimpleSpanProcessor(exporter)
        return _install(proc, service_name)
    except Exception:
        return False


def enabled() -> bool:
    return _tracer is not None


def shutdown(timeout_s: float = 5.0) -> None:
    """Flush pending spans (bounded by timeout_s) and disable tracing. Never raises."""
    global _provider, _tracer
    provider, _provider, _tracer = _provider, None, None
    if provider is None:
        return
    try:
        provider.force_flush(timeout_millis=int(timeout_s * 1000))
    except Exception:
        pass
    try:
        provider.shutdown()
    except Exception:
        pass


# ------------------------------------------------------------------ sanitization
def _clean_value(v):
    if isinstance(v, bool) or isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        return _SECRET_VALUE.sub("[REDACTED]", v)[:MAX_STR]
    if isinstance(v, (list, tuple)) and all(isinstance(x, (str, int, float, bool)) for x in v):
        return [_clean_value(x) for x in v][:32]
    return None


def sanitize(attributes: dict) -> dict:
    """Scalar, capped, non-secret attributes only. Keys suggesting free text or secrets are dropped."""
    out = {}
    for k, v in (attributes or {}).items():
        if v is None or _BLOCKED_KEY.search(str(k)):
            continue
        cv = _clean_value(v)
        if cv is not None:
            out[str(k)] = cv
    return out


def error_kind_of(exc: BaseException) -> str | None:
    kind = getattr(exc, "kind", None)
    return kind if kind in ERROR_KINDS else None


# ------------------------------------------------------------------ spans
class SpanHandle:
    """Best-effort wrapper around an OpenTelemetry span; every method swallows telemetry errors."""

    def __init__(self, otel_span=None):
        self._span = otel_span

    def set(self, **attributes) -> None:
        if self._span is None:
            return
        try:
            self._span.set_attributes(sanitize(attributes))
        except Exception:
            pass

    def event(self, name: str, **attributes) -> None:
        if self._span is None:
            return
        try:
            self._span.add_event(name, sanitize(attributes))
        except Exception:
            pass

    def fail(self, error_type: str, kind: str | None = None) -> None:
        """Span status ERROR with a sanitized error type (never a message)."""
        if self._span is None:
            return
        try:
            from opentelemetry.trace import Status, StatusCode

            attrs = {"error.type": str(error_type)[:MAX_STR]}
            if kind in ERROR_KINDS:
                attrs["railmind.error.kind"] = kind
            self._span.set_attributes(attrs)
            self._span.add_event("exception", {"exception.type": attrs["error.type"]})
            self._span.set_status(Status(StatusCode.ERROR, attrs["error.type"]))
        except Exception:
            pass

    def record_error(self, exc: BaseException) -> None:
        self.fail(type(exc).__name__, error_kind_of(exc))

    @property
    def trace_id(self) -> str | None:
        try:
            c = self._span.get_span_context() if self._span is not None else None
            return format(c.trace_id, "032x") if c is not None and c.is_valid else None
        except Exception:
            return None


NOOP = SpanHandle()


def _start(name: str, attributes: dict):
    if _tracer is None:
        return None
    try:
        return _tracer.start_span(name, attributes=sanitize(attributes))
    except Exception:
        return None


def _end(s) -> None:
    try:
        s.end()
    except Exception:
        pass


@contextmanager
def span(name: str, **attributes):
    """Current span (children nest under it). Yields a SpanHandle (a no-op one when disabled)."""
    s = _start(name, attributes)
    if s is None:
        yield NOOP
        return
    token = None
    try:
        from opentelemetry import context, trace

        token = context.attach(trace.set_span_in_context(s))
    except Exception:
        pass
    handle = SpanHandle(s)
    try:
        yield handle
    except BaseException as exc:
        if not isinstance(exc, GeneratorExit):
            handle.record_error(exc)
        raise
    finally:
        if token is not None:
            try:
                from opentelemetry import context

                context.detach(token)
            except Exception:
                pass
        _end(s)


@contextmanager
def detached_span(name: str, **attributes):
    """A child of the current span that does not become current (safe around generators that yield)."""
    s = _start(name, attributes)
    if s is None:
        yield NOOP
        return
    handle = SpanHandle(s)
    try:
        yield handle
    except BaseException as exc:
        if not isinstance(exc, GeneratorExit):
            handle.record_error(exc)
        raise
    finally:
        _end(s)


def point_span(name: str, **attributes) -> None:
    """A zero-duration child span for an operation reported after the fact (its timing is not measured)."""
    s = _start(name, {**attributes, "railmind.timing": "not_measured"})
    if s is not None:
        _end(s)


def current_span() -> SpanHandle:
    try:
        from opentelemetry import trace

        s = trace.get_current_span()
        return SpanHandle(s) if s.get_span_context().is_valid else NOOP
    except Exception:
        return NOOP


def set_attributes(**attributes) -> None:
    """Set sanitized attributes on the current span (no-op without one)."""
    current_span().set(**attributes)


def record_error(exc: BaseException) -> None:
    current_span().record_error(exc)


def current_trace_id() -> str | None:
    return current_span().trace_id
