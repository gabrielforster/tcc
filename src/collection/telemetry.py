"""Traces, metrics and logs for the two servers, over OpenTelemetry. Off unless asked."""

import logging
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import metrics, trace

from collection.config import settings

logger = logging.getLogger(__name__)

tracer = trace.get_tracer("collection")
_meter = metrics.get_meter("collection")

# Seconds; the SDK's default buckets assume milliseconds.
_SECONDS = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60]

SCORING_BATCH = _meter.create_histogram(
    "collection.scoring.batch_size",
    unit="{receivable}",
    description="Receivables scored in one /score request.",
    explicit_bucket_boundaries_advisory=[1, 5, 10, 25, 50, 100, 250, 500, 1000, 5000],
)
SCORING_DURATION = _meter.create_histogram(
    "collection.scoring.duration",
    unit="s",
    description="Time to score one batch, model prediction and ranking.",
    explicit_bucket_boundaries_advisory=_SECONDS,
)
RETRIEVAL_DURATION = _meter.create_histogram(
    "collection.retrieval.duration",
    unit="s",
    description="Time to retrieve passages for one customer message, every query included.",
    explicit_bucket_boundaries_advisory=_SECONDS,
)
RETRIEVAL_TOP_SCORE = _meter.create_histogram(
    "collection.retrieval.top_score",
    unit="1",
    description="Cosine similarity of the best passage retrieved for a message.",
    explicit_bucket_boundaries_advisory=[0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0],
)
RESPONDER_DURATION = _meter.create_histogram(
    "collection.responder.duration",
    unit="s",
    description="Time the responder took to write one answer, the LLM call included.",
    explicit_bucket_boundaries_advisory=_SECONDS,
)
RESPONDER_FALLBACKS = _meter.create_counter(
    "collection.responder.fallbacks",
    unit="{answer}",
    description="LLM answers replaced by the template: generation failed or overran its budget.",
)
LLM_TOKENS = _meter.create_counter(
    "collection.llm.tokens",
    unit="{token}",
    description="Tokens the LLM read and wrote, by direction.",
)
COMPLIANCE_CHECKS = _meter.create_counter(
    "collection.compliance.checks",
    unit="{message}",
    description="Outbound messages checked against their brief, by outcome.",
)
COMPLIANCE_VIOLATIONS = _meter.create_counter(
    "collection.compliance.violations",
    unit="{violation}",
    description="What the compliance check found wrong, by kind.",
)
ESCALATIONS = _meter.create_counter(
    "collection.escalations",
    unit="{event}",
    description="Conversations handed to a person, by reason.",
)
VOICE_TURN_DURATION = _meter.create_histogram(
    "collection.voice.turn.duration",
    unit="s",
    description="One call turn, split by stage: endpointing, stt, agent, tts_first_audio, total.",
    explicit_bucket_boundaries_advisory=_SECONDS,
)

_state: dict[str, Any] = {"enabled": False}


def enabled() -> bool:
    return bool(_state["enabled"])


def endpoint() -> str:
    """The collector's base URL, or empty when telemetry is off."""
    return (settings.otel_exporter_otlp_endpoint or "").strip().rstrip("/")


def setup(service_name: str, *, span_exporter=None, metric_reader=None) -> bool:
    """Install the SDK and export to the collector; True when telemetry is on."""
    if _state["enabled"]:
        return True
    url = endpoint()
    testing = span_exporter is not None or metric_reader is not None
    if not url and not testing:
        return False
    try:
        _install(service_name, url, span_exporter, metric_reader)
    except ImportError as error:
        # Missing `otel` extra: run without telemetry rather than refuse to serve.
        logger.warning("telemetry is configured but unavailable (uv sync --extra otel): %s", error)
        return False
    _state["enabled"] = True
    return True


def _install(service_name: str, url: str, span_exporter, metric_reader) -> None:
    from opentelemetry.instrumentation.requests import RequestsInstrumentor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    # Stable HTTP semconv names, which the dashboards query; must be set before instrumenting.
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")

    environment = settings.deployment_environment
    resource = Resource.create(
        {
            "service.name": os.environ.get("OTEL_SERVICE_NAME") or service_name,
            "service.version": settings.app_version,
            # Dashboards filter on the legacy key; `.name` is the current convention.
            "deployment.environment": environment,
            "deployment.environment.name": environment,
        }
    )

    tracer_provider = TracerProvider(resource=resource)
    if span_exporter is not None:
        tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        tracer_provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{url}/v1/traces"))
        )
    trace.set_tracer_provider(tracer_provider)

    if metric_reader is None:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        # A 1-minute rate() needs several samples.
        metric_reader = PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=f"{url}/v1/metrics"), export_interval_millis=15_000
        )
    metrics.set_meter_provider(MeterProvider(resource=resource, metric_readers=[metric_reader]))

    # The exporters suppress their own requests instrumentation, so exports are not traced.
    RequestsInstrumentor().instrument()

    if url and span_exporter is None:
        _install_logs(resource, url)


def _install_logs(resource, url: str) -> None:
    """Ship log records to the collector, each stamped with the trace it was written in."""
    from opentelemetry._logs import set_logger_provider
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.instrumentation.logging import LoggingInstrumentor
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

    provider = LoggerProvider(resource=resource)
    provider.add_log_record_processor(
        BatchLogRecordProcessor(OTLPLogExporter(endpoint=f"{url}/v1/logs"))
    )
    set_logger_provider(provider)
    # No inject_trace_context: the record carries the trace id natively.
    LoggingInstrumentor().instrument(log_handler_level=logging.INFO)

    stderr = logging.StreamHandler(sys.stderr)
    stderr.setLevel(logging.WARNING)
    stderr.setFormatter(_TraceFormatter())
    logging.getLogger().addHandler(stderr)
    app_logger = logging.getLogger("collection")
    if app_logger.level == logging.NOTSET or app_logger.level > logging.INFO:
        app_logger.setLevel(logging.INFO)


class _TraceFormatter(logging.Formatter):
    """`LEVEL logger [trace_id=...] message`, the id read from the span the record is in."""

    def __init__(self) -> None:
        super().__init__("%(levelname)s %(name)s [trace_id=%(trace_id)s] %(message)s")

    def formatMessage(self, record: logging.LogRecord) -> str:
        context = trace.get_current_span().get_span_context()
        trace_id = format(context.trace_id, "032x") if context.is_valid else "-"
        return self._style._fmt % {**record.__dict__, "trace_id": trace_id}


def instrument_app(app, service_name: str) -> None:
    """Trace and measure every request to a FastAPI app, when telemetry is on."""
    if not setup(service_name):
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, excluded_urls="/health$")


def instrument_engine(engine) -> None:
    """Trace the queries of one SQLAlchemy engine, when telemetry is on."""
    if not enabled():
        return
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    SQLAlchemyInstrumentor().instrument(engine=engine)


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[trace.Span]:
    """A span named for a step, with attributes that are never None."""
    with tracer.start_as_current_span(name, attributes=_clean(attributes)) as current:
        yield current


@contextmanager
def timed(histogram, **attributes: Any) -> Iterator[dict[str, Any]]:
    """Record how long the block took on `histogram`, in seconds."""
    started = time.perf_counter()
    try:
        yield attributes
    finally:
        histogram.record(time.perf_counter() - started, _clean(attributes))


def _clean(attributes: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in attributes.items() if value is not None}


def describe_responder(responder: object) -> dict[str, str]:
    """Provider and model behind a responder, for attributes; empty for the template."""
    client = getattr(responder, "client", None)
    if client is None:
        return {}
    return {
        "gen_ai.provider.name": str(getattr(client, "name", "unknown")),
        "gen_ai.request.model": str(getattr(client, "model", "unknown")),
    }
