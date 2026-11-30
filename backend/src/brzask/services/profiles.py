"""Profiles: the reading contexts of a user."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.db.models import Change, Profile, User, UserRole
from brzask.services.errors import ServiceError

# The slug of the profile every user starts with.
MAIN = "main"


def default_profile(session: Session) -> Profile:
    """The first profile of the first admin: where the pipelines read and write.

    The admin's being disabled does not matter here: it stops logging in, not
    the digest.
    """
    query = (
        select(Profile)
        .join(User, User.id == Profile.user_id)
        .where(User.role == UserRole.ADMIN)
        .order_by(User.id, Profile.position, Profile.id)
        .limit(1)
    )
    profile = session.scalar(query)
    if profile is None:
        raise ServiceError("no profile; create an admin with `brzask users create --admin`")
    return profile


def first_profile(session: Session, user: User) -> Profile:
    """The user's first profile, where their tokens act unless told otherwise."""
    profile = session.scalar(
        select(Profile)
        .where(Profile.user_id == user.id)
        .order_by(Profile.position, Profile.id)
        .limit(1)
    )
    if profile is None:
        raise ServiceError(f"{user.username} has no profile")
    return profile


def add_main(session: Session, user: User) -> Profile:
    """The profile every user starts with."""
    profile = Profile(user_id=user.id, slug=MAIN, name="Main")
    session.add(profile)
    session.flush()
    return profile


def profile_of_change(session: Session, change: Change) -> int:
    """The profile a logged change acted in; changes logged before profiles existed
    acted in the default one."""
    if change.profile_id is not None:
        return change.profile_id
    return default_profile(session).id
