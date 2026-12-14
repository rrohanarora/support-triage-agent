"""Structured JSON logging (structlog) and OpenTelemetry distributed tracing."""

import logging
import os
import sys
from typing import Any, TextIO

import structlog
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)

from .pii_redactor import redact_value

_TRACING_CONFIGURED = False


def _inject_trace_context(
    _logger: Any, _method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Attach active OpenTelemetry trace_id and span_id to every JSON log entry."""
    span = trace.get_current_span()
    span_ctx = span.get_span_context() if span else None
    if span_ctx and span_ctx.is_valid:
        event_dict["trace_id"] = format(span_ctx.trace_id, "032x")
        event_dict["span_id"] = format(span_ctx.span_id, "016x")
    return event_dict


def _redact_log_event(
    _logger: Any, _method_name: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    """Ensure every logged field is scrubbed for PII and secrets before emission."""
    return redact_value(event_dict)


def configure_logging(
    level: str | None = None,
    stream: TextIO | None = None,
) -> None:
    """Configure structlog to emit PII-scrubbed, trace-correlated JSON logs."""
    raw_level = (level or os.getenv("LOG_LEVEL", "INFO")).strip().upper()
    numeric_level = logging.getLevelNamesMapping().get(raw_level, logging.INFO)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            _inject_trace_context,
            _redact_log_event,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        logger_factory=structlog.PrintLoggerFactory(file=stream or sys.stderr),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str = "support_triage_agent") -> Any:
    """Return a bound structured logger."""
    return structlog.get_logger(logger_name=name)


def _build_exporter(exporter_kind: str) -> SpanExporter | None:
    """Create the requested OpenTelemetry span exporter (console, otlp, or gcp)."""
    if exporter_kind == "console":
        return ConsoleSpanExporter()
    if exporter_kind == "otlp":
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # type: ignore[import-not-found]
                OTLPSpanExporter,
            )

            endpoint = os.getenv("OTLP_ENDPOINT", "http://127.0.0.1:4318/v1/traces")
            return OTLPSpanExporter(endpoint=endpoint)
        except ImportError:
            return None
    if exporter_kind == "gcp":
        try:
            from opentelemetry.exporter.cloud_trace import (  # type: ignore[import-not-found]
                CloudTraceSpanExporter,
            )

            return CloudTraceSpanExporter()
        except ImportError:
            return None
    return None


def configure_tracing(
    service_name: str = "support-triage-agent",
    exporter_kind: str | None = None,
    extra_exporter: SpanExporter | None = None,
) -> TracerProvider:
    """Initialize OpenTelemetry TracerProvider for end-to-end distributed tracing."""
    global _TRACING_CONFIGURED

    current = trace.get_tracer_provider()
    if isinstance(current, TracerProvider):
        provider = current
    else:
        provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        trace.set_tracer_provider(provider)

    if not _TRACING_CONFIGURED:
        kind = (exporter_kind or os.getenv("TRACE_EXPORTER", "none")).strip().lower()
        exporter = _build_exporter(kind)
        if exporter is not None:
            processor = (
                SimpleSpanProcessor(exporter)
                if kind == "console"
                else BatchSpanProcessor(exporter)
            )
            provider.add_span_processor(processor)
        _TRACING_CONFIGURED = True

    if extra_exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(extra_exporter))

    return provider


def get_tracer(name: str = "support_triage_agent") -> trace.Tracer:
    """Return an OpenTelemetry tracer (auto-initializing the provider once)."""
    configure_tracing()
    return trace.get_tracer(name)
