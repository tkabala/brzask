"""API tokens for scripts and agents: created, listed and revoked from the command line.

A token is shown once, when it is created; only its SHA-256 is stored, with
its first characters to tell tokens apart. A `read` token may only read, and
record that its user viewed a brief (ADR 0030); a `write` token may also
change things; a `feed` token only opens the digest feed, in its URL.
"""

import secrets
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy.orm import Session

from brzask.db.models import ApiToken, ChangeStatus, Profile, TokenScope, User
from brzask.repositories import ApiTokenRepository, ChangeRepository
from brzask.services.auth import TOUCH_INTERVAL, token_hash
from brzask.services.errors import ConflictError, NotFoundError, ServiceError
from brzask.services.profiles import first_profile

# Marks brzask tokens, so secret scanners and people recognise them.
TOKEN_PREFIX = "brz_"  # noqa: S105 (a marker, not a secret)
# Characters kept in the clear: the marker and the first 8 random ones.
SHOWN_CHARS = len(TOKEN_PREFIX) + 8
MAX_NAME = 100


def create_token(
    session: Session,
    name: str,
    scope: TokenScope,
    *,
    user: User,
    actor: str,
    profile: Profile | None = None,
) -> tuple[ApiToken, str]:
    """A new token and its value, which is not stored and cannot be shown again.

    The token reads and changes `profile`, one of `user`'s (default: their first).
    """
    name = name.strip()
    if not name or len(name) > MAX_NAME:
        raise ServiceError(f"a token name needs 1 to {MAX_NAME} characters")
    if profile is None:
        profile = first_profile(session, user)
    elif profile.user_id != user.id:
        raise ServiceError(f"profile {profile.slug!r} is not one of {user.username}'s")
    tokens = ApiTokenRepository(session)
    if tokens.get_by_name(user.id, name) is not None:
        raise ConflictError(f"{user.username} already has a token named {name!r}")
    value = TOKEN_PREFIX + secrets.token_urlsafe(32)
    token = tokens.add(
        user_id=user.id,
        profile_id=profile.id,
        name=name,
        prefix=value[:SHOWN_CHARS],
        token_hash=token_hash(value),
        scope=scope,
    )
    ChangeRepository(session).record(
        actor=actor,
        action="token.create",
        entity_type="api_token",
        entity_id=str(token.id),
        status=ChangeStatus.APPLIED,
        after={
            "name": name,
            "scope": scope.value,
            "user": user.username,
            "profile": profile.slug,
        },
    )
    return token, value


def list_tokens(session: Session) -> Sequence[ApiToken]:
    """Every token by user and name, revoked ones included."""
    return ApiTokenRepository(session).find()


def revoke_token(session: Session, name: str, now: datetime, *, user: User, actor: str) -> bool:
    """Stop a token from working. False when it was already revoked."""
    tokens = ApiTokenRepository(session)
    token = tokens.get_by_name(user.id, name)
    if token is None:
        raise NotFoundError(f"{user.username} has no token {name!r}")
    if token.revoked_at is not None:
        return False
    tokens.revoke(token, now)
    ChangeRepository(session).record(
        actor=actor,
        action="token.revoke",
        entity_type="api_token",
        entity_id=str(token.id),
        status=ChangeStatus.APPLIED,
        before={"name": name, "scope": token.scope.value, "user": user.username},
    )
    return True


def authenticate_token(session: Session, value: str, now: datetime) -> ApiToken | None:
    """The usable token with this value, its last use updated now and then."""
    tokens = ApiTokenRepository(session)
    token = tokens.find_usable(token_hash(value))
    if token is not None and token.user.disabled_at is not None:
        return None
    if token is not None and (
        token.last_used_at is None or now - token.last_used_at >= TOUCH_INTERVAL
    ):
        tokens.touch(token, now)
    return token
