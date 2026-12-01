"""Every user reads and changes their own profiles under /api/v1/profiles/{slug}."""

import pytest
from fastapi.testclient import TestClient

from brzask.config.settings import AuthSettings
from brzask.db.models import UserRole
from brzask.services.auth import hash_password
from tests.factories import Factories


@pytest.fixture
def auth_settings(password_auth: AuthSettings) -> AuthSettings:
    return password_auth


def log_in(client: TestClient, make: Factories, name: str = "bob") -> dict[str, str]:
    make.user(name, role=UserRole.MEMBER, password_hash=hash_password("secret"))
    login = client.post("/api/v1/auth/login", json={"username": name, "password": "secret"})
    assert login.status_code == 200, login.text
    return {"X-CSRF-Token": login.json()["csrf_token"]}


def test_me_lists_my_profiles(client: TestClient, make: Factories) -> None:
    log_in(client, make)

    me = client.get("/api/v1/me")

    assert me.status_code == 200
    assert me.json() == {
        "user": "bob",
        "role": "member",
        "profiles": [{"slug": "main", "name": "Main", "language": None}],
    }


def test_create_rename_delete_a_profile(client: TestClient, make: Factories) -> None:
    headers = log_in(client, make)

    created = client.post("/api/v1/profiles", json={"slug": "fun", "name": "Fun"}, headers=headers)
    assert created.status_code == 201, created.text
    assert created.json() == {"slug": "fun", "name": "Fun", "language": None}
    taken = client.post("/api/v1/profiles", json={"slug": "fun", "name": "x"}, headers=headers)
    assert taken.status_code == 409

    renamed = client.patch(
        "/api/v1/profiles/fun", json={"slug": "play", "name": "Play"}, headers=headers
    )
    assert renamed.json() == {"slug": "play", "name": "Play", "language": None}
    assert client.get("/api/v1/profiles/play/digests").status_code == 200
    assert client.get("/api/v1/profiles/fun/digests").status_code == 404

    assert client.delete("/api/v1/profiles/play", headers=headers).status_code == 204
    assert [p["slug"] for p in client.get("/api/v1/me").json()["profiles"]] == ["main"]


def test_the_last_profile_cannot_be_deleted(client: TestClient, make: Factories) -> None:
    headers = log_in(client, make)

    refused = client.delete("/api/v1/profiles/main", headers=headers)

    assert refused.status_code == 409
    assert "last profile" in refused.json()["detail"]


def test_a_slug_of_another_user_is_404(client: TestClient, make: Factories) -> None:
    make.profile(make.owner(), "owners")
    headers = log_in(client, make)

    assert client.get("/api/v1/profiles/owners/digests").status_code == 404
    renamed = client.patch("/api/v1/profiles/owners", json={"name": "Mine"}, headers=headers)
    assert renamed.status_code == 404
    assert client.delete("/api/v1/profiles/owners", headers=headers).status_code == 404


def test_a_name_with_a_nul_character_is_refused(client: TestClient, make: Factories) -> None:
    headers = log_in(client, make)

    created = client.post("/api/v1/profiles", json={"slug": "x", "name": "a\x00b"}, headers=headers)
    renamed = client.patch("/api/v1/profiles/main", json={"name": "a\x00b"}, headers=headers)

    assert (created.status_code, renamed.status_code) == (422, 422)
