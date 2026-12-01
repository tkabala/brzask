"""Feeds and their per-source statistics."""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, Select, Subquery, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from brzask.db.models import (
    Article,
    ArticleState,
    ProfileArticle,
    Source,
    SourceHealth,
    SourceKind,
    SourceOrigin,
    SourceStatus,
    Subscription,
    SubscriptionStatus,
)
from brzask.urls import feed_key


@dataclass(frozen=True, slots=True)
class SourceStats:
    """What one source produced in a time window."""

    source_id: int
    articles: int
    ranked: int  # made the top of the ranking (rank set)
    shown: int
    opened: int


@dataclass(frozen=True, slots=True)
class SourceRecord:
    """A source's whole history in counts, for survival statistics."""

    source_id: int
    origin: SourceOrigin
    origin_detail: str | None
    status: SourceStatus
    created_at: datetime
    articles: int
    shown: int
    opened: int


class SourceRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, source_id: int) -> Source | None:
        return self.session.get(Source, source_id)

    def get_for_update(self, source_id: int) -> Source | None:
        """The source, locked until the transaction ends."""
        return self.session.get(Source, source_id, with_for_update=True)

    def get_many(self, source_ids: Collection[int]) -> dict[int, Source]:
        """Sources by ID; IDs that do not exist are left out."""
        if not source_ids:
            return {}
        query = select(Source).where(Source.id.in_(source_ids))
        return {source.id: source for source in self.session.scalars(query)}

    def get_by_url(self, url: str) -> Source | None:
        """The source with this feed, its URL compared by `feed_key`."""
        key = feed_key(url)
        # A key only lowers case, so every match is among the case-insensitive ones.
        query = (
            select(Source).where(func.lower(Source.url) == url.strip().lower()).order_by(Source.id)
        )
        return next((s for s in self.session.scalars(query) if feed_key(s.url) == key), None)

    def find(self, *statuses: SourceHealth) -> Sequence[Source]:
        """The whole catalogue by name, or only the sources with one of `statuses`."""
        query = select(Source).order_by(Source.name)
        if statuses:
            query = query.where(Source.status.in_(statuses))
        return self.session.scalars(query).all()

    def page(
        self,
        limit: int,
        statuses: Collection[SourceHealth] = (),
        after: tuple[str, int] | None = None,
        *,
        read_or_in: int | None = None,
    ) -> Sequence[Source]:
        """Up to `limit` catalogue sources by name, after the (name, id) key `after`.

        With `read_or_in` (a profile ID): only feeds some profile actively
        reads, and those with any subscription of that profile.
        """
        query = select(Source).order_by(Source.name, Source.id).limit(limit)
        if read_or_in is not None:
            query = query.where(Source.id.in_(_read_or_in(read_or_in)))
        if statuses:
            query = query.where(Source.status.in_(statuses))
        if after is not None:
            query = query.where(tuple_(Source.name, Source.id) > tuple_(*after))
        return self.session.scalars(query).all()

    def is_read_or_in(self, source_id: int, profile_id: int) -> bool:
        """Whether some profile actively reads the feed, or `profile_id` has it in any status."""
        return source_id in self.session.scalars(_read_or_in(profile_id, source_id)).all()

    def fetched(self, profile_ids: Collection[int]) -> Sequence[Source]:
        """Working feeds with an active subscription in any of `profile_ids`, by name."""
        if not profile_ids:
            return []
        subscribed = select(Subscription.source_id).where(
            Subscription.profile_id.in_(profile_ids),
            Subscription.status == SubscriptionStatus.ACTIVE,
        )
        query = (
            select(Source)
            .where(Source.status == SourceHealth.ACTIVE, Source.id.in_(subscribed))
            .order_by(Source.name)
        )
        return self.session.scalars(query).all()

    def subscribers(self, source_ids: Collection[int]) -> dict[int, int]:
        """Active subscriptions per source (sources without any are left out)."""
        if not source_ids:
            return {}
        query = (
            select(Subscription.source_id, func.count())
            .where(
                Subscription.source_id.in_(source_ids),
                Subscription.status == SubscriptionStatus.ACTIVE,
            )
            .group_by(Subscription.source_id)
        )
        return {source_id: count for source_id, count in self.session.execute(query)}

    def get_by_name(self, name: str) -> Source | None:
        """Names are compared ignoring case, as people type them (and unique that way)."""
        query = select(Source).where(func.lower(Source.name) == func.lower(name))
        return self.session.scalars(query).one_or_none()

    def count_by_status(self) -> dict[SourceHealth, int]:
        query = select(Source.status, func.count()).group_by(Source.status)
        return {status: count for status, count in self.session.execute(query)}

    def add(
        self,
        *,
        name: str,
        url: str,
        kind: SourceKind = SourceKind.FEED,
        site_url: str | None = None,
        added_by: int | None = None,
    ) -> Source | None:
        """Insert a feed into the catalogue; None when its URL or name is already taken."""
        statement = (
            insert(Source)
            .values(name=name, url=url, kind=kind, site_url=site_url, added_by=added_by)
            .on_conflict_do_nothing()
            .returning(Source)
        )
        return self.session.scalars(statement).one_or_none()

    def set_health(self, source: Source, status: SourceHealth, note: str | None = None) -> None:
        source.status = status
        source.health_note = note
        self.session.flush()

    def set_fetch_validators(
        self, source: Source, etag: str | None, last_modified: str | None
    ) -> None:
        """Remember the feed's validators, sent back on the next fetch."""
        source.etag = etag
        source.last_modified = last_modified
        self.session.flush()

    def absorb(self, source: Source, other: Source) -> int:
        """Give `other`'s articles and subscriptions to `source` and delete `other`;
        returns the articles moved.

        A profile subscribed to both keeps its subscription to `source`.
        """
        result = self.session.execute(
            update(Article).where(Article.source_id == other.id).values(source_id=source.id)
        )
        taken = select(Subscription.profile_id).where(Subscription.source_id == source.id)
        self.session.execute(
            update(Subscription)
            .where(Subscription.source_id == other.id, Subscription.profile_id.not_in(taken))
            .values(source_id=source.id)
        )
        # A loaded `other.articles` would be cleared on delete, setting the
        # moved articles' source to NULL; reloaded, it is empty.
        self.session.expire(other, ["articles"])
        self.session.delete(other)
        self.session.flush()
        return int(result.rowcount)  # type: ignore[attr-defined]

    def reset_fetch_health(self, source: Source) -> None:
        """Forget past fetch failures; the next fetch starts a new record."""
        source.failing_since = None
        source.permanent_failing_since = None
        source.failed_at = None
        source.fetch_failures = 0
        source.fetch_error = None
        self.session.flush()

    def record_fetch(
        self, source: Source, at: datetime, *, error: str | None = None, temporary: bool = False
    ) -> None:
        """Update fetch health: a success (no `error`) clears the run of failures."""
        if error is None:
            source.fetched_at = at
            self.reset_fetch_health(source)
            return
        source.failing_since = source.failing_since or at
        source.permanent_failing_since = None if temporary else source.permanent_failing_since or at
        source.failed_at = at
        source.fetch_failures += 1
        source.fetch_error = error
        self.session.flush()

    def records(self, profile_id: int) -> list[SourceRecord]:
        """Every subscription of the profile with the counts of its source's articles
        that entered the profile's pool, shown and opened, over all time."""
        counts = _article_counts(profile_id)
        query = (
            select(
                Subscription,
                func.coalesce(counts.c.articles, 0),
                func.coalesce(counts.c.shown, 0),
                func.coalesce(counts.c.opened, 0),
            )
            .join(Subscription.source)
            .outerjoin(counts, counts.c.source_id == Subscription.source_id)
            .where(Subscription.profile_id == profile_id)
            .order_by(Subscription.source_id)
        )
        return [
            SourceRecord(
                source_id=sub.source_id,
                origin=sub.origin,
                origin_detail=sub.origin_detail,
                status=sub.view_status,
                created_at=sub.created_at,
                articles=articles,
                shown=shown,
                opened=opened,
            )
            for sub, articles, shown, opened in self.session.execute(query).tuples()
        ]

    def stats(
        self, since: datetime, source_ids: Collection[int] | None = None, *, profile_id: int
    ) -> dict[int, SourceStats]:
        """Counts per source for articles first seen at or after `since` that entered
        `profile_id`'s pool; ranked, shown and opened as that profile saw them.

        Grouped by `source_id`, so renaming a source keeps its history. Every
        source (or every one of `source_ids`) is present, with zeros when it
        published nothing.
        """
        where = [Article.first_seen_at >= since]
        if source_ids is not None:
            where.append(Article.source_id.in_(source_ids))
        window = _article_counts(profile_id, *where)
        query = select(
            Source.id,
            func.coalesce(window.c.articles, 0),
            func.coalesce(window.c.ranked, 0),
            func.coalesce(window.c.shown, 0),
            func.coalesce(window.c.opened, 0),
        ).outerjoin(window, window.c.source_id == Source.id)
        if source_ids is not None:
            query = query.where(Source.id.in_(source_ids))
        return {
            source_id: SourceStats(source_id, articles, ranked, shown, opened)
            for source_id, articles, ranked, shown, opened in self.session.execute(query)
        }


def _article_counts(profile_id: int, *where: ColumnElement[bool]) -> Subquery:
    """Per source, of the articles matching `where` that entered `profile_id`'s pool:
    how many, and how many were ranked, shown and engaged with there.

    Articles are shared, so a feed's articles stored for another profile's pool
    are left out: they say nothing about what this profile does with the feed.
    """
    return (
        select(
            Article.source_id,
            func.count(ProfileArticle.article_id).label("articles"),
            func.count(ProfileArticle.rank).label("ranked"),
            func.count().filter(ProfileArticle.state == ArticleState.SHOWN).label("shown"),
            func.count(ProfileArticle.engaged_at).label("opened"),  # the original or the brief
        )
        .outerjoin(
            ProfileArticle,
            (ProfileArticle.article_id == Article.id) & (ProfileArticle.profile_id == profile_id),
        )
        .where(*where)
        .group_by(Article.source_id)
        .subquery()
    )


def _read_or_in(profile_id: int, source_id: int | None = None) -> Select[int]:
    """IDs of feeds some profile actively reads, or that `profile_id` has in any status."""
    query = select(Subscription.source_id).where(
        or_(
            Subscription.status == SubscriptionStatus.ACTIVE,
            Subscription.profile_id == profile_id,
        )
    )
    return query if source_id is None else query.where(Subscription.source_id == source_id)
