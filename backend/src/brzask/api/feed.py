"""`/feed`: the digest of the last days as Atom, for feed readers.

Outside the versioned API, like `/open`: its URL lives in readers. Readers
send no session or header, so the URL carries a `feed` token, which opens
nothing else; each entry links through the signed `/open`, so reading from
the feed counts as an open.
"""

import hashlib
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response

from brzask.api import problems
from brzask.api.atom import FeedEntry, atom_feed
from brzask.api.auth import AuthConfig, public_origin
from brzask.api.deps import NO_NUL, DbSession
from brzask.api.problems import ProblemError
from brzask.config import get_settings
from brzask.db.models import TokenScope
from brzask.services import digests, tokens
from brzask.services.profiles import default_profile

router = APIRouter(tags=["digests"])

# A choice, not a measurement: a reader that polls once a week misses no day.
FEED_DAYS = 7
MEDIA_TYPE = "application/atom+xml; charset=utf-8"
# Readers poll; they must ask every time (the ETag makes that cheap), and no
# shared cache may keep a document reached with a token.
CACHE_CONTROL = "private, no-cache"
# An empty feed's `updated`: a fixed date, so its ETag holds between polls.
NO_ENTRIES = datetime.fromtimestamp(0, UTC)

FeedToken = Annotated[
    str | None,
    Query(
        max_length=200,
        pattern=NO_NUL,
        description="A feed token from `brzask tokens create --scope feed`.",
    ),
]


@router.get(
    "/feed",
    summary="The digest as an Atom feed",
    response_class=Response,
    responses={
        HTTPStatus.OK.value: {
            "description": "Atom feed of the last days' digests, newest first.",
            "content": {"application/atom+xml": {}},
        },
        HTTPStatus.NOT_MODIFIED.value: {"description": "Unchanged since the given ETag."},
        **problems.responses(HTTPStatus.BAD_REQUEST, HTTPStatus.UNAUTHORIZED),
    },
)
def get_feed(
    request: Request,
    session: DbSession,
    config: AuthConfig,
    token: FeedToken = None,
    if_none_match: Annotated[str | None, Header(max_length=1000)] = None,
) -> Response:
    """The last seven days with a digest of the token's profile, each article linking
    through `/open`."""
    profile_id = (
        default_profile(session).id if config.mode == "none" else _feed_profile(session, token)
    )
    if profile_id is None:
        raise ProblemError(
            HTTPStatus.UNAUTHORIZED,
            "Add ?token= with a token from 'brzask tokens create --scope feed'.",
        )
    origin = public_origin(request, config)
    entries = [
        FeedEntry(
            id=f"urn:brzask:article:{row.article_id}",
            title=row.digest_title or row.article.title,
            link=origin + config.open_url(profile_id, row.article_id),
            summary=row.summary,
            why_it_matters=row.why_it_matters,
            topic=row.topic,
            source=row.article.source.name if row.article.source else None,
            published=row.shown_at or row.article.first_seen_at,
        )
        for day in digests.recent_digests(session, profile_id, FEED_DAYS)
        for row in day.articles
    ]
    updated = max((e.published for e in entries), default=NO_ENTRIES)
    body = atom_feed(
        entries,
        base=origin + config.root_path,
        language=get_settings().digest.language,
        updated=updated,
    )
    etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
    headers = {"ETag": etag, "Cache-Control": CACHE_CONTROL}
    if if_none_match is not None and etag in _etags(if_none_match):
        return Response(status_code=HTTPStatus.NOT_MODIFIED, headers=headers)
    return Response(body, media_type=MEDIA_TYPE, headers=headers)


def _feed_profile(session: DbSession, value: str | None) -> int | None:
    """The profile of a valid feed token, whose digest the feed shows."""
    if value is None:
        return None
    token = tokens.authenticate_token(session, value, datetime.now(UTC))
    if token is None or token.scope is not TokenScope.FEED:
        return None
    return token.profile_id


def _etags(header: str) -> set[str]:
    """The tags in If-None-Match; weak ones compare equal (RFC 9110, 13.1.2)."""
    return {tag.strip().removeprefix("W/") for tag in header.split(",")}
