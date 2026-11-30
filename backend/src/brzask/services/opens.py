"""Opening an article or entering its brief: the preference signals."""

from datetime import datetime
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from brzask.repositories import BriefRepository, ProfileArticleRepository
from brzask.services.errors import NotFoundError, ServiceError
from brzask.services.profiles import brief_language


def article_link(session: Session, profile_id: int, article_id: int) -> str:
    """Where an article of the profile lives; only web links are followed."""
    row = ProfileArticleRepository(session, profile_id).get(article_id)
    if row is None:
        raise NotFoundError(f"no article {article_id}")
    article = row.article
    if urlsplit(article.link).scheme not in {"http", "https"}:
        raise ServiceError(f"article {article_id} has no web link")
    return article.link


def open_article(session: Session, profile_id: int, article_id: int, now: datetime) -> str:
    """Record that the article was opened and return its link.

    Only the first open is kept, so following the link again, from the digest,
    a feed reader or a bookmark, changes nothing.
    """
    link = article_link(session, profile_id, article_id)
    ProfileArticleRepository(session, profile_id).record_open(article_id, now)
    return link


def open_brief(session: Session, profile_id: int, article_id: int, now: datetime) -> None:
    """Record that the article's brief was viewed; only the first view is kept.

    NotFoundError when there is no such article or it has no brief, e.g. a
    page that still thinks it has one; nothing is recorded then.
    """
    if BriefRepository(session, brief_language(session, profile_id)).get(article_id) is None:
        raise NotFoundError(f"article {article_id} has no brief")
    if not ProfileArticleRepository(session, profile_id).record_brief_open(article_id, now):
        raise NotFoundError(f"no article {article_id}")
