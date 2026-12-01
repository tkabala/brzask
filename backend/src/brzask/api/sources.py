"""A profile's sources: the feeds it reads every day, the ones proposed, and their health."""

import time
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Response, status
from pydantic import BaseModel, Field

from brzask.api import problems
from brzask.api.auth import Actor, IsAdmin
from brzask.api.deps import NO_NUL, Clients, DbSession, Id, Sessions
from brzask.api.pagination import DEFAULT_LIMIT, CursorParam, Limit, Page, decode_cursor, page
from brzask.api.problems import ProblemError
from brzask.api.profiles import CurrentProfile
from brzask.clients.feed_finder import with_scheme
from brzask.db.models import (
    SourceKind,
    SourceOrigin,
    SourceStatus,
    Subscription,
    SubscriptionStatus,
)
from brzask.repositories.sources import SourceStats
from brzask.services import opml, sources
from brzask.services.refs import as_id

router = APIRouter(prefix="/sources", tags=["sources"])


class SourceHealth(BaseModel):
    """How fetching the feed goes; the source review marks a long-failing source dead."""

    fetched_at: datetime | None = Field(description="Last successful fetch.")
    failing_since: datetime | None = Field(description="Start of the current failures.")
    permanent_failing_since: datetime | None = Field(
        description="Start of the current permanent errors (404, 410, 403, not a feed)."
    )
    failed_at: datetime | None = Field(description="Last failed fetch.")
    fetch_failures: int = Field(description="Failed fetches in a row.")
    fetch_error: str | None = Field(description="Error of the last failed fetch.")


class SourceActivity(BaseModel):
    """Articles first seen in the last 30 days that entered this profile's pool."""

    articles: int
    ranked: int = Field(description="Near the top of a day's ranking.")
    shown: int = Field(description="In a digest.")
    opened: int


class SourceOut(BaseModel):
    id: int
    name: str
    url: str = Field(description="Feed URL.")
    site_url: str | None
    kind: SourceKind
    status: SourceStatus = Field(
        description="dead when the feed no longer works (for every profile), "
        "else what this profile does with it."
    )
    origin: SourceOrigin
    origin_detail: str | None = Field(description="What proposed it, e.g. a search adapter.")
    note: str | None = Field(description="Why it has its status, e.g. a judge's verdict.")
    created_at: datetime
    health: SourceHealth
    activity: SourceActivity

    @classmethod
    def of(cls, subscription: Subscription, stats: SourceStats | None) -> "SourceOut":
        source = subscription.source
        return cls(
            id=source.id,
            name=source.name,
            url=source.url,
            site_url=source.site_url,
            kind=source.kind,
            status=subscription.view_status,
            origin=subscription.origin,
            origin_detail=subscription.origin_detail,
            note=subscription.note
            if subscription.view_status is not SourceStatus.DEAD
            else source.health_note,
            created_at=subscription.created_at,
            health=SourceHealth(
                fetched_at=source.fetched_at,
                failing_since=source.failing_since,
                permanent_failing_since=source.permanent_failing_since,
                failed_at=source.failed_at,
                fetch_failures=source.fetch_failures,
                fetch_error=source.fetch_error,
            ),
            activity=SourceActivity(
                articles=stats.articles if stats else 0,
                ranked=stats.ranked if stats else 0,
                shown=stats.shown if stats else 0,
                opened=stats.opened if stats else 0,
            ),
        )


class NewSource(BaseModel):
    url: str = Field(
        min_length=1,
        max_length=2000,
        pattern=NO_NUL,
        description="The feed, or any page of the site: its feed is looked up.",
    )
    name: str | None = Field(
        None,
        max_length=200,
        pattern=NO_NUL,
        description="Display name; defaults to the feed's title.",
    )


Decision = Literal[SourceStatus.ACTIVE, SourceStatus.MUTED, SourceStatus.REJECTED]


class SourceChange(BaseModel):
    """Fields to change; the ones left out (or null) stay as they are."""

    name: str | None = Field(
        None,
        min_length=1,
        max_length=200,
        pattern=NO_NUL,
        description="The feed's name, the same in every profile; only an admin renames.",
    )
    status: Decision | None = Field(
        None,
        description="active reads it (also approves a pending one), muted stops reading it, "
        "rejected declines a pending one so it is not proposed again.",
    )
    reason: str | None = Field(
        None,
        max_length=1000,
        pattern=NO_NUL,
        description="Why, kept in the change log with a new status.",
    )


def _parse_key(values: list[str]) -> tuple[str, int]:
    name, source_id = values
    parsed = as_id(source_id)
    if parsed is None:
        raise ValueError(f"not a source ID: {source_id!r}")
    return name, parsed


def _key(subscription: Subscription) -> list[str]:
    return [subscription.source.name, str(subscription.source_id)]


def subscription_out(session: DbSession, subscription: Subscription) -> SourceOut:
    stats = sources.recent_stats(
        session, subscription.profile_id, datetime.now(UTC), [subscription.source_id]
    )
    return SourceOut.of(subscription, stats.get(subscription.source_id))


@router.get(
    "",
    summary="List sources",
    responses=problems.responses(HTTPStatus.BAD_REQUEST),
)
def list_sources(
    session: DbSession,
    profile: CurrentProfile,
    status: Annotated[
        list[SourceStatus] | None,
        Query(description="Only sources with one of these statuses, e.g. pending ones."),
    ] = None,
    limit: Limit = DEFAULT_LIMIT,
    cursor: CursorParam = None,
) -> Page[SourceOut]:
    """By name, with fetch health and what each published in the last 30 days."""
    after = decode_cursor(cursor, _parse_key)
    rows = sources.page_sources(session, profile.id, limit + 1, status or (), after)
    items, next_cursor = page(rows, limit, _key)
    stats = sources.recent_stats(
        session, profile.id, datetime.now(UTC), [sub.source_id for sub in items]
    )
    return Page(
        items=[SourceOut.of(sub, stats.get(sub.source_id)) for sub in items],
        next_cursor=next_cursor,
    )


OPML_TYPE = "text/x-opml"
# Feed lookups of one import stop after this long, under the 60 s a reverse
# proxy commonly waits for an answer (nginx's default proxy_read_timeout). The
# rest are reported as unchecked; importing the same file again continues.
IMPORT_BUDGET_SECONDS = 45


@router.get(
    "/opml",
    summary="Export sources as OPML",
    response_class=Response,
    responses={
        HTTPStatus.OK.value: {
            "description": "OPML 2.0 file, one outline per source, by name.",
            "content": {OPML_TYPE: {}},
        }
    },
)
def export_sources(
    session: DbSession,
    profile: CurrentProfile,
    status: Annotated[
        list[SourceStatus] | None,
        Query(description="Sources with one of these statuses; active ones by default."),
    ] = None,
) -> Response:
    """For a feed reader, or to move the sources to another brzask."""
    chosen = sources.list_sources(session, profile.id, *(status or [SourceStatus.ACTIVE]))
    data = opml.render_opml([sub.source for sub in chosen], datetime.now(UTC))
    return Response(
        data,
        media_type=OPML_TYPE,
        headers={"Content-Disposition": 'attachment; filename="brzask-sources.opml"'},
    )


class OpmlImport(BaseModel):
    opml: str = Field(
        min_length=1,
        max_length=5_000_000,
        pattern=NO_NUL,
        description="The OPML file's content, as exported by a feed reader.",
    )
    active: bool = Field(
        False, description="Follow the new feeds now instead of leaving them pending."
    )


class ImportedSource(BaseModel):
    id: int
    name: str
    url: str = Field(description="Feed URL, as found when it was checked.")
    status: SourceStatus


class KnownSource(BaseModel):
    url: str = Field(description="As in the file.")
    name: str = Field(description="The source that already has this feed.")
    status: SourceStatus


class FailedOutline(BaseModel):
    url: str
    reason: str


class OpmlReport(BaseModel):
    added: list[ImportedSource]
    known: list[KnownSource] = Field(description="Already sources, whatever their status.")
    failed: list[FailedOutline] = Field(description="No working feed found.")
    unchecked: list[str] = Field(
        description="Not checked in time; import the same file again to continue."
    )


@router.post(
    "/opml",
    summary="Import sources from OPML",
    responses=problems.responses(HTTPStatus.BAD_REQUEST),
)
def import_sources(
    sessions: Sessions,
    clients: Clients,
    profile: CurrentProfile,
    actor: Actor,
    admin: IsAdmin,
    upload: OpmlImport,
) -> OpmlReport:
    """Every feed is checked first, its site's page when the feed URL fails.

    New ones are pending (or active with `active`); known ones are left as
    they are, so importing a file twice adds nothing. Checking stops after
    45 seconds, and what is left is listed in `unchecked`.
    """
    outlines = opml.parse_opml(upload.opml)
    with clients.feed_finder() as finder:
        report = opml.import_outlines(
            sessions,
            finder,
            outlines,
            profile_id=profile.id,
            actor=actor,
            active=upload.active,
            revive=admin,
            deadline=time.monotonic() + IMPORT_BUDGET_SECONDS,
        )
    return OpmlReport(
        added=[
            ImportedSource(id=a.id, name=a.name, url=a.url, status=a.status) for a in report.added
        ],
        known=[KnownSource(url=k.url, name=k.name, status=k.status) for k in report.known],
        failed=[FailedOutline(url=f.url, reason=f.reason) for f in report.failed],
        unchecked=report.unchecked,
    )


@router.get(
    "/{source_id:int}",
    summary="Get a source",
    responses=problems.responses(HTTPStatus.NOT_FOUND),
)
def get_source(session: DbSession, profile: CurrentProfile, source_id: Id) -> SourceOut:
    return subscription_out(session, sources.get_subscription(session, profile.id, source_id))


@router.post(
    "",
    summary="Add a source",
    status_code=status.HTTP_201_CREATED,
    responses=problems.responses(HTTPStatus.BAD_REQUEST, HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT),
)
def add_source(
    sessions: Sessions,
    clients: Clients,
    profile: CurrentProfile,
    actor: Actor,
    admin: IsAdmin,
    new: NewSource,
) -> SourceOut:
    """Looks up the feed of the page, then reads it from the next digest on.

    A feed another profile reads already is subscribed to as it is; a dead
    one is fetched again only when an admin adds it. 404 when
    the page has no RSS or Atom feed, 409 when it is already one of this
    profile's sources (whatever its status: enable a muted or rejected one
    instead).
    """
    with sessions.begin() as session:
        # Before any request to the site, as the finder will read the URL.
        sources.ensure_unknown(session, profile.id, with_scheme(new.url))
    # No transaction is held while the site answers.
    with clients.feed_finder() as finder:
        found = sources.find_feed(finder, new.url)
    with sessions.begin() as session:
        subscription = sources.add_source(
            session,
            profile.id,
            found.url,
            actor=actor,
            name=new.name,
            title=found.title,
            site_url=found.site_url,
            revive=admin,
        )
        return subscription_out(session, subscription)


@router.patch(
    "/{source_id:int}",
    summary="Rename a source or change its status",
    responses=problems.responses(
        HTTPStatus.BAD_REQUEST, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT
    ),
)
def change_source(
    session: DbSession,
    profile: CurrentProfile,
    actor: Actor,
    admin: IsAdmin,
    source_id: Id,
    change: SourceChange,
) -> SourceOut:
    """Sources are never deleted: a muted or rejected one keeps its history and
    is not proposed again. An admin enabling a dead feed fetches it again, for
    every profile; a member's stays dead until an admin marks it working. 403
    when someone other than an admin renames."""
    subscription = sources.get_subscription(session, profile.id, source_id)
    if change.name is not None:
        if not admin:
            raise ProblemError(HTTPStatus.FORBIDDEN, "Only an admin renames a shared source.")
        sources.rename_source(session, subscription.source, change.name, actor=actor)
    if change.status is not None:
        sources.change_status(
            session,
            subscription,
            SubscriptionStatus(change.status.value),
            actor=actor,
            reason=change.reason,
            revive=admin,
        )
    return subscription_out(session, subscription)
