from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.db.models import Change, TokenScope
from brzask.services import tokens
from brzask.services.auth import TOUCH_INTERVAL, token_hash
from brzask.services.errors import ConflictError, NotFoundError, ServiceError
from tests.factories import Factories

NOW = datetime(2026, 10, 21, 9, tzinfo=UTC)


def test_create_stores_only_a_hash(session: Session, make: Factories) -> None:
    owner = make.owner()
    token, value = tokens.create_token(session, " ci ", TokenScope.WRITE, user=owner, actor="user")

    assert value.startswith("brz_") and len(value) > 40
    assert token.name == "ci"
    assert token.prefix == value[:12]
    assert token.token_hash == token_hash(value)
    assert value not in (token.prefix, token.token_hash)
    change = session.scalars(select(Change)).one()
    assert (change.action, change.after) == (
        "token.create",
        {"name": "ci", "scope": "write", "user": "owner", "profile": "main"},
    )


def test_feed_tokens_are_stored(session: Session, make: Factories) -> None:
    owner = make.owner()
    token, value = tokens.create_token(session, "reader", TokenScope.FEED, user=owner, actor="user")
    session.flush()

    assert token.scope is TokenScope.FEED
    assert tokens.authenticate_token(session, value, NOW) == token


def test_names_are_unique_and_not_blank(session: Session, make: Factories) -> None:
    owner = make.owner()
    tokens.create_token(session, "ci", TokenScope.READ, user=owner, actor="user")

    with pytest.raises(ConflictError):
        tokens.create_token(session, "ci", TokenScope.WRITE, user=owner, actor="user")
    with pytest.raises(ServiceError):
        tokens.create_token(session, "  ", TokenScope.READ, user=owner, actor="user")


def test_authenticate_and_revoke(session: Session, make: Factories) -> None:
    owner = make.owner()
    _, value = tokens.create_token(session, "ci", TokenScope.READ, user=owner, actor="user")

    token = tokens.authenticate_token(session, value, NOW)
    assert token is not None and token.last_used_at == NOW
    assert tokens.authenticate_token(session, value + "x", NOW) is None

    assert tokens.revoke_token(session, "ci", NOW, user=owner, actor="user")
    assert not tokens.revoke_token(session, "ci", NOW, user=owner, actor="user")
    assert tokens.authenticate_token(session, value, NOW) is None
    with pytest.raises(NotFoundError):
        tokens.revoke_token(session, "nope", NOW, user=owner, actor="user")


def test_last_use_is_written_now_and_then(session: Session, make: Factories) -> None:
    owner = make.owner()
    _, value = tokens.create_token(session, "ci", TokenScope.READ, user=owner, actor="user")
    tokens.authenticate_token(session, value, NOW)

    soon = tokens.authenticate_token(session, value, NOW + timedelta(minutes=5))
    assert soon is not None and soon.last_used_at == NOW
    later = tokens.authenticate_token(session, value, NOW + TOUCH_INTERVAL)
    assert later is not None and later.last_used_at == NOW + TOUCH_INTERVAL


def test_two_users_may_have_tokens_of_the_same_name(session: Session, make: Factories) -> None:
    owner = make.owner()
    alice = make.user("alice")
    mine, _ = tokens.create_token(session, "ci", TokenScope.READ, user=owner, actor="cli")
    hers, _ = tokens.create_token(session, "ci", TokenScope.READ, user=alice, actor="cli")

    with pytest.raises(ConflictError, match="alice already has a token named 'ci'"):
        tokens.create_token(session, "ci", TokenScope.WRITE, user=alice, actor="cli")
    assert tokens.revoke_token(session, "ci", NOW, user=alice, actor="cli")
    assert (mine.revoked_at, hers.revoked_at) == (None, NOW)


def test_a_disabled_users_token_does_not_authenticate(session: Session, make: Factories) -> None:
    alice = make.user("alice")
    _, value = tokens.create_token(session, "ci", TokenScope.READ, user=alice, actor="cli")

    alice.disabled_at = NOW

    assert tokens.authenticate_token(session, value, NOW) is None
