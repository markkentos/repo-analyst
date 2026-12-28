"""Safe scalar diagnostics. Nothing from a request, source file or exception message is logged."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from repomind.config import Settings
from repomind.errors import Problem

log = logging.getLogger("repomind.trace")
_provider: TracerProvider | None = None
_propagator = TraceContextTextMapPropagator()
_request: ContextVar[str] = ContextVar("request", default="")
_LABEL = re.compile(r"[a-zA-Z0-9._-]{1,80}")
_FIELDS = (
    "request_id",
    "trace_id",
    "span_id",
    "operation",
    "stage",
    "result",
    "code",
    "exception_type",
)
_NUMERIC = (
    "attempt",
    "http_status",
    "retry_after",
    "duration_ms",
    "snapshots",
    "sessions",
    "objects",
    "histories",
)


def clean(values: dict[str, Any]) -> dict[str, int | float]:
    return {
        key: value
        for key, value in values.items()
        if _LABEL.fullmatch(key)
        and type(value) in {int, float, bool}
        and -(10**18) < value < 10**18
    }


class SafeFormatter(logging.Formatter):
    """Emit only known event identifiers and bounded counters, never arbitrary log arguments."""

    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {"time": round(record.created, 3), "level": record.levelname}
        event = record.msg if isinstance(record.msg, str) else ""
        data["event"] = event if _LABEL.fullmatch(event) else "internal"
        for name in _FIELDS:
            value = getattr(record, name, None)
            if isinstance(value, str) and _LABEL.fullmatch(value):
                data[name] = value
        if event == "github.read":
            for name, fmt in (("sha", r"[a-f0-9]{40}"), ("api_version", r"\d{4}-\d{2}-\d{2}")):
                value = getattr(record, name, None)
                if isinstance(value, str) and re.fullmatch(fmt, value):
                    data[name] = value
        if _request.get() and not data.get("request_id"):
            data["request_id"] = _request.get()
        data.update(clean({k: getattr(record, k, None) for k in _NUMERIC}))
        data.update(clean(getattr(record, "counts", {})))
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def configure(settings: Settings, process: str) -> None:
    """Called only by API and worker entry points. Tests may inject an isolated provider."""
    global _provider
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    root = logging.getLogger("repomind")
    root.handlers = [handler]
    root.propagate = False
    root.setLevel(logging.INFO)
    for name in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)
    if settings.otlp_endpoint and _provider is None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        _provider = TracerProvider(
            resource=Resource.create({"service.name": "repomind-" + process})
        )
        exporter = OTLPSpanExporter(endpoint=settings.otlp_endpoint, timeout=4)
        _provider.add_span_processor(BatchSpanProcessor(exporter))


def propagation() -> str | None:
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return carrier.get("traceparent")


@dataclass
class Sample:
    operation: str
    stage: str
    result: str = "ok"
    counts: dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0
    code: str = ""


_sample: ContextVar[Sample | None] = ContextVar("sample", default=None)


def count(**values: int | float) -> None:
    if scope := _sample.get():
        scope.counts.update(values)


@contextmanager
def observe(
    operation: str, stage: str, *, request_id: str | None = None, parent: str | None = None
) -> Iterator[Sample]:
    token = _request.set(request_id or _request.get())
    start = time.monotonic()
    sample = Sample(operation, stage)
    sample_token = _sample.set(sample)
    # Accept only internally generated W3C context carried by a queue record, not browser headers.
    context = _propagator.extract({"traceparent": parent}) if parent else None
    tracer = trace.get_tracer("repomind", tracer_provider=_provider)
    try:
        with tracer.start_as_current_span(
            f"{operation}.{stage}",
            context=context,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                yield sample
            except BaseException as exc:
                sample.result = "error"
                sample.code = exc.code if isinstance(exc, Problem) else type(exc).__name__
                raise
            finally:
                sample.duration_ms = round((time.monotonic() - start) * 1000, 3)
                counters = clean(sample.counts)
                metadata: dict[str, str | float] = {
                    "request_id": _request.get(),
                    "operation": operation,
                    "stage": sample.stage,
                    "result": sample.result,
                    "code": sample.code,
                    "duration_ms": sample.duration_ms,
                }
                if span.is_recording():
                    span.update_name(f"{operation}.{sample.stage}")
                    span.set_attributes(
                        {**metadata, **{f"count.{k}": v for k, v in counters.items()}}
                    )
                    sc = span.get_span_context()
                    metadata.update(trace_id=f"{sc.trace_id:032x}", span_id=f"{sc.span_id:016x}")
                    if sample.result == "error":
                        span.set_status(trace.StatusCode.ERROR)
                if _request.get():
                    log.info("operation", extra={**metadata, "counts": counters})
    finally:
        _sample.reset(sample_token)
        _request.reset(token)


def measured[**P, R](operation: str, stage: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    def wrap(fn: Callable[P, R]) -> Callable[P, R]:
        @wraps(fn)
        def run(*args: P.args, **kwargs: P.kwargs) -> R:
            with observe(operation, stage):
                return fn(*args, **kwargs)

        return run

    return wrap
