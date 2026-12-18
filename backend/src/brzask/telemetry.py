"""Traces, metrics and error reports.

Everything is off by default, except the metrics the API serves on `/metrics`.
`OTEL_EXPORTER_OTLP_ENDPOINT` turns on traces and metrics over OTLP/HTTP, with
spans for incoming and outgoing HTTP requests, SQL queries and every LLM and
embedding call; `SENTRY_DSN` turns on error reports. Without them, the
OpenTelemetry API calls in the code are no-ops.
"""

import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import sentry_sdk
from fastapi import FastAPI
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPX2ClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.metrics import MeterProvider as MeterProviderAPI
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span

from brzask import __version__
from brzask.clients.apprise_log import apprise_active
from brzask.clients.usage import CallUsage
from brzask.config.settings import TelemetrySettings
from brzask.log import get_logger, redact_tokens

if TYPE_CHECKING:  # the SDK declares its option types only for type checkers
    from sentry_sdk._types import DataCollectionUserOptions

log = get_logger(__name__)

tracer = trace.get_tracer("brzask")

# HTTP spans and metrics follow the stable semantic conventions (`http.route`,
# durations in seconds); the instrumentations still default to an older set.
# Read once, when the first instrumentation is set up.
os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")


# All of a request that a Sentry event keeps.
_REQUEST_KEPT = ("method", "url", "query_string")

# What the Sentry SDK may collect on its own; it collects nearly everything unless told.
_DATA_COLLECTION: "DataCollectionUserOptions" = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {"request": {"mode": "off"}},
    "http_bodies": [],
    # Kept for the error's context; `before_send` redacts the feed's token.
    "url_query_params": {"mode": "denylist"},
    # Prompts and replies hold what readers wrote and follow.
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    # A stack frame's variables hold whatever the code was handling: the login
    # password, the session cookie in the ASGI scope, notification URLs, API
    # keys. Many have no shape a filter could recognise.
    "stack_frame_variables": False,
}


def setup_telemetry(
    settings: TelemetrySettings, *, component: str, metric_readers: Sequence[MetricReader] = ()
) -> None:
    """Configure what the settings turn on; `component` is e.g. "api", "worker" or "cli".

    `metric_readers` collect metrics even without an OTLP endpoint (the API's
    `/metrics`); traces are exported only to the endpoint.
    """
    if settings.sentry_dsn is not None:
        sentry_sdk.init(
            dsn=settings.sentry_dsn.get_secret_value(),
            environment=settings.sentry_environment,
            release=f"brzask@{__version__}",
            data_collection=_DATA_COLLECTION,
            traces_sample_rate=0,  # traces go to OpenTelemetry
            # Sentry copies the request's query string as it is, the feed's token included.
            before_send=_redact_event_tokens,
            before_breadcrumb=_drop_notification_requests,
        )
        sentry_sdk.set_tag("component", component)
        log.info("sentry enabled", environment=settings.sentry_environment)

    resource = Resource.create(
        {
            SERVICE_NAME: settings.service_name,
            SERVICE_VERSION: __version__,
            "brzask.component": component,
        }
    )
    if settings.otlp_endpoint is None:
        if metric_readers:
            metrics.set_meter_provider(
                MeterProvider(resource=resource, metric_readers=list(metric_readers))
            )
        return
    endpoint = str(settings.otlp_endpoint).rstrip("/")
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces"))
    )
    trace.set_tracer_provider(tracer_provider)
    reader = PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=f"{endpoint}/v1/metrics"))
    metrics.set_meter_provider(
        MeterProvider(resource=resource, metric_readers=[reader, *metric_readers])
    )

    # opentelemetry-instrumentation 0.67b1 dropped the annotations on __init__
    HTTPX2ClientInstrumentor().instrument()  # type: ignore[no-untyped-call]
    instrument_sqlalchemy()
    log.info("telemetry enabled", endpoint=endpoint, service=settings.service_name)


def instrument_app(app: FastAPI, meter_provider: MeterProviderAPI | None = None) -> None:
    """Trace and measure requests to `app`, except probes and metric scrapes.

    Uses the global tracer and meter providers unless `meter_provider` is given.
    """
    FastAPIInstrumentor.instrument_app(
        app,
        meter_provider=meter_provider,
        excluded_urls="/healthz,/readyz,/metrics",
        server_request_hook=_redact_span_tokens,
    )


def _drop_notification_requests(crumb: Any, _hint: Any) -> Any:
    """Drop the breadcrumb of an HTTP request Apprise makes: its URL holds the token."""
    if crumb.get("category") == "httplib" and apprise_active():
        return None
    return crumb


def _redact_event_tokens(event: Any, _hint: Any) -> Any:
    """The Sentry event with every `token=` value replaced and no request headers or body.

    Headers and bodies have no filter that would do: the CSRF token, the header a
    proxy names its user in and what a reader writes all pass the SDK's own.
    """
    request = event.get("request")
    if isinstance(request, dict):
        event["request"] = {key: request[key] for key in _REQUEST_KEPT if key in request}
    return _redacted(event)


def _redacted(value: Any) -> Any:
    if isinstance(value, str):
        return redact_tokens(value)
    if isinstance(value, dict):
        return {key: _redacted(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redacted(item) for item in value]
    return value


def _redact_span_tokens(span: Span, scope: dict[str, Any]) -> None:
    """Keep a token in the request's query (the feed's URL) out of the span."""
    if not span.is_recording():
        return
    attributes = getattr(span, "attributes", None) or {}
    for key, value in attributes.items():
        if isinstance(value, str) and "token=" in value:
            span.set_attribute(key, redact_tokens(value))


def instrument_sqlalchemy() -> None:
    """Trace SQL queries of engines created from now on.

    The instrumentation declares support only below SQLAlchemy 2.1 and would
    silently do nothing; it relies on engine events that 2.1 still has, and
    tests check that queries produce spans.
    """
    SQLAlchemyInstrumentor().instrument(skip_dep_check=True)  # type: ignore[no-untyped-call]


class CallSpan:
    """Handle on the span of one API call, to attach what the call used."""

    def __init__(self, span: Span) -> None:
        self.span = span

    def record(self, usage: CallUsage) -> None:
        self.span.set_attribute("gen_ai.response.model", usage.model)
        self.span.set_attribute("gen_ai.usage.input_tokens", usage.input_tokens)
        self.span.set_attribute("gen_ai.usage.output_tokens", usage.output_tokens)
        if usage.cost_usd is not None:
            self.span.set_attribute("brzask.cost_usd", usage.cost_usd)


@contextmanager
def api_call_span(operation: str, model: str, purpose: str) -> Iterator[CallSpan]:
    """A span around one LLM or embedding call, retries included.

    Attribute names follow the OpenTelemetry GenAI conventions where they exist;
    an exception is recorded on the span, which is marked as failed.
    """
    with tracer.start_as_current_span(
        f"{operation} {model}",
        kind=trace.SpanKind.CLIENT,
        attributes={
            "gen_ai.operation.name": operation,
            "gen_ai.request.model": model,
            "brzask.purpose": purpose,
        },
    ) as span:
        yield CallSpan(span)
