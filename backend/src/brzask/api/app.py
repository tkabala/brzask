"""The HTTP application.

The JSON API lives under `/api/v1`; its OpenAPI document (`/api/v1/openapi.json`)
is the contract the frontend client is generated from. `/open` (links that
record an open), `/feed` (the digest as Atom), probes (`/healthz`, `/readyz`)
and `/metrics` sit at the root: the first two end up in feed readers and
mail, the others where
orchestrators and scrapers expect them. The built web app, when given, takes
every other path.

With BASE_URL, everything is served under its path (e.g. `/brzask/`), and
also without it: proxies that strip the prefix and probes that never knew
it reach the same routes.
"""

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any

import anyio.to_thread
from fastapi import APIRouter, Depends, FastAPI
from fastapi.openapi.utils import get_openapi
from opentelemetry.metrics import MeterProvider
from prometheus_client import CollectorRegistry
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from starlette.routing import Route

from brzask import __version__
from brzask.api import (
    articles,
    auth,
    catalogue,
    changes,
    conversations,
    deep_dives,
    digests,
    feed,
    health,
    interests,
    metrics,
    opens,
    problems,
    profiles,
    runs,
    search,
    security,
    sources,
    status,
    web,
)
from brzask.api.auth import Auth, require_admin, require_user
from brzask.api.clients import ApiClients
from brzask.api.profiles import get_current_profile
from brzask.config import get_settings
from brzask.config.settings import AuthSettings, ServerSettings
from brzask.db.models import RunKind, UserRole
from brzask.log import get_logger
from brzask.mcp.runs import BackgroundRuns
from brzask.mcp.server import McpDeps, McpEndpoint, build_mcp
from brzask.repositories import ConversationRepository, DeepDiveRepository
from brzask.services import users
from brzask.services.conversation.search import SearchWorker
from brzask.services.deep_dive.runner import DeepDiveRunner
from brzask.services.open_rate import register_open_rate
from brzask.services.runs import Pipeline, sweep_abandoned
from brzask.telemetry import instrument_app

log = get_logger(__name__)

API_PREFIX = "/api/v1"
OPENAPI_URL = f"{API_PREFIX}/openapi.json"
DOCS_URL = f"{API_PREFIX}/docs"


def seed_users(sessions: sessionmaker[Session], auth: Auth) -> None:
    """In password mode, give the first admin AUTH_PASSWORD_HASH while no admin can log in."""
    if auth.mode != "password":
        return
    with sessions.begin() as session:
        if auth.settings.password_hash is not None:
            seeded = users.seed_password(session, auth.settings.password_hash.get_secret_value())
            if seeded is not None:
                log.info(
                    "password of the first admin set from AUTH_PASSWORD_HASH", user=seeded.username
                )
        if not any(
            users.can_log_in(user) and user.role is UserRole.ADMIN
            for user in users.list_users(session)
        ):
            log.warning("no admin can log in: set a password with `brzask users passwd <name>`")


def create_app(
    sessions: sessionmaker[Session],
    *,
    metrics_registry: CollectorRegistry,
    meter_provider: MeterProvider | None = None,
    clients: ApiClients | None = None,
    auth_settings: AuthSettings | None = None,
    server: ServerSettings | None = None,
    web_dir: Path | None = None,
    pipelines: Mapping[RunKind, Pipeline] | None = None,
    replay: Callable[[int, Sequence[int]], Pipeline] | None = None,
    deep_dive_runner: DeepDiveRunner | None = None,
    conversation_search: SearchWorker | None = None,
) -> FastAPI:
    """`metrics_registry` is what `/metrics` renders; the meter provider (the
    global one unless given) must feed it through a Prometheus reader; `clients`
    reach outside services (embeddings, feed lookup) and `auth_settings` say who
    may use the API; `server` gives BASE_URL; all three come from the settings
    unless given. `web_dir` is the built web app to serve at `/`; without it only
    the API is served. `pipelines` replaces the real ones for runs agents start,
    and `replay` the replay runs they start (days, sources left out);
    `deep_dive_runner` writes the deep dives readers ask for and
    `conversation_search` runs the search rounds they ask for under an answer."""
    server = server or get_settings().server
    clients = clients or ApiClients()
    agent_runs = BackgroundRuns(sessions, pipelines)
    runner = deep_dive_runner or DeepDiveRunner(sessions)
    searches = conversation_search or SearchWorker(sessions)
    deps = McpDeps(sessions, clients, agent_runs)
    if replay is not None:
        deps.replay = replay
    mcp = build_mcp(deps)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await anyio.to_thread.run_sync(seed_users, sessions, app.state.auth)
        await anyio.to_thread.run_sync(sweep_abandoned, sessions, datetime.now(UTC))
        await anyio.to_thread.run_sync(_fail_interrupted_dives, sessions)
        await anyio.to_thread.run_sync(_settle_interrupted_answers, sessions)
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await anyio.to_thread.run_sync(agent_runs.close)
            await anyio.to_thread.run_sync(app.state.deep_dives.close)
            await anyio.to_thread.run_sync(app.state.conversation_search.close)

    app = FastAPI(
        lifespan=lifespan,
        # The committed document has no servers; the client adds its own base URL.
        root_path_in_servers=False,
        title="brzask",
        version=__version__,
        summary="Self-hosted daily news digest.",
        openapi_url=OPENAPI_URL,
        docs_url=DOCS_URL,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
        # Operation IDs are the route function names, e.g. list_sources, so the
        # generated client reads naturally.
        generate_unique_id_function=lambda route: route.name,
    )
    app.state.sessions = sessions
    app.state.metrics_registry = metrics_registry
    app.state.clients = clients
    app.state.deep_dives = runner
    app.state.conversation_search = searches
    app.state.auth = Auth(
        auth_settings or get_settings().auth,
        root_path=server.root_path,
        public_url=server.public_url,
    )
    if app.state.auth.mode == "none":
        log.warning(
            "AUTH_MODE=none: NO LOGIN. Anyone who can reach this server can read "
            "and change everything. Use it only on a machine nobody else can reach."
        )
    problems.install(app)

    # What one profile reads and changes; a profile of anybody else is a 404.
    profile_api = APIRouter(
        prefix=f"{API_PREFIX}/profiles/{{slug}}",
        dependencies=[Depends(require_user), Depends(get_current_profile)],
        responses=problems.responses(HTTPStatus.UNAUTHORIZED, HTTPStatus.NOT_FOUND),
    )
    for module in (digests, articles, deep_dives, conversations, search, interests, sources):
        profile_api.include_router(module.router)
    profile_api.include_router(catalogue.profile_router)
    # Shared by every profile: the catalogue of feeds, the pipelines and their history.
    admin_api = APIRouter(
        prefix=API_PREFIX,
        dependencies=[Depends(require_user), Depends(require_admin)],
        responses=problems.responses(HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN),
    )
    for module in (catalogue, changes, runs, status):
        admin_api.include_router(module.router)
    me_api = APIRouter(
        prefix=API_PREFIX,
        dependencies=[Depends(require_user)],
        responses=problems.responses(HTTPStatus.UNAUTHORIZED),
    )
    me_api.include_router(profiles.router)
    app.include_router(profile_api)
    app.include_router(admin_api)
    app.include_router(me_api)
    app.include_router(auth.router, prefix=API_PREFIX)
    app.include_router(opens.router)
    app.include_router(feed.router)
    app.include_router(health.router)
    app.include_router(metrics.router)
    # An exact route: a mount would answer `/mcp` with a redirect to `/mcp/`.
    app.router.routes.append(
        Route(
            "/mcp",
            McpEndpoint(mcp, app.state.auth, sessions),
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
        )
    )
    script_hashes: list[str] = []
    if web_dir is not None:
        web_app = web.WebApp(web_dir, f"{server.root_path}/")
        script_hashes = security.inline_script_hashes(web_app.index)
        # Last, so every route above wins over a file of the same name.
        app.mount("/", web_app, name="web")
    app.add_middleware(
        security.SecurityHeaders,
        policy=security.app_policy(script_hashes),
        docs_path=DOCS_URL,
    )

    app.openapi = lambda: _openapi(app)  # type: ignore[method-assign]
    instrument_app(app, meter_provider)
    if server.root_path:
        # Outside the instrumentation's middleware, which matches the route
        # before any middleware added with add_middleware runs.
        build = app.build_middleware_stack
        app.build_middleware_stack = lambda: web.PathPrefix(  # type: ignore[method-assign]
            build(), root_path=server.root_path
        )
    register_open_rate(
        sessions, meter_provider.get_meter("brzask.digest") if meter_provider else None
    )
    return app


def _openapi(app: FastAPI) -> dict[str, Any]:
    """The OpenAPI document, with validation errors described as problems."""
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title, version=app.version, summary=app.summary, routes=app.routes
    )
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    problem = problems.Problem.model_json_schema(ref_template="#/components/schemas/{model}")
    components.update(problem.pop("$defs", {}))
    components["Problem"] = problem
    components.pop("HTTPValidationError", None)
    components.pop("ValidationError", None)
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            if "422" in operation.get("responses", {}):
                operation["responses"]["422"] = {
                    "description": HTTPStatus.UNPROCESSABLE_CONTENT.phrase,
                    "content": {
                        problems.MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/Problem"}}
                    },
                }
    app.openapi_schema = schema
    return schema


def _fail_interrupted_dives(sessions: sessionmaker[Session]) -> None:
    """Dives left queued or running by a stopped API will not finish; say so.

    A database error is logged, not raised, as in `sweep_abandoned`.
    """
    try:
        with sessions.begin() as session:
            count = DeepDiveRepository(session).fail_interrupted(datetime.now(UTC))
    except SQLAlchemyError as error:
        # Housekeeping only: a database that is not up yet must not stop the
        # process from starting; the next start checks again.
        log.warning("interrupted deep dives not checked", error=str(error))
        return
    if count:
        log.info("deep dives interrupted by a restart", count=count)


def _settle_interrupted_answers(sessions: sessionmaker[Session]) -> None:
    """Answers left in progress by a stopped API will not finish; keep what they had."""
    try:
        with sessions.begin() as session:
            count = ConversationRepository(session).settle_interrupted(datetime.now(UTC))
    except SQLAlchemyError as error:
        # Housekeeping only, as for deep dives: the next start checks again.
        log.warning("interrupted answers not checked", error=str(error))
        return
    if count:
        log.info("answers interrupted by a restart", count=count)
