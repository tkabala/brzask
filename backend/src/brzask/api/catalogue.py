"""The catalogue: every feed any profile reads or was proposed, shared by all of them."""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, Field

from brzask.api import problems
from brzask.api.auth import Actor, IsAdmin
from brzask.api.deps import NO_NUL, DbSession, Id
from brzask.api.pagination import DEFAULT_LIMIT, CursorParam, Limit, Page, decode_cursor, page
from brzask.api.profiles import CurrentProfile
from brzask.api.sources import SourceOut, subscription_out
from brzask.db.models import Source, SourceHealth, SourceKind, SubscriptionStatus
from brzask.repositories import SourceRepository
from brzask.repositories.subscriptions import SubscriptionRepository
from brzask.services import sources
from brzask.services.errors import NotFoundError
from brzask.services.refs import as_id

router = APIRouter(prefix="/sources", tags=["catalogue"])
# The same catalogue as one profile sees it; for every user, not only admins.
profile_router = APIRouter(prefix="/catalogue", tags=["catalogue"])


class CatalogueSourceOut(BaseModel):
    id: int
    name: str
    url: str = Field(description="Feed URL.")
    site_url: str | None
    kind: SourceKind
    status: SourceHealth = Field(description="dead when the feed no longer works.")
    note: str | None = Field(description="Why it was marked dead.")
    subscribers: int = Field(description="Profiles reading it.")
    fetched_at: datetime | None
    fetch_error: str | None
    created_at: datetime


class ProfileCatalogueSourceOut(CatalogueSourceOut):
    subscription: SubscriptionStatus | None = Field(
        description="What this profile does with the feed; null when it does not read it."
    )


class CatalogueChange(BaseModel):
    """Fields to change; the ones left out (or null) stay as they are."""

    name: str | None = Field(None, min_length=1, max_length=200, pattern=NO_NUL)
    status: Literal[SourceHealth.ACTIVE, SourceHealth.DEAD] | None = Field(
        None,
        description="dead stops fetching the feed for every profile; active fetches it again, "
        "its past failures forgotten.",
    )
    reason: str | None = Field(None, max_length=1000, pattern=NO_NUL)


def _out(source: Source, subscribers: int) -> CatalogueSourceOut:
    return CatalogueSourceOut(
        id=source.id,
        name=source.name,
        url=source.url,
        site_url=source.site_url,
        kind=source.kind,
        status=source.status,
        note=source.health_note,
        subscribers=subscribers,
        fetched_at=source.fetched_at,
        fetch_error=source.fetch_error,
        created_at=source.created_at,
    )


def _parse_key(values: list[str]) -> tuple[str, int]:
    name, source_id = values
    parsed = as_id(source_id)
    if parsed is None:
        raise ValueError(f"not a source ID: {source_id!r}")
    return name, parsed


HealthFilter = Annotated[list[SourceHealth] | None, Query(description="Only these.")]


def _page(
    session: DbSession,
    health: list[SourceHealth] | None,
    limit: int,
    cursor: str | None,
    read_or_in: int | None = None,
) -> tuple[list[Source], str | None, dict[int, int]]:
    repository = SourceRepository(session)
    rows = repository.page(
        limit + 1, health or (), decode_cursor(cursor, _parse_key), read_or_in=read_or_in
    )
    items, next_cursor = page(rows, limit, lambda s: [s.name, str(s.id)])
    return items, next_cursor, repository.subscribers([s.id for s in items])


@router.get("", summary="List the catalogue", responses=problems.responses(HTTPStatus.BAD_REQUEST))
def list_catalogue(
    session: DbSession,
    status: HealthFilter = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> Page[CatalogueSourceOut]:
    """Every feed by name, with how many profiles read it."""
    items, next_cursor, counts = _page(session, status, limit, cursor)
    return Page(items=[_out(s, counts.get(s.id, 0)) for s in items], next_cursor=next_cursor)


@profile_router.get(
    "",
    summary="List the catalogue for this profile",
    responses=problems.responses(HTTPStatus.BAD_REQUEST),
)
def list_profile_catalogue(
    session: DbSession,
    profile: CurrentProfile,
    admin: IsAdmin,
    status: HealthFilter = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> Page[ProfileCatalogueSourceOut]:
    """Feeds by name, with how many profiles read them and what this one does with each.

    An admin sees every feed. A member sees the feeds some profile reads and
    their own profile's in any status, without fetch errors or notes: a feed
    only proposed to someone else tells what that reader opened.
    """
    items, next_cursor, counts = _page(
        session, status, limit, cursor, read_or_in=None if admin else profile.id
    )
    own = SubscriptionRepository(session, profile.id).statuses([s.id for s in items])
    hidden: dict[str, Any] = {} if admin else {"note": None, "fetch_error": None}
    return Page(
        items=[
            ProfileCatalogueSourceOut(
                **(_out(s, counts.get(s.id, 0)).model_dump() | hidden),
                subscription=own.get(s.id),
            )
            for s in items
        ],
        next_cursor=next_cursor,
    )


@profile_router.post(
    "/{source_id:int}",
    summary="Subscribe to a feed of the catalogue",
    status_code=status.HTTP_201_CREATED,
    responses=problems.responses(HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT),
)
def subscribe(
    session: DbSession, profile: CurrentProfile, actor: Actor, admin: IsAdmin, source_id: Id
) -> SourceOut:
    """Read the feed from the next digest on, as if added by its URL: a dead feed
    is fetched again when an admin subscribes, and stays dead for a member. 409
    when it is already one of this profile's sources, whatever its status
    (enable a muted or rejected one instead)."""
    source = sources.get_source(session, source_id)
    if not admin and not SourceRepository(session).is_read_or_in(source.id, profile.id):
        raise NotFoundError(f"no source {source_id}")  # as listed: not shown to a member
    subscription = sources.add_source(session, profile.id, source.url, actor=actor, revive=admin)
    return subscription_out(session, subscription)


@router.patch(
    "/{source_id:int}",
    summary="Rename a feed or mark it dead or alive",
    responses=problems.responses(HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT),
)
def change_catalogue_source(
    session: DbSession, actor: Actor, source_id: Id, change: CatalogueChange
) -> CatalogueSourceOut:
    source = sources.get_source(session, source_id)
    if change.name is not None:
        sources.rename_source(session, source, change.name, actor=actor)
    if change.status is SourceHealth.DEAD:
        sources.mark_dead(session, source, actor=actor, note=change.reason)
    elif change.status is SourceHealth.ACTIVE:
        sources.mark_alive(session, source, actor=actor)
    counts = SourceRepository(session).subscribers([source.id])
    return _out(source, counts.get(source.id, 0))
