import atexit
import json
import uuid
from collections.abc import Iterator
from typing import Any

import httpx2
import openai
import pytest
import sentry_sdk
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry import metrics, trace
from opentelemetry.instrumentation.httpx import HTTPX2ClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from pydantic import BaseModel
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from testcontainers.community.postgres import PostgresContainer

from brzask import telemetry
from brzask.clients.embeddings import Embedder
from brzask.clients.llm import LLMClient, LLMError
from brzask.config.settings import TelemetrySettings
from brzask.db.models import EMBEDDING_DIMENSIONS, RunKind
from brzask.db.session import create_db_engine
from brzask.services.notify import AppriseNotifier, Message
from brzask.services.open_rate import register_open_rate
from brzask.services.runs import RunContext, SkipRunError, run_pipeline

# The global tracer provider can be set once per process; every test shares it.
_EXPORTER = InMemorySpanExporter()
_PROVIDER = TracerProvider()
_PROVIDER.add_span_processor(SimpleSpanProcessor(_EXPORTER))
trace.set_tracer_provider(_PROVIDER)


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    _EXPORTER.clear()
    yield _EXPORTER
    _EXPORTER.clear()


def openai_client(*responses: httpx2.Response) -> openai.OpenAI:
    queue = list(responses)
    return openai.OpenAI(
        base_url="https://llm.test/v1",
        api_key="k",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(lambda _: queue.pop(0))),
    )


def chat(content: str = "ok") -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "1",
            "object": "chat.completion",
            "created": 0,
            "model": "test/model-2026",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": content},
                }
            ],
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "total_tokens": 150,
                "cost": 0.0004,
            },
        },
    )


def only(exporter: InMemorySpanExporter) -> ReadableSpan:
    [span] = exporter.get_finished_spans()
    return span


def test_llm_call_span_has_model_tokens_and_cost(spans: InMemorySpanExporter) -> None:
    LLMClient(openai_client(chat()), "test/model").complete("p", purpose="ranking")

    span = only(spans)
    assert span.name == "chat test/model"
    assert span.kind is trace.SpanKind.CLIENT
    attributes: dict[str, Any] = dict(span.attributes or {})
    assert attributes == {
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": "test/model",
        "gen_ai.response.model": "test/model-2026",
        "gen_ai.usage.input_tokens": 120,
        "gen_ai.usage.output_tokens": 30,
        "brzask.purpose": "ranking",
        "brzask.cost_usd": 0.0004,
    }
    assert span.status.status_code is StatusCode.UNSET


def test_one_span_covers_the_retries(spans: InMemorySpanExporter) -> None:
    client = openai_client(httpx2.Response(503, json={}), chat())

    LLMClient(client, "test/model", sleep=lambda _: None).complete("p", purpose="ranking")

    assert len(spans.get_finished_spans()) == 1


def test_a_failed_call_marks_the_span(spans: InMemorySpanExporter) -> None:
    client = openai_client(httpx2.Response(400, json={"error": {"message": "bad request"}}))

    with pytest.raises(LLMError):
        LLMClient(client, "test/model").complete("p", purpose="selection")

    span = only(spans)
    assert span.status.status_code is StatusCode.ERROR
    assert [event.name for event in span.events] == ["exception"]
    assert "gen_ai.usage.input_tokens" not in (span.attributes or {})


def test_embedding_call_span(spans: InMemorySpanExporter) -> None:
    body = {
        "object": "list",
        "model": "test/embed",
        "data": [{"object": "embedding", "index": 0, "embedding": [1.0] * EMBEDDING_DIMENSIONS}],
        "usage": {"prompt_tokens": 9, "total_tokens": 9},
    }
    client = openai_client(httpx2.Response(200, content=json.dumps(body)))

    Embedder(client, "test/embed").embed(["text"], "document", purpose="dedup")

    attributes = dict(only(spans).attributes or {})
    assert attributes["gen_ai.operation.name"] == "embeddings"
    assert attributes["gen_ai.usage.input_tokens"] == 9
    assert attributes["gen_ai.usage.output_tokens"] == 0
    assert attributes["brzask.purpose"] == "dedup"
    assert "brzask.cost_usd" not in attributes  # the provider reported none


# --- setup_telemetry -----------------------------------------------------------


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Replace everything with global effects by recorders."""
    recorded: dict[str, list[Any]] = {
        "tracer": [],
        "meter": [],
        "httpx2": [],
        "sql": [],
        "sentry": [],
        "atexit": [],
    }
    monkeypatch.setattr(atexit, "register", lambda *args: recorded["atexit"].append(args))
    monkeypatch.setattr(trace, "set_tracer_provider", recorded["tracer"].append)
    monkeypatch.setattr(metrics, "set_meter_provider", recorded["meter"].append)
    monkeypatch.setattr(
        HTTPX2ClientInstrumentor, "instrument", lambda self: recorded["httpx2"].append(1)
    )
    monkeypatch.setattr(
        SQLAlchemyInstrumentor, "instrument", lambda self, **kw: recorded["sql"].append(kw)
    )
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: recorded["sentry"].append(kw))
    monkeypatch.setattr(sentry_sdk, "set_tag", lambda *args: None)
    return recorded


def test_nothing_is_set_up_by_default(calls: dict[str, list[Any]]) -> None:
    telemetry.setup_telemetry(TelemetrySettings(), component="cli")

    assert all(not recorded for recorded in calls.values())


def test_an_otlp_endpoint_turns_on_traces_metrics_and_instrumentation(
    calls: dict[str, list[Any]],
) -> None:
    settings = TelemetrySettings.model_validate(
        {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/", "OTEL_SERVICE_NAME": "brzask-dev"}
    )

    telemetry.setup_telemetry(settings, component="worker")

    [provider] = calls["tracer"]
    resource = dict(provider.resource.attributes)
    assert resource["service.name"] == "brzask-dev"
    assert resource["brzask.component"] == "worker"
    assert len(calls["meter"]) == 1
    assert calls["httpx2"] == [1]
    assert calls["sql"] == [{"skip_dep_check": True}]
    assert calls["sentry"] == []
    # The SDK providers flush what is buffered when the process ends, so a run
    # started from the command line is exported too.
    assert provider.shutdown in [args[0] for args in calls["atexit"]]
    assert calls["meter"][0]._atexit_handler is not None


def test_a_sentry_dsn_turns_on_error_reports_only(calls: dict[str, list[Any]]) -> None:
    settings = TelemetrySettings.model_validate(
        {"SENTRY_DSN": "https://key@sentry.example/1", "SENTRY_ENVIRONMENT": "staging"}
    )

    telemetry.setup_telemetry(settings, component="api")

    [options] = calls["sentry"]
    assert options["dsn"] == "https://key@sentry.example/1"
    assert options["environment"] == "staging"
    assert options["data_collection"]["user_info"] is False
    assert options["data_collection"]["stack_frame_variables"] is False
    assert options["release"].startswith("brzask@")
    assert calls["tracer"] == []


def test_sql_queries_produce_spans(
    spans: InMemorySpanExporter, postgres: PostgresContainer
) -> None:
    instrumentor = SQLAlchemyInstrumentor()  # type: ignore[no-untyped-call]
    telemetry.instrument_sqlalchemy()
    try:
        engine = create_db_engine(postgres.get_connection_url())
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        engine.dispose()
    finally:
        instrumentor.uninstrument()

    statements = [
        dict(span.attributes or {}).get("db.statement") for span in spans.get_finished_spans()
    ]
    assert "SELECT 1" in statements


def test_spans_hide_feed_tokens(spans: InMemorySpanExporter) -> None:
    app = FastAPI()

    @app.get("/feed")
    def feed() -> dict[str, str]:
        return {}

    telemetry.instrument_app(app)
    TestClient(app).get("/feed", params={"token": "brz_secret", "x": "1"})

    finished = spans.get_finished_spans()
    assert finished
    values = [str(v) for span in finished for v in (span.attributes or {}).values()]
    assert any("token=REDACTED" in v for v in values)
    assert not any("brz_secret" in v for v in values)


def test_sentry_events_hide_feed_tokens(calls: dict[str, list[Any]]) -> None:
    telemetry.setup_telemetry(
        TelemetrySettings.model_validate({"SENTRY_DSN": "https://key@sentry.example/1"}),
        component="api",
    )
    [options] = calls["sentry"]
    event: dict[str, Any] = {
        "request": {
            "url": "https://news.example/feed?token=brz_secret",
            "query_string": "token=brz_secret",
        },
        "breadcrumbs": {
            "values": [
                {"message": "GET /feed?token=brz_secret", "data": {"url": "/feed?token=brz_secret"}}
            ]
        },
    }

    scrubbed = options["before_send"](json.loads(json.dumps(event)), {})
    assert "brz_secret" not in json.dumps(scrubbed)
    assert scrubbed["request"]["query_string"] == "token=REDACTED"


# --- pipeline runs -------------------------------------------------------------


def named(exporter: InMemorySpanExporter, name: str) -> ReadableSpan:
    [span] = [span for span in exporter.get_finished_spans() if span.name == name]
    return span


def test_a_run_is_one_trace(spans: InMemorySpanExporter, sessions: sessionmaker[Session]) -> None:
    def pipeline(context: RunContext) -> None:
        with telemetry.api_call_span("chat", "m", "ranking"):
            pass

    run = run_pipeline(sessions, RunKind.DIGEST, dry_run=True, pipelines={RunKind.DIGEST: pipeline})

    root = named(spans, "pipeline digest")
    call = named(spans, "chat m")
    assert call.parent is not None and call.parent.span_id == root.context.span_id
    assert dict(root.attributes or {}) == {
        "brzask.run_id": str(run.id),
        "brzask.run.kind": "digest",
        "brzask.run.dry_run": True,
        "brzask.run.status": "ok",
    }


def test_interrupted_run_ends_its_span(
    spans: InMemorySpanExporter, sessions: sessionmaker[Session]
) -> None:
    def pipeline(context: RunContext) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_pipeline(sessions, RunKind.REVIEW, pipelines={RunKind.REVIEW: pipeline})

    root = named(spans, "pipeline review")
    assert (root.attributes or {})["brzask.run.status"] == "failed"
    assert root.status.status_code is StatusCode.ERROR


def test_skipped_run_span_is_not_an_error(
    spans: InMemorySpanExporter, sessions: sessionmaker[Session]
) -> None:
    def pipeline(context: RunContext) -> None:
        raise SkipRunError("paused")

    run_pipeline(sessions, RunKind.VISITED, pipelines={RunKind.VISITED: pipeline})

    root = named(spans, "pipeline visited")
    assert (root.attributes or {})["brzask.run.status"] == "skipped"
    assert root.status.status_code is not StatusCode.ERROR


def test_open_rate_collection_is_not_traced(
    spans: InMemorySpanExporter, postgres: PostgresContainer
) -> None:
    instrumentor = SQLAlchemyInstrumentor()  # type: ignore[no-untyped-call]
    telemetry.instrument_sqlalchemy()
    engine = create_db_engine(postgres.get_connection_url())
    try:
        reader = InMemoryMetricReader()
        register_open_rate(
            sessionmaker(engine), MeterProvider(metric_readers=[reader]).get_meter("t")
        )
        with engine.connect() as connection:  # a query of the app itself: traced
            connection.execute(text("SELECT 1"))
        traced = len(spans.get_finished_spans())

        reader.get_metrics_data()

        # Every scrape and export reads the database; none of it becomes a trace.
        assert len(spans.get_finished_spans()) == traced
    finally:
        engine.dispose()
        instrumentor.uninstrument()


def test_sentry_gets_no_notification_urls(monkeypatch: pytest.MonkeyPatch, hook_url: str) -> None:
    events: list[Any] = []

    class Capture(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            events.extend(item.get_event() for item in envelope.items)

    real_init = sentry_sdk.init

    def init(**options: Any) -> None:
        real_init(**options, transport=Capture(options))

    monkeypatch.setattr(sentry_sdk, "init", init)
    try:
        telemetry.setup_telemetry(
            TelemetrySettings.model_validate({"SENTRY_DSN": "https://key@sentry.example/1"}),
            component="worker",
        )
        assert AppriseNotifier([hook_url]).send(Message("t", "b")) is True
        sentry_sdk.capture_message("run failed")
        sentry_sdk.flush()
    finally:
        real_init()  # no DSN: reports off again

    assert events
    assert "secret-path-token" not in json.dumps(events)


@pytest.fixture
def sentry_envelopes(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """What Sentry would receive, through the real SDK and the app's options."""
    sent: list[str] = []

    class Capture(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            sent.extend(item.get_bytes().decode("utf-8", "replace") for item in envelope.items)

    real_init = sentry_sdk.init

    def init(**options: Any) -> None:
        real_init(**options, transport=Capture(options))

    monkeypatch.setattr(sentry_sdk, "init", init)
    telemetry.setup_telemetry(
        TelemetrySettings.model_validate({"SENTRY_DSN": "https://key@sentry.example/1"}),
        component="api",
    )
    yield sent
    real_init()  # no DSN: reports off again


def test_sentry_gets_no_secrets_of_a_failed_request(sentry_envelopes: list[str]) -> None:
    # Made at run time: a report also holds the lines of source around each frame.
    secrets = [uuid.uuid4().hex for _ in range(7)]
    password, note, cookie, credentials, csrf, user, header = secrets
    app = FastAPI()

    class Login(BaseModel):
        password: str
        note: str

    @app.post("/login")
    def login(body: Login) -> None:
        raise RuntimeError("failed")

    client = TestClient(app, raise_server_exceptions=False)
    client.post(
        "/login",
        json={"username": "owner", "password": password, "note": note},
        cookies={"brzask_session": cookie},
        headers={
            "Authorization": f"Basic {credentials}",
            "X-CSRF-Token": csrf,
            "Remote-User": user,
            "X-Proxy-Secret": header,
        },
    )
    sentry_sdk.flush()

    report = "".join(sentry_envelopes)
    assert "RuntimeError" in report
    assert "/login" in report
    for secret in secrets:
        assert secret not in report


def test_sentry_gets_no_local_variables(sentry_envelopes: list[str]) -> None:
    secret = uuid.uuid4().hex

    def fails(innocent_name: str) -> None:
        raise RuntimeError(f"failed after {len(innocent_name)} characters")

    try:
        fails(f"ntfys://{secret}@ntfy.sh/topic")
    except RuntimeError as error:
        sentry_sdk.capture_exception(error)
    sentry_sdk.flush()

    report = "".join(sentry_envelopes)
    assert "failed after" in report
    assert secret not in report
