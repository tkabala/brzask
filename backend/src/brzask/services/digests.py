"""Reading digests: a day's articles, the archive, and why an article was ranked where it was."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from brzask.db.models import ArticleBrief, Profile, ProfileArticle, Run
from brzask.repositories import BriefRepository, ProfileArticleRepository, RunRepository
from brzask.repositories.articles import DigestDay
from brzask.services.errors import NotFoundError
from brzask.services.profiles import brief_language, label


def digest_for(session: Session, profile_id: int, day: date) -> Sequence[ProfileArticle]:
    """The articles of the profile's digest of `day` in order; empty when there is none."""
    return ProfileArticleRepository(session, profile_id).digest(day)


def digest_days(
    session: Session, profile_id: int, limit: int, before: date | None = None
) -> list[DigestDay]:
    """Days with a digest, newest first, `limit` at a time; `before` is the last day seen."""
    return ProfileArticleRepository(session, profile_id).digest_days(limit, before)


@dataclass(frozen=True, slots=True)
class DigestOfDay:
    day: date
    articles: Sequence[ProfileArticle]  # in digest order, articles and sources loaded


def recent_digests(session: Session, profile_id: int, days: int) -> list[DigestOfDay]:
    """The profile's newest `days` days with a digest, newest first."""
    return [
        DigestOfDay(d.day, digest_for(session, profile_id, d.day))
        for d in digest_days(session, profile_id, days)
    ]


def get_article(session: Session, profile_id: int, article_id: int) -> ProfileArticle:
    """The article as the profile sees it; NotFoundError when it is not in the profile."""
    article = ProfileArticleRepository(session, profile_id).get(article_id)
    if article is None:
        raise NotFoundError(f"no article {article_id}")
    return article


def get_brief(
    session: Session, profile_id: int, article_id: int
) -> tuple[ProfileArticle, ArticleBrief]:
    """An article with its brief; NotFoundError when either is missing."""
    article = get_article(session, profile_id, article_id)
    brief = BriefRepository(session, brief_language(session, profile_id)).get(article_id)
    if brief is None:
        raise NotFoundError(f"article {article_id} has no brief")
    return article, brief


def briefed(session: Session, profile_id: int, articles: Iterable[ProfileArticle]) -> set[int]:
    """Article IDs of those of `articles` that have a brief in the profile's language."""
    repository = BriefRepository(session, brief_language(session, profile_id))
    return repository.ids_with_brief(article.article_id for article in articles)


@dataclass(frozen=True, slots=True)
class RankingExplanation:
    """What is known about how an article reached its place.

    The run counts come from the stats of the digest run that showed it;
    they are None when that run is unknown or did not record them.
    """

    article: ProfileArticle
    run: Run | None
    pool: int | None  # candidates the run considered
    ranked: int | None  # candidates the ranking put in order
    top: int | None  # best ranked, kept for extraction and deduplication
    ranking_method: str | None
    deduplicated_to: int | None  # top candidates left after deduplication
    deduplication_method: str | None


def explain_ranking(session: Session, profile_id: int, article_id: int) -> RankingExplanation:
    article = get_article(session, profile_id, article_id)
    run = (
        RunRepository(session).digest_started_at(article.shown_at)
        if article.shown_at is not None
        else None
    )
    stats = profile_stats(session, run, profile_id) if run is not None else {}
    return RankingExplanation(
        article=article,
        run=run,
        pool=_count(stats, "pool", "candidates"),
        ranked=_count(stats, "ranking", "ranked"),
        top=_count(stats, "ranking", "top"),
        ranking_method=_text(stats, "ranking", "method"),
        deduplicated_to=_count(stats, "deduplication", "survivors"),
        deduplication_method=_text(stats, "deduplication", "same_day_method"),
    )


def profile_stats(session: Session, run: Run, profile_id: int) -> dict[str, Any]:
    """The stats a run recorded for the profile; runs from before profiles kept them at
    the top. Empty when the run did not run for the profile."""
    profiles = run.stats.get("profiles")
    if not isinstance(profiles, dict):
        return run.stats
    profile = session.get(Profile, profile_id)
    found = profile_entry(profiles, profile) if profile is not None else None
    return found if found is not None else {}


def profile_entry(profiles: dict[str, Any], profile: Profile) -> dict[str, Any] | None:
    """The profile's entry in a run's `stats["profiles"]`: by its ID, which survives
    a rename; entries that recorded no ID by the name the profile has now."""
    for entry in profiles.values():
        if isinstance(entry, dict) and entry.get("profile_id") == profile.id:
            return entry
    found = profiles.get(label(profile))
    return found if isinstance(found, dict) and "profile_id" not in found else None


def _value(stats: dict[str, Any], stage: str, key: str) -> object:
    section = stats.get(stage)
    return section.get(key) if isinstance(section, dict) else None


def _count(stats: dict[str, Any], stage: str, key: str) -> int | None:
    value = _value(stats, stage, key)
    # bool is an int; a count never is one.
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _text(stats: dict[str, Any], stage: str, key: str) -> str | None:
    value = _value(stats, stage, key)
    return value if isinstance(value, str) else None
