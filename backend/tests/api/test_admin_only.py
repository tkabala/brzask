"""Members log in, but until they have profiles of their own only admins use the API."""

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from brzask.api.auth import CSRF_HEADER
from brzask.config.settings import AuthSettings
from brzask.db.models import TokenScope, UserRole
from brzask.services.auth import hash_password
from brzask.services.tokens import create_token
from tests.factories import Factories

NOT_YET = "This account cannot use the API yet."
METHODS = ("get", "post", "put", "patch", "delete")


@pytest.fixture
def auth_settings(password_auth: AuthSettings) -> AuthSettings:
    return password_auth


@pytest.fixture
def member(make: Factories) -> str:
    make.user("bob", role=UserRole.MEMBER, password_hash=hash_password("bobs"))
    return "bob"


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


def member_routes(app: FastAPI) -> list[tuple[str, str]]:
    """Every operation under /api/v1 but logging in and out, with IDs filled in."""
    routes: list[tuple[str, str]] = []
    paths: dict[str, dict[str, Any]] = app.openapi()["paths"]
    for path, operations in paths.items():
        if not path.startswith("/api/v1/") or path.startswith("/api/v1/auth/"):
            continue
        filled = path
        for part in path.split("/"):
            if part.startswith("{"):
                filled = filled.replace(part, "1")
        routes.extend((method, filled) for method in METHODS if method in operations)
    return routes


def test_a_member_gets_403_from_every_api_route(
    client: TestClient, app: FastAPI, member: str
) -> None:
    login = client.post("/api/v1/auth/login", json={"username": member, "password": "bobs"})
    assert login.status_code == 200
    assert login.json()["role"] == "member"
    headers = {CSRF_HEADER: login.json()["csrf_token"]}

    routes = member_routes(app)
    assert len(routes) > 30  # the walk found the API
    answers = {
        (method, path): client.request(method, path, json={}, headers=headers)
        for method, path in routes
    }

    wrong = {
        route: (response.status_code, response.text[:80])
        for route, response in answers.items()
        if response.status_code != 403 or response.json().get("detail") != NOT_YET
    }
    assert wrong == {}


def test_an_admin_is_not_refused(client: TestClient) -> None:
    client.post(
        "/api/v1/auth/login", json={"username": "owner", "password": "correct horse battery staple"}
    )

    assert client.get("/api/v1/status").status_code == 200


def test_a_members_token_cannot_use_mcp(
    client: TestClient, session: Session, make: Factories
) -> None:
    bob = make.user("bob", role=UserRole.MEMBER)
    _, value = create_token(session, "agent", TokenScope.WRITE, user=bob, actor="test")
    session.flush()

    response = client.post("/mcp", headers={"Authorization": f"Bearer {value}"}, json={})

    assert response.status_code == 401


def test_a_members_token_cannot_use_the_api(
    client: TestClient, session: Session, make: Factories
) -> None:
    bob = make.user("bob", role=UserRole.MEMBER)
    _, value = create_token(session, "agent", TokenScope.READ, user=bob, actor="test")
    session.flush()

    response = client.get("/api/v1/status", headers={"Authorization": f"Bearer {value}"})

    assert (response.status_code, response.json()["detail"]) == (403, NOT_YET)


def test_a_members_feed_token_gets_no_feed(
    client: TestClient, session: Session, make: Factories
) -> None:
    bob = make.user("bob", role=UserRole.MEMBER)
    _, value = create_token(session, "reader", TokenScope.FEED, user=bob, actor="test")
    session.flush()

    assert client.get(f"/feed?token={value}").status_code == 401


def test_a_member_session_cannot_open_without_a_signature(
    client: TestClient, make: Factories, member: str
) -> None:
    article = make.article()
    client.post("/api/v1/auth/login", json={"username": member, "password": "bobs"})

    assert client.get(f"/open?id={article.id}").status_code == 401
