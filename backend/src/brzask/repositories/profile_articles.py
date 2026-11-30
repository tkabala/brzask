"""One profile's view of articles: its pool, rankings, digests and opens."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from typing import Literal

from sqlalchemy import Select, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, contains_eager
from sqlalchemy.orm.util import identity_key

from brzask.db.models import (
    Article,
    ArticleEmbedding,
    ArticleState,
    ProfileArticle,
    Run,
    RunKind,
    Source,
)
from brzask.repositories.articles import (
    ArticleCounts,
    DigestDay,
    DigestEntry,
    DigestRun,
    OpenedArticle,
    SimilarArticle,
)

# Rows per INSERT in `ensure_seen`: two bind parameters each, far below the
# 65,535 parameters Postgres accepts in one statement.
_INSERT_BATCH = 5000


class ProfileArticleRepository:
    """Reads and writes the articles of one profile; another profile's rows stay unseen."""

    def __init__(self, session: Session, profile_id: int) -> None:
        self.session = session
        self.profile_id = profile_id

    def _rows(self) -> Select[ProfileArticle]:
        """This profile's rows, each with its article and the article's source."""
        return (
            select(ProfileArticle)
            .join(ProfileArticle.article)
            .options(contains_eager(ProfileArticle.article).joinedload(Article.source))
            .where(ProfileArticle.profile_id == self.profile_id)
        )

    def get(self, article_id: int) -> ProfileArticle | None:
        """The article as this profile sees it; None when it never entered this profile."""
        return self.session.get(ProfileArticle, (self.profile_id, article_id))

    # --- Candidates --------------------------------------------------------------

    def ensure_seen(self, article_ids: Iterable[int]) -> None:
        """Put these articles in this profile's pool; rows already there stay as they are."""
        ids = list(dict.fromkeys(article_ids))
        for start in range(0, len(ids), _INSERT_BATCH):
            rows = [
                {"profile_id": self.profile_id, "article_id": article_id}
                for article_id in ids[start : start + _INSERT_BATCH]
            ]
            self.session.execute(insert(ProfileArticle).values(rows).on_conflict_do_nothing())

    def shown_links(self, since: datetime | None = None) -> set[str]:
        """Links of articles shown at or after `since`, or ever."""
        query = (
            select(Article.link)
            .join(ProfileArticle, ProfileArticle.article_id == Article.id)
            .where(
                ProfileArticle.profile_id == self.profile_id,
                ProfileArticle.state == ArticleState.SHOWN,
            )
        )
        if since is not None:
            query = query.where(ProfileArticle.shown_at >= since)
        return set(self.session.scalars(query))

    def repeat_links(self) -> set[str]:
        """Links of articles dropped as repeats of shown ones."""
        query = (
            select(Article.link)
            .join(ProfileArticle, ProfileArticle.article_id == Article.id)
            .where(
                ProfileArticle.profile_id == self.profile_id,
                ProfileArticle.state == ArticleState.REPEAT,
            )
        )
        return set(self.session.scalars(query))

    def mark_repeats(self, article_ids: Iterable[int]) -> None:
        """Keep these articles out of later pools; a shown article stays shown."""
        ids = list(article_ids)
        if ids:
            self.session.execute(
                update(ProfileArticle)
                .where(
                    ProfileArticle.profile_id == self.profile_id,
                    ProfileArticle.article_id.in_(ids),
                    ProfileArticle.state == ArticleState.SEEN,
                )
                .values(state=ArticleState.REPEAT)
                .execution_options(synchronize_session=False)
            )
            self._expire_cached(ids)

    def carry_over(self, since: datetime) -> Sequence[ProfileArticle]:
        """Articles first seen at or after `since` that no digest has shown yet."""
        query = (
            self._rows()
            .where(ProfileArticle.state == ArticleState.SEEN, Article.first_seen_at >= since)
            .order_by(Article.first_seen_at, Article.id)
        )
        return self.session.scalars(query).all()

    def shown_embeddings(
        self, since: datetime, model: str, before: datetime | None = None
    ) -> list[list[float]]:
        """Vectors of articles shown from `since` (until `before`), from `model` only."""
        query = (
            select(ArticleEmbedding.embedding)
            .join(ProfileArticle, ProfileArticle.article_id == ArticleEmbedding.article_id)
            .where(
                ProfileArticle.profile_id == self.profile_id,
                ArticleEmbedding.model == model,
                ProfileArticle.state == ArticleState.SHOWN,
                ProfileArticle.shown_at >= since,
            )
        )
        if before is not None:
            query = query.where(ProfileArticle.shown_at < before)
        return [list(vector) for vector in self.session.scalars(query)]

    def recent_opens(
        self, since: datetime, limit: int, before: datetime | None = None
    ) -> list[OpenedArticle]:
        """Articles engaged with (original or brief opened) at or after `since`, and
        before `before`, most recent first.
        """
        query = (
            select(Article.title, ProfileArticle.topic, Source.name, ProfileArticle.engaged_at)
            .join(Article, Article.id == ProfileArticle.article_id)
            .outerjoin(Source, Article.source_id == Source.id)
            .where(
                ProfileArticle.profile_id == self.profile_id,
                ProfileArticle.engaged_at >= since,
            )
            .order_by(ProfileArticle.engaged_at.desc())
            .limit(limit)
        )
        if before is not None:
            query = query.where(ProfileArticle.engaged_at < before)
        return [
            OpenedArticle(title, topic, source_name, engaged_at)
            for title, topic, source_name, engaged_at in self.session.execute(query)
            if engaged_at is not None
        ]

    def opened_since(self, since: datetime) -> Sequence[ProfileArticle]:
        """Articles engaged with at or after `since`, most recent first."""
        query = (
            self._rows()
            .where(ProfileArticle.engaged_at >= since)
            .order_by(ProfileArticle.engaged_at.desc())
        )
        return self.session.scalars(query).all()

    def seen_between(
        self, since: datetime, started: datetime, finished: datetime
    ) -> Sequence[ProfileArticle]:
        """Articles a digest run from `started` to `finished` could choose from, with sources.

        First seen from `since` until the run finished (a run stores its fresh
        entries after it starts) and not shown before it started: the pool of a
        past day as far as it was stored, for `brzask replay`. Articles without
        a source are left out.
        """
        query = (
            self._rows()
            .where(
                Article.first_seen_at >= since,
                Article.first_seen_at <= finished,
                Article.source_id.is_not(None),
                ProfileArticle.shown_at.is_(None) | (ProfileArticle.shown_at >= started),
            )
            .order_by(Article.first_seen_at, Article.id)
        )
        return self.session.scalars(query).all()

    # --- Pipeline results --------------------------------------------------------

    def set_ranks(self, ranks: Mapping[int, int]) -> None:
        """Store ranking positions by article ID."""
        if ranks:
            self.session.execute(
                update(ProfileArticle),
                [
                    {"profile_id": self.profile_id, "article_id": article_id, "rank": rank}
                    for article_id, rank in ranks.items()
                ],
            )
            self._expire_cached(ranks)

    def last_digest_position(self, day: date) -> int | None:
        """Highest position in the digest for `day`; None when there is no digest yet."""
        query = select(func.max(ProfileArticle.digest_position)).where(
            ProfileArticle.profile_id == self.profile_id, ProfileArticle.digest_date == day
        )
        return self.session.scalar(query)

    def mark_shown(self, day: date, entries: Sequence[DigestEntry], shown_at: datetime) -> None:
        if not entries:
            return
        self.ensure_seen(entry.article_id for entry in entries)
        self.session.execute(
            update(ProfileArticle),
            [
                {
                    "profile_id": self.profile_id,
                    "article_id": entry.article_id,
                    "state": ArticleState.SHOWN,
                    "shown_at": shown_at,
                    "digest_date": day,
                    "digest_position": entry.position,
                    "digest_title": entry.title,
                    "summary": entry.summary,
                    "why_it_matters": entry.why_it_matters,
                    "topic": entry.topic,
                }
                for entry in entries
            ],
        )
        self._expire_cached(entry.article_id for entry in entries)

    def _expire_cached(self, article_ids: Iterable[int]) -> None:
        """Bulk updates by ID skip the identity map; reload already-loaded rows on next access."""
        for article_id in article_ids:
            key = identity_key(ProfileArticle, (self.profile_id, article_id))
            cached = self.session.identity_map.get(key)
            if cached is not None:
                self.session.expire(cached)

    # --- Reading digests ---------------------------------------------------------

    def digest(self, day: date) -> Sequence[ProfileArticle]:
        """The digest for `day` in position order, with articles and sources loaded."""
        query = (
            self._rows()
            .where(ProfileArticle.digest_date == day)
            .order_by(ProfileArticle.digest_position)
        )
        return self.session.scalars(query).all()

    def digest_runs(self, since: date) -> list[DigestRun]:
        """Days with a digest from `since` on, oldest first, each with its first run.

        A digest's articles are marked shown with the run's start, so the first
        `shown_at` of a day is its run's start; the run row gives its end. Without
        that row, the latest first sighting among the day's articles stands in.
        """
        shown = (
            select(
                ProfileArticle.digest_date.label("day"),
                func.min(ProfileArticle.shown_at).label("started_at"),
                func.max(Article.first_seen_at).label("last_seen"),
            )
            .join(Article, Article.id == ProfileArticle.article_id)
            .where(
                ProfileArticle.profile_id == self.profile_id,
                ProfileArticle.digest_date >= since,
                ProfileArticle.shown_at.is_not(None),
            )
            .group_by(ProfileArticle.digest_date)
            .subquery()
        )
        finished_at = func.coalesce(
            Run.finished_at, func.greatest(shown.c.started_at, shown.c.last_seen)
        )
        query = (
            select(shown.c.day, shown.c.started_at, finished_at)
            .outerjoin(
                Run,
                (Run.kind == RunKind.DIGEST)
                & Run.dry_run.is_(False)
                & (Run.started_at == shown.c.started_at),
            )
            .order_by(shown.c.day)
        )
        return [
            DigestRun(day, started_at, finished)
            for day, started_at, finished in self.session.execute(query)
        ]

    def latest_digest_date(self) -> date | None:
        return self.session.scalar(
            select(func.max(ProfileArticle.digest_date)).where(
                ProfileArticle.profile_id == self.profile_id
            )
        )

    def titles_by_link(self, links: Iterable[str]) -> dict[str, str]:
        """Each known link's title, in the digest language when it was in this profile's digest."""
        query = (
            select(Article.link, func.coalesce(ProfileArticle.digest_title, Article.title))
            .outerjoin(
                ProfileArticle,
                (ProfileArticle.article_id == Article.id)
                & (ProfileArticle.profile_id == self.profile_id),
            )
            .where(Article.link.in_(list(links)))
        )
        return {link: title for link, title in self.session.execute(query)}

    def shown_and_opened(
        self, first: date, last: date, by: Literal["source", "topic"]
    ) -> list[tuple[str | None, int, int, int]]:
        """(source name or topic, shown, originals opened, briefs entered) over the
        digests of `first`..`last`.
        """
        key = Source.name if by == "source" else ProfileArticle.topic
        query = (
            select(
                key,
                func.count(),
                func.count(ProfileArticle.opened_at),
                func.count(ProfileArticle.brief_opened_at),
            )
            .select_from(ProfileArticle)
            .join(Article, Article.id == ProfileArticle.article_id)
            .outerjoin(Source, Article.source_id == Source.id)
            .where(
                ProfileArticle.profile_id == self.profile_id,
                ProfileArticle.digest_date.between(first, last),
            )
            .group_by(key)
        )
        return [
            (name, shown, opened, briefs)
            for name, shown, opened, briefs in self.session.execute(query)
        ]

    def digest_days(self, limit: int, before: date | None = None) -> list[DigestDay]:
        """Days with a digest, newest first; `before` continues a previous page."""
        query = (
            select(ProfileArticle.digest_date, func.count(), func.count(ProfileArticle.engaged_at))
            .where(
                ProfileArticle.profile_id == self.profile_id,
                ProfileArticle.digest_date.is_not(None),
            )
            .group_by(ProfileArticle.digest_date)
            .order_by(ProfileArticle.digest_date.desc())
            .limit(limit)
        )
        if before is not None:
            query = query.where(ProfileArticle.digest_date < before)
        return [
            DigestDay(day, articles, opened)
            for day, articles, opened in self.session.execute(query)
            if day is not None
        ]

    def record_open(self, article_id: int, opened_at: datetime) -> str | None:
        """Keep the first open only; returns the link, or None for an article this
        profile does not have."""
        statement = (
            update(ProfileArticle)
            .where(
                ProfileArticle.profile_id == self.profile_id,
                ProfileArticle.article_id == article_id,
            )
            .values(opened_at=func.coalesce(ProfileArticle.opened_at, opened_at))
            .returning(ProfileArticle.article_id)
        )
        if self.session.scalar(statement) is None:
            return None
        self._expire_cached([article_id])
        return self.session.scalar(select(Article.link).where(Article.id == article_id))

    def record_brief_open(self, article_id: int, at: datetime) -> bool:
        """Keep the first view of the brief only; False for an article this profile
        does not have."""
        statement = (
            update(ProfileArticle)
            .where(
                ProfileArticle.profile_id == self.profile_id,
                ProfileArticle.article_id == article_id,
            )
            .values(brief_opened_at=func.coalesce(ProfileArticle.brief_opened_at, at))
            .returning(ProfileArticle.article_id)
        )
        found = self.session.scalar(statement) is not None
        if found:
            self._expire_cached([article_id])
        return found

    # --- Search ------------------------------------------------------------------

    def search_similar(
        self, vector: Sequence[float], model: str, limit: int
    ) -> list[SimilarArticle]:
        """This profile's nearest articles by cosine similarity, among vectors of the
        same model.

        An exact scan of the model's vectors, without a vector index (ADR 0004).
        """
        distance = ArticleEmbedding.embedding.cosine_distance(list(vector))
        query = (
            select(ProfileArticle, distance)
            .join(ProfileArticle.article)
            .options(contains_eager(ProfileArticle.article).joinedload(Article.source))
            .join(ArticleEmbedding, ArticleEmbedding.article_id == ProfileArticle.article_id)
            .where(ProfileArticle.profile_id == self.profile_id, ArticleEmbedding.model == model)
            .order_by(distance)
            .limit(limit)
        )
        return [
            SimilarArticle(row, 1.0 - float(value)) for row, value in self.session.execute(query)
        ]

    def search_text(self, text: str, limit: int) -> Sequence[ProfileArticle]:
        """This profile's articles whose title, digest title or summary contains `text`,
        newest first."""
        query = (
            self._rows()
            .where(
                Article.title.icontains(text, autoescape=True)
                | ProfileArticle.digest_title.icontains(text, autoescape=True)
                | ProfileArticle.summary.icontains(text, autoescape=True)
            )
            .order_by(Article.first_seen_at.desc(), Article.id.desc())
            .limit(limit)
        )
        return self.session.scalars(query).all()

    def counts(self) -> ArticleCounts:
        query = select(
            func.count(),
            func.count().filter(ProfileArticle.state == ArticleState.SHOWN),
            func.count(ProfileArticle.opened_at),
            func.count(ProfileArticle.brief_opened_at),
        ).where(ProfileArticle.profile_id == self.profile_id)
        total, shown, opened, briefs_opened = self.session.execute(query).one()
        return ArticleCounts(total, shown, opened, briefs_opened)
