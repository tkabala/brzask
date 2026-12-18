"""`/open`: follow an article's link and record the open.

Outside the versioned API, as its URLs end up in feed readers, mail and
bookmarks and must keep working.
"""

from datetime import UTC, datetime
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse

from brzask.api import problems
from brzask.api.auth import AuthConfig, SessionCookie, identify
from brzask.api.deps import MAX_API_ID, NO_NUL, DbSession
from brzask.api.problems import ProblemError
from brzask.db.models import Profile
from brzask.services import auth
from brzask.services.errors import NotFoundError
from brzask.services.opens import article_link, open_article
from brzask.services.profiles import default_profile
from brzask.urls import at_second

router = APIRouter(tags=["articles"])

ArticleId = Annotated[int, Query(alias="id", ge=1, le=MAX_API_ID, description="Article ID.")]
ProfileId = Annotated[
    int | None,
    Query(
        alias="p",
        ge=1,
        le=MAX_API_ID,
        description="The profile the open is recorded in; the default one when left out.",
    ),
]

Signature = Annotated[
    str | None,
    Query(max_length=64, pattern=NO_NUL, description="From the article's `open_url`."),
]

# A day: longer than nearly any video, and keeps the number small.
MAX_SECOND = 86_400

Second = Annotated[
    int | None,
    Query(
        ge=0,
        le=MAX_SECOND,
        description="Second of the video to start at, from a chapter's `open_url`.",
    ),
]

# Every open must reach the server; a cached redirect would skip recording it.
NO_STORE = {"Cache-Control": "no-store"}


@router.get(
    "/open",
    summary="Open an article",
    response_class=RedirectResponse,
    status_code=HTTPStatus.FOUND,
    responses={
        HTTPStatus.FOUND.value: {
            "description": "Redirect to the article.",
            "headers": {"Location": {"schema": {"type": "string"}}},
        },
        **problems.responses(HTTPStatus.BAD_REQUEST, HTTPStatus.UNAUTHORIZED, HTTPStatus.NOT_FOUND),
    },
)
def open_link(
    request: Request,
    session: DbSession,
    config: AuthConfig,
    token: SessionCookie,
    article_id: ArticleId,
    profile_id: ProfileId = None,
    t: Second = None,
    sig: Signature = None,
) -> RedirectResponse:
    """Redirects to the article and records its first open in the profile; later
    opens change nothing.

    Works with the signature from the article's `open_url`, or with a session
    of the profile's user. With `t`, a video opens at that second; the
    signature covers it, and the profile.
    """
    profile = _check_access(request, session, config, token, profile_id, article_id, t, sig)
    link = open_article(session, profile.id, article_id, datetime.now(UTC))
    return _redirect(link, t)


@router.head("/open", include_in_schema=False)
def peek_link(
    request: Request,
    session: DbSession,
    config: AuthConfig,
    token: SessionCookie,
    article_id: ArticleId,
    profile_id: ProfileId = None,
    t: Second = None,
    sig: Signature = None,
) -> RedirectResponse:
    """The same redirect without recording, so link checkers and previews that
    only look do not count as reading."""
    profile = _check_access(request, session, config, token, profile_id, article_id, t, sig)
    return _redirect(article_link(session, profile.id, article_id), t)


def _redirect(link: str, t: int | None) -> RedirectResponse:
    target = link if t is None else at_second(link, t)
    return RedirectResponse(target, status_code=HTTPStatus.FOUND, headers=NO_STORE)


def _check_access(
    request: Request,
    session: DbSession,
    config: AuthConfig,
    token: str | None,
    profile_id: int | None,
    article_id: int,
    t: int | None,
    sig: str | None,
) -> Profile:
    """The profile to record the open in, when the request may open the link.

    Links are opened from feed readers and mail, which send no session: a
    valid signature is enough. Without one, the request needs a session of
    the profile's user. Links from before profiles carry no `p` and record in
    the default profile.
    """
    if config.mode == "none" or auth.link_signature_matches(
        config.signing_secret(), article_id, sig, t, profile_id=profile_id
    ):
        return _profile(session, profile_id)
    # Looked up only for someone logged in: an unsigned request must not learn
    # which profile IDs exist.
    identity = identify(request, session, config, token)
    if identity is not None:
        profile = _profile(session, profile_id)
        if identity.user_id == profile.user_id and identity.profile_id in (None, profile.id):
            return profile
    raise ProblemError(HTTPStatus.UNAUTHORIZED, "This link is not signed; log in to open it.")


def _profile(session: DbSession, profile_id: int | None) -> Profile:
    profile = default_profile(session) if profile_id is None else session.get(Profile, profile_id)
    if profile is None:
        raise NotFoundError(f"no profile {profile_id}")
    return profile
