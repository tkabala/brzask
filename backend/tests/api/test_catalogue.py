"""The catalogue as a profile sees it, and subscribing to one of its feeds."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.config.settings import AuthSettings
from brzask.db.models import (
    Change,
    SourceHealth,
    SourceStatus,
    Subscription,
    SubscriptionStatus,
    User,
    UserRole,
)
from brzask.services.auth import hash_password
from tests.factories import Factories

CATALOGUE = "/api/v1/profiles/main/catalogue"


def test_lists_every_feed_with_this_profiles_status(client: TestClient, make: Factories) -> None:
    make.source("Read")
    make.source("Proposed", status=SourceStatus.PENDING)
    make.source("Elsewhere", profile=make.profile(make.owner(), "fun"))
    make.source("Dead", status=SourceStatus.DEAD)

    items = client.get(CATALOGUE).json()["items"]

    assert [(i["name"], i["subscription"], i["subscribers"]) for i in items] == [
        ("Dead", "active", 1),
        ("Elsewhere", None, 1),
        ("Proposed", "pending", 0),
        ("Read", "active", 1),
    ]
    assert items[0]["status"] == "dead"


def test_filters_by_health_and_pages(client: TestClient, make: Factories) -> None:
    for name in ("c", "a", "b"):
        make.source(name, subscribe=False)
    make.source("dead", status=SourceStatus.DEAD)

    first = client.get(CATALOGUE, params={"limit": "2", "status": "active"}).json()
    rest = client.get(
        CATALOGUE, params={"limit": "2", "status": "active", "cursor": first["next_cursor"]}
    ).json()

    assert [s["name"] for s in first["items"] + rest["items"]] == ["a", "b", "c"]
    assert rest["next_cursor"] is None


def test_subscribes_to_a_feed_another_profile_reads(
    client: TestClient, make: Factories, session: Session
) -> None:
    source = make.source("Shared", profile=make.profile(make.owner(), "fun"))

    response = client.post(f"{CATALOGUE}/{source.id}")

    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["id"], body["status"], body["origin"]) == (source.id, "active", "manual")
    change = session.scalars(select(Change).where(Change.action == "source.add")).one()
    assert change.profile_id == make.default_profile().id
    assert client.post(f"{CATALOGUE}/{source.id}").status_code == 409
    assert client.post(f"{CATALOGUE}/999999").status_code == 404


def test_subscribing_to_a_dead_feed_fetches_it_again(
    client: TestClient, make: Factories, session: Session
) -> None:
    source = make.source("Gone", status=SourceStatus.DEAD, subscribe=False)
    source.fetch_failures = 9
    session.flush()

    assert client.post(f"{CATALOGUE}/{source.id}").status_code == 201

    session.refresh(source)
    assert (source.status, source.fetch_failures) == (SourceHealth.ACTIVE, 0)


class TestMember:
    @pytest.fixture
    def auth_settings(self, password_auth: AuthSettings) -> AuthSettings:
        return password_auth

    @staticmethod
    def log_in(client: TestClient, make: Factories) -> tuple[User, dict[str, str]]:
        member = make.user("ann", role=UserRole.MEMBER, password_hash=hash_password("secret"))
        login = client.post("/api/v1/auth/login", json={"username": "ann", "password": "secret"})
        return member, {"X-CSRF-Token": login.json()["csrf_token"]}

    def test_a_member_sees_only_read_feeds_and_their_own(
        self, client: TestClient, make: Factories
    ) -> None:
        make.source("Read", fetch_error="HTTP 503")
        proposed = make.source("Proposed to the owner", status=SourceStatus.PENDING)
        make.source("Muted by the owner", status=SourceStatus.MUTED)
        dead = make.source("Dead", status=SourceStatus.DEAD, note="gone for a year")
        member, headers = self.log_in(client, make)
        mine = make.source(
            "Declined by ann", status=SourceStatus.REJECTED, profile=make.default_profile_of(member)
        )

        items = client.get(CATALOGUE).json()["items"]

        assert [(i["name"], i["subscription"]) for i in items] == [
            ("Dead", None),
            ("Declined by ann", "rejected"),
            ("Read", None),
        ]
        assert {(i["note"], i["fetch_error"]) for i in items} == {(None, None)}
        refused = client.post(f"{CATALOGUE}/{proposed.id}", headers=headers)
        assert refused.status_code == 404
        assert {dead.id, mine.id} <= {i["id"] for i in items}

    def test_a_members_subscription_leaves_a_dead_feed_dead(
        self, client: TestClient, make: Factories, session: Session
    ) -> None:
        dead = make.source("Dead", status=SourceStatus.DEAD)
        _, headers = self.log_in(client, make)

        response = client.post(f"{CATALOGUE}/{dead.id}", headers=headers)

        assert response.status_code == 201
        assert response.json()["status"] == "dead"
        session.refresh(dead)
        assert dead.status is SourceHealth.DEAD

    def test_a_member_reads_the_catalogue_and_subscribes(
        self, client: TestClient, make: Factories, session: Session
    ) -> None:
        source = make.source("Owner's")
        member = make.user("ann", role=UserRole.MEMBER, password_hash=hash_password("secret"))
        login = client.post("/api/v1/auth/login", json={"username": "ann", "password": "secret"})
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}

        items = client.get(CATALOGUE).json()["items"]
        assert [(i["name"], i["subscription"]) for i in items] == [("Owner's", None)]
        assert client.post(f"{CATALOGUE}/{source.id}", headers=headers).status_code == 201

        mine = session.scalars(
            select(Subscription).where(
                Subscription.profile_id == make.default_profile_of(member).id
            )
        ).all()
        assert [s.source_id for s in mine] == [source.id]
        # The admin catalogue stays the admins'.
        assert client.get("/api/v1/sources").status_code == 403

    def test_a_member_enabling_a_dead_feed_leaves_it_dead(
        self, client: TestClient, make: Factories, session: Session
    ) -> None:
        member, headers = self.log_in(client, make)
        dead = make.source("Dead", status=SourceStatus.DEAD, subscribe=False)
        make.subscription(make.default_profile_of(member), dead, SubscriptionStatus.MUTED)

        response = client.patch(
            f"/api/v1/profiles/main/sources/{dead.id}", json={"status": "active"}, headers=headers
        )

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "dead"
        session.refresh(dead)
        assert dead.status is SourceHealth.DEAD
