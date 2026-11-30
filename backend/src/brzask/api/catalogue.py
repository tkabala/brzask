"""The catalogue: every feed any profile reads or was proposed, shared by all of them."""

from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from brzask.api import problems
from brzask.api.auth import Actor
from brzask.api.deps import NO_NUL, DbSession, Id
from brzask.api.pagination import DEFAULT_LIMIT, CursorParam, Limit, Page, decode_cursor, page
from brzask.db.models import Source, SourceHealth, SourceKind
from brzask.repositories import SourceRepository
from brzask.services import sources
from brzask.services.refs import as_id

router = APIRouter(prefix="/sources", tags=["catalogue"])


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


@router.get("", summary="List the catalogue", responses=problems.responses(HTTPStatus.BAD_REQUEST))
def list_catalogue(
    session: DbSession,
    status: Annotated[list[SourceHealth] | None, Query(description="Only these.")] = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> Page[CatalogueSourceOut]:
    """Every feed by name, with how many profiles read it."""
    repository = SourceRepository(session)
    rows = repository.page(limit + 1, status or (), decode_cursor(cursor, _parse_key))
    items, next_cursor = page(rows, limit, lambda s: [s.name, str(s.id)])
    counts = repository.subscribers([s.id for s in items])
    return Page(items=[_out(s, counts.get(s.id, 0)) for s in items], next_cursor=next_cursor)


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
