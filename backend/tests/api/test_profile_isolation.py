"""Nobody reaches another user's profile, nor a profile their token is not bound to."""

from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from brzask.api.auth import CSRF_HEADER
from brzask.config.settings import AuthSettings
from brzask.db.models import ArticleBrief, BriefBasis, DeepDiveStatus, TokenScope, UserRole
from brzask.services.auth import hash_password
from brzask.services.tokens import create_token
from tests.factories import Factories

METHODS = ("get", "post", "put", "patch", "delete")
PROFILE_PREFIX = "/api/v1/profiles/{slug}"
# Valid bodies, so a refusal is about whose rows they are, not about the body.
BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("post", "/deep-dives"): {"focus": ""},
    ("post", "/conversation/messages"): {"text": "Why?"},
    ("patch", "/interests/{interest_id}"): {"notes": "mine now"},
}
ADMIN_ONLY = "This account cannot change the shared sources or the pipelines."


@pytest.fixture
def auth_settings(password_auth: AuthSettings) -> AuthSettings:
    return password_auth


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


@pytest.fixture
def alices(session: Session, make: Factories) -> dict[str, int]:
    """Rows in the owner's `main`: what nobody else may reach."""
    owner = make.owner()
    make.profile(owner, "alices")
    source = make.source()
    article = make.article(source, digest_date=date(2026, 11, 30))
    dive = make.deep_dive(article, status=DeepDiveStatus.DONE, finished_at=datetime.now(UTC))
    message = make.answer(article, datetime.now(UTC))
    interest = make.interest("Rust")
    session.add(
        ArticleBrief(
            language="en",
            article_id=article.id,
            gist="The gist.",
            points=["one"],
            caveats=[],
            chapters=[],
            basis=BriefBasis.FULL_TEXT,
            model="test/model",
        )
    )
    make.user("bob", role=UserRole.MEMBER, password_hash=hash_password("bobs"))
    session.commit()
    return {
        "article_id": article.id,
        "dive_id": dive.id,
        "message_id": message.id,
        "interest_id": interest.id,
        "source_id": source.id,
    }


def profile_routes(app: FastAPI, slug: str, ids: dict[str, int]) -> list[tuple[str, str, str]]:
    """(method, path, path template after the slug) of every profile operation."""
    routes: list[tuple[str, str, str]] = []
    paths: dict[str, dict[str, Any]] = app.openapi()["paths"]
    for path, operations in paths.items():
        if not path.startswith(PROFILE_PREFIX + "/"):
            continue
        rest = path.removeprefix(PROFILE_PREFIX)
        filled = rest
        for name, value in ids.items():
            filled = filled.replace("{" + name + "}", str(value))
        filled = filled.replace("{day}", "2026-11-30")
        if filled == "/search":
            filled = "/search?q=rust"
        routes.extend(
            (method, f"/api/v1/profiles/{slug}{filled}", rest)
            for method in METHODS
            if method in operations
        )
    return routes


def body(method: str, rest: str) -> dict[str, Any]:
    return next(
        (value for (m, end), value in BODIES.items() if m == method and rest.endswith(end)), {}
    )


def walk(
    client: TestClient, routes: list[tuple[str, str, str]], headers: dict[str, str]
) -> dict[tuple[str, str], tuple[int, str]]:
    """The routes that did not answer 404."""
    wrong = {}
    for method, path, rest in routes:
        response = client.request(method, path, json=body(method, rest), headers=headers)
        if response.status_code != 404:
            wrong[(method, path)] = (response.status_code, response.text[:80])
    return wrong


def bob_logs_in(client: TestClient) -> dict[str, str]:
    login = client.post("/api/v1/auth/login", json={"username": "bob", "password": "bobs"})
    assert login.status_code == 200
    return {CSRF_HEADER: login.json()["csrf_token"]}


def test_another_users_slug_is_404_everywhere(
    client: TestClient, app: FastAPI, alices: dict[str, int]
) -> None:
    headers = bob_logs_in(client)
    routes = profile_routes(app, "alices", alices)
    assert len(routes) > 20  # the walk found the profile routes

    assert walk(client, routes, headers) == {}


def test_another_profiles_rows_are_404_in_my_own_profile(
    client: TestClient, app: FastAPI, alices: dict[str, int]
) -> None:
    headers = bob_logs_in(client)
    with_ids = [
        route
        for route in profile_routes(app, "main", alices)
        if any("{" + name + "}" in route[2] for name in alices)
        # The catalogue's feeds are shared: any profile may subscribe to one.
        and not route[2].startswith("/catalogue/")
    ]
    assert len(with_ids) > 15

    assert walk(client, with_ids, headers) == {}


def test_a_token_reaches_only_its_profile(
    client: TestClient, app: FastAPI, session: Session, make: Factories, alices: dict[str, int]
) -> None:
    owner = make.owner()
    fun = make.profile(owner, "fun")
    _, value = create_token(
        session, "player", TokenScope.WRITE, user=owner, profile=fun, actor="test"
    )
    session.commit()
    headers = {"Authorization": f"Bearer {value}"}

    assert walk(client, profile_routes(app, "main", alices), headers) == {}
    assert client.get("/api/v1/profiles/fun/digests", headers=headers).status_code == 200


def test_a_members_token_is_404_on_another_users_profile(
    client: TestClient, app: FastAPI, session: Session, make: Factories, alices: dict[str, int]
) -> None:
    bob = make.user("bobby", role=UserRole.MEMBER)
    _, value = create_token(session, "agent", TokenScope.WRITE, user=bob, actor="test")
    session.commit()

    routes = profile_routes(app, "alices", alices)
    assert walk(client, routes, {"Authorization": f"Bearer {value}"}) == {}


def test_a_member_gets_403_from_the_shared_routes(
    client: TestClient, app: FastAPI, alices: dict[str, int]
) -> None:
    headers = bob_logs_in(client)
    paths: dict[str, dict[str, Any]] = app.openapi()["paths"]
    shared = [
        (method, path.replace("{source_id}", "1").replace("{change_id}", "1"))
        for path, operations in paths.items()
        if path.startswith("/api/v1/")
        and not path.startswith(("/api/v1/profiles", "/api/v1/auth/", "/api/v1/me"))
        for method in METHODS
        if method in operations
    ]
    assert len(shared) > 10

    wrong = {}
    for method, path in shared:
        response = client.request(method, path, json={}, headers=headers)
        if response.status_code != 403 or response.json().get("detail") != ADMIN_ONLY:
            wrong[(method, path)] = (response.status_code, response.text[:80])
    assert wrong == {}


def test_the_owner_reads_their_own_profile(
    client: TestClient, app: FastAPI, alices: dict[str, int]
) -> None:
    client.post(
        "/api/v1/auth/login",
        json={"username": "owner", "password": "correct horse battery staple"},
    )
    gets = [route for route in profile_routes(app, "main", alices) if route[0] == "get"]

    answers = {path: client.get(path).status_code for _, path, _ in gets}

    assert {path: code for path, code in answers.items() if code >= 300} == {}
