"""The caller's profiles: who they are, which profiles they have, and the one a path names."""

from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, status
from pydantic import BaseModel, Field

from brzask.api import problems
from brzask.api.auth import Actor, Identity
from brzask.api.deps import NO_NUL, DbSession
from brzask.db.models import Profile, User, UserRole
from brzask.services import profiles
from brzask.services.errors import NotFoundError
from brzask.services.profiles import MAX_NAME, SLUG_PATTERN

router = APIRouter(tags=["profiles"])

Slug = Annotated[str, Path(pattern=SLUG_PATTERN, description="The profile's slug, e.g. `main`.")]
ProfileName = Annotated[str, Field(min_length=1, max_length=MAX_NAME, pattern=NO_NUL)]


def _user(request: Request, session: DbSession) -> User:
    identity: Identity = request.state.identity
    user = session.get(User, identity.user_id)
    if user is None:  # deleted while the request ran
        raise NotFoundError("no such user")
    return user


def get_current_profile(request: Request, session: DbSession, slug: Slug) -> Profile:
    """The profile `{slug}` names, when the caller may use it; 404 otherwise.

    A profile someone else owns answers 404, never 403, admins included: it
    tells nothing about which profiles exist. A token reaches its own profile
    only.
    """
    identity: Identity = request.state.identity
    profile = profiles.find_profile(session, _user(request, session), slug)
    if profile is None or identity.profile_id not in (None, profile.id):
        raise NotFoundError(f"no profile {slug!r}")
    return profile


CurrentProfile = Annotated[Profile, Depends(get_current_profile)]


class ProfileOut(BaseModel):
    slug: str
    name: str
    language: str | None = Field(description="Digest language; null follows the instance's.")

    @classmethod
    def of(cls, profile: Profile) -> "ProfileOut":
        return cls(slug=profile.slug, name=profile.name, language=profile.language)


class MeOut(BaseModel):
    user: str
    role: UserRole
    profiles: list[ProfileOut] = Field(description="In their order; the first is the default.")


class NewProfile(BaseModel):
    slug: str = Field(pattern=SLUG_PATTERN)
    name: ProfileName


class ProfileChange(BaseModel):
    slug: str | None = Field(default=None, pattern=SLUG_PATTERN)
    name: ProfileName | None = None


@router.get("/me", summary="Who is asking, and their profiles")
def get_me(request: Request, session: DbSession) -> MeOut:
    """A token sees only the profile it is bound to."""
    identity: Identity = request.state.identity
    user = _user(request, session)
    mine = [p for p in profiles.list_profiles(session, user) if identity.profile_id in (None, p.id)]
    return MeOut(user=user.username, role=user.role, profiles=[ProfileOut.of(p) for p in mine])


@router.post(
    "/profiles",
    summary="Create a profile",
    status_code=status.HTTP_201_CREATED,
    responses=problems.responses(HTTPStatus.BAD_REQUEST, HTTPStatus.CONFLICT),
)
def create_profile(
    request: Request, session: DbSession, actor: Actor, new: NewProfile
) -> ProfileOut:
    profile = profiles.create_profile(
        session, _user(request, session), new.slug, new.name, actor=actor
    )
    return ProfileOut.of(profile)


@router.patch(
    "/profiles/{slug}",
    summary="Rename a profile",
    responses=problems.responses(HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT),
)
def change_profile(
    request: Request,
    session: DbSession,
    actor: Actor,
    profile: CurrentProfile,
    change: ProfileChange,
) -> ProfileOut:
    """Links and bookmarks with the old slug stop working."""
    renamed = profiles.rename_profile(
        session,
        _user(request, session),
        profile.slug,
        new_slug=change.slug,
        name=change.name,
        actor=actor,
    )
    return ProfileOut.of(renamed)


@router.delete(
    "/profiles/{slug}",
    summary="Delete a profile",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=problems.responses(HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT),
)
def delete_profile(
    request: Request, session: DbSession, actor: Actor, profile: CurrentProfile
) -> None:
    """With its digests, opens, interests, deep dives, conversations and tokens.
    409 for the user's last profile."""
    profiles.delete_profile(session, _user(request, session), profile.slug, actor=actor)
