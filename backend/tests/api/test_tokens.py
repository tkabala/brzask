"""API tokens: scopes enforced on every route, and recorded as the actor."""

from datetime import UTC, date, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.api.auth import RECORDS_READING_KEY
from brzask.config.settings import AuthSettings
from brzask.db.models import ApiToken, Change, SubscriptionStatus, TokenScope
from brzask.services import proposals
from brzask.services.sources import change_status
from brzask.services.tokens import create_token, revoke_token
from brzask.services.users import first_admin
from tests.api.test_articles import brief_opened_at, with_brief
from tests.factories import Factories, subscription_of


@pytest.fixture
def auth_settings(password_auth: AuthSettings) -> AuthSettings:
    return password_auth


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app, follow_redirects=False)


SOURCES = "/api/v1/profiles/main/sources"


def bearer(session: Session, scope: TokenScope, name: str | None = None) -> dict[str, str]:
    _, value = create_token(
        session, name or f"{scope.value} script", scope, user=first_admin(session), actor="user"
    )
    session.commit()
    return {"Authorization": f"Bearer {value}"}


def test_read_token_reads_but_cannot_change(
    client: TestClient, session: Session, make: Factories
) -> None:
    source = make.source()
    headers = bearer(session, TokenScope.READ)

    assert client.get("/api/v1/status", headers=headers).status_code == 200
    assert client.get(SOURCES, headers=headers).status_code == 200
    for method, url, body in [
        ("PATCH", f"{SOURCES}/{source.id}", {"name": "x"}),
        ("POST", "/api/v1/profiles/main/interests", {"topic": "x"}),
        ("PUT", "/api/v1/pause", {"until": "2099-01-01T00:00:00Z"}),
        ("DELETE", "/api/v1/pause", None),
        # Records a view too, but is not under ADR 0030.
        ("POST", "/api/v1/profiles/main/deep-dives/1/read", None),
    ]:
        response = client.request(method, url, json=body, headers=headers)
        assert response.status_code == 403, (method, url)
        assert response.json()["detail"] == "This token may only read."


def test_propose_token_is_read_only_on_the_api(
    client: TestClient, session: Session, make: Factories
) -> None:
    """Proposals come only over MCP; the REST API takes such a token as a read token."""
    source = make.source()
    headers = bearer(session, TokenScope.PROPOSE)

    assert client.get(SOURCES, headers=headers).status_code == 200
    response = client.patch(f"{SOURCES}/{source.id}", json={"name": "x"}, headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"] == "This token may only read."


@pytest.mark.parametrize("scope", [TokenScope.READ, TokenScope.PROPOSE])
def test_a_read_scoped_token_records_a_brief_view(
    client: TestClient, session: Session, make: Factories, scope: TokenScope
) -> None:
    article = make.article(digest_date=date(2026, 12, 1))
    with_brief(session, article)

    response = client.post(
        f"/api/v1/profiles/main/articles/{article.id}/brief-open", headers=bearer(session, scope)
    )

    assert response.status_code == 204
    assert brief_opened_at(session, article) is not None


def test_a_read_token_records_no_brief_view_where_there_is_none(
    client: TestClient, session: Session, make: Factories
) -> None:
    article = make.article(digest_date=date(2026, 12, 1))
    session.commit()

    response = client.post(
        f"/api/v1/profiles/main/articles/{article.id}/brief-open",
        headers=bearer(session, TokenScope.READ),
    )

    assert response.status_code == 404
    assert brief_opened_at(session, article) is None


def test_a_read_token_records_no_brief_view_in_another_profile(
    client: TestClient, session: Session, make: Factories
) -> None:
    make.profile(slug="hobby")
    article = make.article(digest_date=date(2026, 12, 1))
    with_brief(session, article)

    response = client.post(
        f"/api/v1/profiles/hobby/articles/{article.id}/brief-open",
        headers=bearer(session, TokenScope.READ),
    )

    assert response.status_code == 404
    assert brief_opened_at(session, article) is None


def test_a_feed_token_cannot_record_a_brief_view(
    client: TestClient, session: Session, make: Factories
) -> None:
    article = make.article(digest_date=date(2026, 12, 1))
    with_brief(session, article)

    response = client.post(
        f"/api/v1/profiles/main/articles/{article.id}/brief-open",
        headers=bearer(session, TokenScope.FEED),
    )

    assert response.status_code == 401
    assert brief_opened_at(session, article) is None


def test_only_brief_open_records_reading(app: FastAPI) -> None:
    """Bringing another route under ADR 0030 is a decision of its own."""
    marked = {
        operation["operationId"]
        for path in app.openapi()["paths"].values()
        for operation in path.values()
        if operation.get(RECORDS_READING_KEY)
    }

    assert marked == {"record_brief_open"}


def test_only_a_write_token_decides_proposals(
    client: TestClient, session: Session, make: Factories
) -> None:
    source = make.source()
    change = proposals.propose(
        session,
        lambda: change_status(
            session, subscription_of(session, source), SubscriptionStatus.MUTED, actor="agent:x"
        ),
    )
    assert change is not None
    url = f"/api/v1/changes/{change.id}/approve"

    read = client.post(url, headers=bearer(session, TokenScope.READ))
    propose = client.post(url, headers=bearer(session, TokenScope.PROPOSE))
    listed = client.get("/api/v1/changes", headers=bearer(session, TokenScope.PROPOSE, "agent"))

    assert (read.status_code, propose.status_code, listed.status_code) == (403, 403, 200)


def test_feed_token_does_not_open_the_api(client: TestClient, session: Session) -> None:
    headers = bearer(session, TokenScope.FEED)

    response = client.get("/api/v1/status", headers=headers)

    assert response.status_code == 401


def test_write_token_changes_without_csrf_and_is_the_actor(
    client: TestClient, session: Session, make: Factories
) -> None:
    source = make.source("Old")
    headers = bearer(session, TokenScope.WRITE, "agent")

    response = client.patch(f"{SOURCES}/{source.id}", json={"name": "New"}, headers=headers)

    assert response.status_code == 200
    change = session.scalars(select(Change).where(Change.action == "source.rename")).one()
    assert change.actor == "token:agent"


def test_unknown_malformed_or_revoked_tokens(client: TestClient, session: Session) -> None:
    headers = bearer(session, TokenScope.WRITE, "old")
    revoke_token(session, "old", datetime.now(UTC), user=first_admin(session), actor="user")
    session.commit()

    for authorization in [
        headers["Authorization"],
        "Bearer brz_made-up",
        "Bearer ",
        "Basic dXNlcjpwYXNz",
    ]:
        response = client.get("/api/v1/status", headers={"Authorization": authorization})
        assert response.status_code == 401, authorization


def test_a_wrong_token_is_not_saved_by_a_session(client: TestClient) -> None:
    from tests.api.conftest import PASSWORD

    https = TestClient(client.app, base_url="https://testserver")
    https.post("/api/v1/auth/login", json={"username": "owner", "password": PASSWORD})

    assert https.get("/api/v1/status").status_code == 200
    response = https.get("/api/v1/status", headers={"Authorization": "Bearer brz_wrong"})
    assert response.status_code == 401


def test_last_use_is_recorded(client: TestClient, session: Session) -> None:
    headers = bearer(session, TokenScope.READ, "cron")

    client.get("/api/v1/status", headers=headers)

    session.expire_all()
    token = session.scalars(select(ApiToken).where(ApiToken.name == "cron")).one()
    assert token.last_used_at is not None


def test_last_use_is_recorded_when_the_route_fails(client: TestClient, session: Session) -> None:
    headers = bearer(session, TokenScope.READ, "cron")

    assert client.get("/api/v1/profiles/main/sources/999999", headers=headers).status_code == 404

    session.expire_all()
    token = session.scalars(select(ApiToken).where(ApiToken.name == "cron")).one()
    assert token.last_used_at is not None


def test_tokens_open_links_and_tell_the_session(
    client: TestClient, session: Session, make: Factories
) -> None:
    article = make.article(link="https://news.example/a", digest_date=date(2026, 10, 21))
    headers = bearer(session, TokenScope.READ, "reader")

    assert client.get(f"/open?id={article.id}", headers=headers).status_code == 302
    state = client.get("/api/v1/auth/session", headers=headers).json()
    assert (state["authenticated"], state["csrf_token"]) == (True, None)


def test_tokens_work_behind_an_authenticating_proxy(app: FastAPI, session: Session) -> None:
    app.state.auth.settings = AuthSettings.model_validate(
        {"mode": "header", "session_secret": "s" * 32, "TRUSTED_PROXIES": "10.0.0.0/24"}
    )
    headers = bearer(session, TokenScope.READ)

    # From outside the proxy, as a script on another machine would call.
    stranger = TestClient(app, client=("203.0.113.9", 41000))
    assert stranger.get("/api/v1/status", headers=headers).status_code == 200
    assert stranger.get("/api/v1/status").status_code == 401


def test_other_authorization_does_not_hide_a_session(client: TestClient) -> None:
    from tests.api.conftest import PASSWORD

    https = TestClient(client.app, base_url="https://testserver")
    https.post("/api/v1/auth/login", json={"username": "owner", "password": PASSWORD})

    response = https.get("/api/v1/status", headers={"Authorization": "Basic dXNlcjpwYXNz"})

    assert response.status_code == 200
