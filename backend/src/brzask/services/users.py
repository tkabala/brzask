"""Users: who logs in, with which role. Managed with `brzask users`.

Names are matched ignoring case and surrounding spaces, as people type them,
and stored as first typed. An admin may do everything; a member only reads
their own profiles. There is always at least one enabled admin.
"""

import re
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete
from sqlalchemy.orm import Session

from brzask.db.models import ChangeStatus, LoginSession, User, UserRole
from brzask.repositories import ChangeRepository, UserRepository
from brzask.services.auth import hash_password, verify_password
from brzask.services.errors import ConflictError, NotFoundError, ServiceError
from brzask.services.profiles import add_main

# The first admin, created by the migration that added users.
OWNER = "owner"
MAX_USERNAME = 100
# Whatever a proxy may send (e-mail addresses, letters of any language), but
# no spaces or control characters.
USERNAME_PATTERN = re.compile(r"^[^\s\x00-\x1f\x7f]+$")

# Checked against when there is no hash to check, so an unknown name costs as
# much time as a wrong password and the answer does not tell them apart.
_DUMMY_HASH = hash_password("brzask: no such user")


def normalize(username: str) -> str:
    """The name without surrounding spaces; `ServiceError` when it cannot be one."""
    name = username.strip()
    if not 0 < len(name) <= MAX_USERNAME or not USERNAME_PATTERN.fullmatch(name):
        raise ServiceError(f"a user name needs 1 to {MAX_USERNAME} characters, without spaces")
    return name


def create_user(
    session: Session, username: str, *, role: UserRole, password_hash: str | None, actor: str
) -> User:
    name = normalize(username)
    found = UserRepository(session)
    if found.get_by_name(name) is not None:
        raise ConflictError(f"a user named {name!r} already exists")
    user = found.add(username=name, role=role, password_hash=password_hash)
    add_main(session, user)
    _record(session, actor, "user.create", user, after={"username": name, "role": role.value})
    return user


def get_user(session: Session, username: str) -> User:
    user = UserRepository(session).get_by_name(username.strip())
    if user is None:
        raise NotFoundError(f"no user {username.strip()!r}")
    return user


def find_enabled(session: Session, username: str) -> User | None:
    user = UserRepository(session).get_by_name(username.strip())
    return user if user is not None and user.disabled_at is None else None


def first_admin(session: Session) -> User:
    """The enabled admin created first: who acts when nobody logs in (AUTH_MODE=none)."""
    admin = UserRepository(session).first_admin()
    if admin is None:
        raise ServiceError("no enabled admin; create one with `brzask users create --admin`")
    return admin


def list_users(session: Session) -> Sequence[User]:
    """Every user, disabled ones included, oldest first."""
    return UserRepository(session).find()


def set_password(session: Session, username: str, password_hash: str, *, actor: str) -> None:
    user = get_user(session, username)
    user.password_hash = password_hash
    # The hash itself never goes into the log.
    _record(session, actor, "user.password", user)


def rename_user(session: Session, old: str, new: str, *, actor: str) -> User:
    user = get_user(session, old)
    name = normalize(new)
    other = UserRepository(session).get_by_name(name)
    if other is not None and other is not user:
        raise ConflictError(f"a user named {name!r} already exists")
    before = user.username
    user.username = name
    _record(
        session, actor, "user.rename", user, before={"username": before}, after={"username": name}
    )
    return user


def set_role(session: Session, username: str, role: UserRole, *, actor: str) -> None:
    user = get_user(session, username)
    if user.role is role:
        return
    if role is not UserRole.ADMIN:
        _keep_an_admin(session, user)
    before = user.role
    user.role = role
    _record(
        session, actor, "user.role", user, before={"role": before.value}, after={"role": role.value}
    )


def disable_user(session: Session, username: str, now: datetime, *, actor: str) -> bool:
    """Stop a user from logging in and end their sessions. False when already disabled."""
    user = get_user(session, username)
    if user.disabled_at is not None:
        return False
    if user.role is UserRole.ADMIN:
        _keep_an_admin(session, user)
    user.disabled_at = now
    session.execute(delete(LoginSession).where(LoginSession.user_id == user.id))
    _record(session, actor, "user.disable", user)
    return True


def enable_user(session: Session, username: str, *, actor: str) -> bool:
    """Let a disabled user log in again. False when not disabled."""
    user = get_user(session, username)
    if user.disabled_at is None:
        return False
    user.disabled_at = None
    _record(session, actor, "user.enable", user)
    return True


def authenticate(session: Session, username: str, password: str) -> User | None:
    """The enabled user with this name and password.

    Always checks one hash: an unknown or disabled name answers as slowly as
    a wrong password.
    """
    user = find_enabled(session, username)
    if user is None or user.password_hash is None:
        verify_password(_DUMMY_HASH, password)
        return None
    return user if verify_password(user.password_hash, password) else None


def seed_password(session: Session, password_hash: str) -> User | None:
    """Give the first admin this password while no admin can log in; the user, or None."""
    if any(can_log_in(user) and user.role is UserRole.ADMIN for user in list_users(session)):
        return None
    admin = first_admin(session)
    admin.password_hash = password_hash
    return admin


def can_log_in(user: User) -> bool:
    """Whether the user has a password and is enabled."""
    return user.password_hash is not None and user.disabled_at is None


def refusal(session: Session, name: str) -> str:
    """Why a proxy's user name gets no access, with the command that gives it."""
    user = UserRepository(session).get_by_name(name)
    if user is not None:
        return (
            f"{user.username} is disabled; an admin can let them in with "
            f"`brzask users enable {user.username}`."
        )
    admin = UserRepository(session).first_admin()
    fixes = [f"`brzask users rename {admin.username} {name}`"] if admin else []
    fixes.append(f"`brzask users create {name}`")
    return f"No brzask user {name!r}; an admin can fix it with {' or '.join(fixes)}."


def _keep_an_admin(session: Session, user: User) -> None:
    admins = [
        u
        for u in list_users(session)
        if u.role is UserRole.ADMIN and u.disabled_at is None and u is not user
    ]
    if not admins:
        raise ServiceError(f"{user.username} is the last enabled admin; make another admin first")


def _record(
    session: Session,
    actor: str,
    action: str,
    user: User,
    *,
    before: dict[str, str] | None = None,
    after: dict[str, str] | None = None,
) -> None:
    ChangeRepository(session).record(
        actor=actor,
        action=action,
        entity_type="user",
        entity_id=str(user.id),
        status=ChangeStatus.APPLIED,
        before=before,
        after=after,
    )
