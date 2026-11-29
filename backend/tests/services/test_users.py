from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.db.models import Change, LoginSession, TokenScope, User, UserRole
from brzask.services import tokens, users
from brzask.services.auth import hash_password, verify_password
from brzask.services.errors import ConflictError, NotFoundError, ServiceError
from tests.factories import Factories

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def test_first_admin_is_the_oldest_enabled_admin(session: Session, make: Factories) -> None:
    owner = make.owner()
    owner.disabled_at = NOW
    make.user("member", role=UserRole.MEMBER)
    second = make.user("second")
    make.user("third")

    assert users.first_admin(session) == second


def test_first_admin_without_any_is_an_error(session: Session, make: Factories) -> None:
    make.owner().role = UserRole.MEMBER

    with pytest.raises(ServiceError, match="no enabled admin"):
        users.first_admin(session)


def create(session: Session, name: str, role: UserRole = UserRole.ADMIN) -> User:
    return users.create_user(session, name, role=role, password_hash=None, actor="cli")


def test_usernames_are_unique_ignoring_case_and_spaces(session: Session, make: Factories) -> None:
    make.owner()

    with pytest.raises(ConflictError):
        create(session, " Owner ")
    assert users.get_user(session, "OWNER").username == "owner"
    assert create(session, " Alice ").username == "Alice"


@pytest.mark.parametrize("name", ["al ice", "", "  ", "x" * 101, "ala\x00", "tab\tname"])
def test_a_bad_username_is_refused(session: Session, name: str) -> None:
    with pytest.raises(ServiceError, match="user name"):
        create(session, name)


def test_creating_a_user_is_recorded(session: Session) -> None:
    alice = create(session, "alice", UserRole.MEMBER)

    change = session.scalars(select(Change).where(Change.entity_type == "user")).one()
    assert (change.action, change.entity_id, change.actor) == ("user.create", str(alice.id), "cli")
    assert change.after == {"username": "alice", "role": "member"}


def test_get_user_names_the_missing_one(session: Session) -> None:
    with pytest.raises(NotFoundError, match="no user 'nobody'"):
        users.get_user(session, "nobody")


def test_last_enabled_admin_cannot_be_disabled_or_demoted(
    session: Session, make: Factories
) -> None:
    make.owner()
    make.user("old", disabled_at=NOW)

    with pytest.raises(ServiceError, match="last enabled admin"):
        users.disable_user(session, "owner", NOW, actor="cli")
    with pytest.raises(ServiceError, match="last enabled admin"):
        users.set_role(session, "owner", UserRole.MEMBER, actor="cli")

    make.user("second")
    assert users.disable_user(session, "owner", NOW, actor="cli")
    assert not users.disable_user(session, "owner", NOW, actor="cli")


def test_disabling_deletes_the_users_login_sessions(session: Session, make: Factories) -> None:
    owner = make.owner()
    alice = make.user("alice", role=UserRole.MEMBER)
    for user, value in ((owner, "a"), (alice, "b")):
        session.add(LoginSession(user_id=user.id, token_hash=value, expires_at=NOW))
    session.flush()

    users.disable_user(session, "alice", NOW, actor="cli")

    left = session.scalars(select(LoginSession.user_id)).all()
    assert left == [owner.id]
    assert users.find_enabled(session, "alice") is None
    assert users.enable_user(session, "alice", actor="cli")
    assert users.find_enabled(session, "ALICE") == alice


def test_authenticate_runs_one_verify_for_an_unknown_user(
    session: Session, make: Factories, monkeypatch: pytest.MonkeyPatch
) -> None:
    make.user("alice", password_hash=hash_password("right"))
    make.user("gone", password_hash=hash_password("right"), disabled_at=NOW)
    make.user("proxy")  # no password
    calls: list[str] = []
    real = verify_password

    def counting(password_hash: str, password: str) -> bool:
        calls.append(password_hash)
        return real(password_hash, password)

    monkeypatch.setattr(users, "verify_password", counting)

    for name in ("nobody", "gone", "proxy"):
        calls.clear()
        assert users.authenticate(session, name, "right") is None
        assert len(calls) == 1, name
    assert users.authenticate(session, "alice", "wrong") is None
    alice = users.authenticate(session, " ALICE ", "right")
    assert alice is not None and alice.username == "alice"


def test_seed_password_sets_it_once(session: Session, make: Factories) -> None:
    owner = make.owner()

    assert users.seed_password(session, "$argon2id$first") == owner
    assert owner.password_hash == "$argon2id$first"
    assert users.seed_password(session, "$argon2id$second") is None
    assert owner.password_hash == "$argon2id$first"


def test_seed_password_does_nothing_once_an_admin_has_a_password(
    session: Session, make: Factories
) -> None:
    owner = make.owner()
    make.user("alice", password_hash="$argon2id$hers")

    assert users.seed_password(session, "$argon2id$first") is None
    assert owner.password_hash is None


def test_rename_keeps_tokens_and_sessions(session: Session, make: Factories) -> None:
    owner = make.owner()
    token, _ = tokens.create_token(session, "ci", TokenScope.READ, user=owner, actor="cli")

    renamed = users.rename_user(session, "owner", "Tomek", actor="cli")

    assert renamed is owner and owner.username == "Tomek"
    assert token.user is owner
    with pytest.raises(ConflictError):
        create(session, "tomek")


def test_set_password_and_list(session: Session, make: Factories) -> None:
    make.owner()
    alice = make.user("alice", role=UserRole.MEMBER)

    users.set_password(session, "Alice", "$argon2id$new", actor="cli")

    assert alice.password_hash == "$argon2id$new"
    assert [u.username for u in users.list_users(session)] == ["owner", "alice"]


@pytest.mark.parametrize("name", ["jan+news@example.com", "Zażółć", "o'brien"])
def test_names_a_proxy_may_send_are_accepted(session: Session, name: str) -> None:
    assert create(session, name).username == name


def test_seed_password_goes_to_the_admin_when_only_a_member_has_one(
    session: Session, make: Factories
) -> None:
    owner = make.owner()
    owner.password_hash = None
    make.user("alice", role=UserRole.MEMBER, password_hash="$argon2id$hers")

    assert users.seed_password(session, "$argon2id$first") == owner
    assert owner.password_hash == "$argon2id$first"
