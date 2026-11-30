"""Articles: the facts every profile shares (link, title, text, vectors).

What one profile did with an article lives in `ProfileArticleRepository`.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from itertools import batched

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.orm.util import identity_key

from brzask.db.models import Article, ProfileArticle
from brzask.repositories.embeddings import EmbeddingRepository

# Rows per INSERT in `add_new`: five bind parameters each, far below the 65,535
# parameters Postgres accepts in one statement.
_INSERT_BATCH = 1000


@dataclass(frozen=True, slots=True)
class NewArticle:
    link: str
    title: str
    source_id: int | None
    snippet: str | None = None
    published_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Extraction:
    article_id: int
    text: str | None
    extracted_by: str | None
    embedding: Sequence[float] | None
    embedding_model: str | None


@dataclass(frozen=True, slots=True)
class DigestRun:
    """The run that built a day's digest."""

    day: date
    started_at: datetime  # its articles' `shown_at`
    finished_at: datetime  # its fresh entries were stored by then


@dataclass(frozen=True, slots=True)
class DigestEntry:
    """One picked article, written in the digest language."""

    article_id: int
    position: int
    title: str
    summary: str
    why_it_matters: str
    topic: str


@dataclass(frozen=True, slots=True)
class OpenedArticle:
    title: str
    topic: str | None
    source_name: str | None
    opened_at: datetime  # `ProfileArticle.engaged_at`: an open of the original or of the brief


@dataclass(frozen=True, slots=True)
class DigestDay:
    day: date
    articles: int
    opened: int  # engaged: the original or the brief opened


@dataclass(frozen=True, slots=True)
class SimilarArticle:
    article: ProfileArticle
    similarity: float  # cosine similarity, 1.0 for identical direction


@dataclass(frozen=True, slots=True)
class ArticleCounts:
    total: int
    shown: int
    opened: int  # originals opened
    briefs_opened: int  # briefs entered, whether the original was opened or not


class ArticleRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, article_id: int) -> Article | None:
        return self.session.get(Article, article_id)

    # --- Candidates --------------------------------------------------------------

    def add_new(self, articles: Sequence[NewArticle]) -> dict[str, int]:
        """Store fetched entries; links already stored are left as they are.

        Returns the ID of every given link, new or not, so later stages can
        update candidates by ID.
        """
        ids: dict[str, int] = {}
        for batch in batched(articles, _INSERT_BATCH, strict=False):
            rows = [
                {
                    "link": article.link,
                    "title": article.title,
                    "source_id": article.source_id,
                    "snippet": article.snippet,
                    "published_at": article.published_at,
                }
                for article in batch
            ]
            self.session.execute(insert(Article).values(rows).on_conflict_do_nothing())
            links = [article.link for article in batch]
            query = select(Article.link, Article.id).where(Article.link.in_(links))
            ids.update(dict(self.session.execute(query).all()))
        return ids

    def links_by_source(self, since: datetime) -> list[tuple[int, str]]:
        """(source ID, link) of the articles first seen at or after `since`, newest first."""
        query = (
            select(Article.source_id, Article.link)
            .where(Article.source_id.is_not(None), Article.first_seen_at >= since)
            .order_by(
                func.coalesce(Article.published_at, Article.first_seen_at).desc(), Article.id.desc()
            )
        )
        return [(source_id, link) for source_id, link in self.session.execute(query) if source_id]

    def first_seen_since(self, since: datetime) -> Sequence[Article]:
        """Articles first seen at or after `since` that have a source, with sources loaded."""
        query = (
            select(Article)
            .options(joinedload(Article.source))
            .where(Article.first_seen_at >= since, Article.source_id.is_not(None))
            .order_by(Article.first_seen_at, Article.id)
        )
        return self.session.scalars(query).all()

    def save_extractions(self, extractions: Sequence[Extraction]) -> None:
        """Store each article's text and, when it has one, its vector under its model."""
        if not extractions:
            return
        self.session.execute(
            update(Article),
            [
                {
                    "id": extraction.article_id,
                    "extracted_text": extraction.text,
                    "extracted_by": extraction.extracted_by,
                }
                for extraction in extractions
            ],
        )
        self._expire_cached(extraction.article_id for extraction in extractions)
        by_model: dict[str, dict[int, Sequence[float]]] = {}
        for extraction in extractions:
            if extraction.embedding is not None and extraction.embedding_model is not None:
                by_model.setdefault(extraction.embedding_model, {})[extraction.article_id] = (
                    extraction.embedding
                )
        embeddings = EmbeddingRepository(self.session)
        for model, vectors in by_model.items():
            embeddings.add(model, vectors)

    def _expire_cached(self, article_ids: Iterable[int]) -> None:
        """Bulk updates by ID skip the identity map; reload already-loaded rows on next access."""
        for article_id in article_ids:
            cached = self.session.identity_map.get(identity_key(Article, article_id))
            if cached is not None:
                self.session.expire(cached)
