"""Profiles: the reading contexts of a user, each with its own digests, opens and interests."""

import re
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from brzask.db.models import Change, ChangeStatus, Profile, User, UserRole
from brzask.repositories import ChangeRepository
from brzask.services.errors import ConflictError, NotFoundError, ServiceError

# The slug of the profile every user starts with.
MAIN = "main"
# A slug is a part of URLs: short, lower case, no characters that need escaping.
SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"
MAX_NAME = 100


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


def brief_language(session: Session, profile_id: int) -> str:
    """The language of the profile's digest and briefs: its own, else DIGEST_LANGUAGE."""
    from brzask.config import get_settings

    profile = session.get(Profile, profile_id)
    language = profile.language if profile is not None else None
    return language or get_settings().digest.language


def only_profile(session: Session) -> Profile:
    """The profile, when the instance has one; with several, a person must choose."""
    count = session.scalar(select(func.count()).select_from(Profile)) or 0
    if count > 1:
        raise ServiceError("several profiles: pass --profile <user>/<slug>")
    return default_profile(session)


def label(profile: Profile) -> str:
    """How logs, stats and the command line name a profile: `<user name>/<slug>`."""
    return f"{profile.user.username}/{profile.slug}"


def profile_by_ref(session: Session, ref: str | None) -> Profile:
    """A profile by `<user name>/<slug>`, or by `<slug>` of the first admin;
    None gives the default profile."""
    if ref is None:
        return default_profile(session)
    username, _, slug = ref.strip().rpartition("/")
    query = select(Profile).join(User, User.id == Profile.user_id).where(Profile.slug == slug)
    if username:
        query = query.where(func.lower(User.username) == username.lower())
    else:
        first_admin = (
            select(User.id)
            .where(User.role == UserRole.ADMIN)
            .order_by(User.id)
            .limit(1)
            .scalar_subquery()
        )
        query = query.where(User.id == first_admin)
    profile = session.scalar(query)
    if profile is None:
        raise NotFoundError(f"no profile {ref!r}; name it as <user>/<slug>")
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


def _clean_slug(slug: str) -> str:
    slug = slug.strip().lower()
    if not re.fullmatch(SLUG_PATTERN, slug):
        raise ServiceError(
            f"{slug!r} is not a profile slug: 1 to 32 lower-case letters, digits or hyphens, "
            "not starting with a hyphen"
        )
    return slug


def _clean_name(name: str) -> str:
    name = name.strip()
    if not name or len(name) > MAX_NAME:
        raise ServiceError(f"a profile name needs 1 to {MAX_NAME} characters")
    return name


def list_profiles(session: Session, user: User) -> Sequence[Profile]:
    """The user's profiles in their order."""
    query = select(Profile).where(Profile.user_id == user.id).order_by(Profile.position, Profile.id)
    return session.scalars(query).all()


def find_profile(session: Session, user: User, slug: str) -> Profile | None:
    query = select(Profile).where(Profile.user_id == user.id, Profile.slug == slug.strip().lower())
    return session.scalar(query)


def get_profile(session: Session, user: User, slug: str) -> Profile:
    profile = find_profile(session, user, slug)
    if profile is None:
        raise NotFoundError(f"no profile {slug.strip()!r}")
    return profile


def create_profile(session: Session, user: User, slug: str, name: str, *, actor: str) -> Profile:
    slug, name = _clean_slug(slug), _clean_name(name)
    if find_profile(session, user, slug) is not None:
        raise ConflictError(f"{user.username} already has a profile {slug!r}")
    position = session.scalar(
        select(func.coalesce(func.max(Profile.position) + 1, 0)).where(Profile.user_id == user.id)
    )
    profile = Profile(user_id=user.id, slug=slug, name=name, position=position or 0)
    session.add(profile)
    session.flush()
    _record(session, actor, "profile.create", profile, after={"slug": slug, "name": name})
    return profile


def rename_profile(
    session: Session,
    user: User,
    slug: str,
    *,
    new_slug: str | None,
    name: str | None,
    actor: str,
) -> Profile:
    """Change the slug, the name or both; old links with the old slug stop working."""
    profile = get_profile(session, user, slug)
    before = {"slug": profile.slug, "name": profile.name}
    if new_slug is not None:
        new_slug = _clean_slug(new_slug)
        other = find_profile(session, user, new_slug)
        if other is not None and other.id != profile.id:
            raise ConflictError(f"{user.username} already has a profile {new_slug!r}")
        profile.slug = new_slug
    if name is not None:
        profile.name = _clean_name(name)
    after = {"slug": profile.slug, "name": profile.name}
    changed = {key for key in after if after[key] != before[key]}
    if changed:
        session.flush()
        _record(
            session,
            actor,
            "profile.update",
            profile,
            before={key: before[key] for key in changed},
            after={key: after[key] for key in changed},
        )
    return profile


def delete_profile(session: Session, user: User, slug: str, *, actor: str) -> None:
    """Delete the profile with its digests, opens, interests, deep dives, conversations
    and tokens; a user's last profile stays."""
    profile = get_profile(session, user, slug)
    if len(list_profiles(session, user)) == 1:
        raise ConflictError(f"{profile.slug!r} is the last profile of {user.username}")
    _record(
        session,
        actor,
        "profile.delete",
        profile,
        before={"slug": profile.slug, "name": profile.name},
    )
    # Its proposals cannot be applied anywhere else.
    session.execute(
        update(Change)
        .where(Change.profile_id == profile.id, Change.status == ChangeStatus.PROPOSED)
        .values(status=ChangeStatus.REJECTED, decided_at=func.now())
    )
    session.delete(profile)
    session.flush()


def _record(
    session: Session,
    actor: str,
    action: str,
    profile: Profile,
    *,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    # Not tied to the profile: the entry stays when the profile is deleted.
    ChangeRepository(session).record(
        actor=actor,
        action=action,
        entity_type="profile",
        entity_id=str(profile.id),
        status=ChangeStatus.APPLIED,
        before=before,
        after=after,
    )
