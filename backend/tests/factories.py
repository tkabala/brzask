"""Factories for test rows: sensible defaults, override what the test is about."""

import itertools
import math
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.db.models import (
    EMBEDDING_DIMENSIONS,
    Article,
    ArticleEmbedding,
    ArticleState,
    Conversation,
    ConversationMessage,
    DeepDive,
    DeepDiveStatus,
    Interest,
    MessageRole,
    MessageStatus,
    Run,
    RunKind,
    RunStatus,
    Source,
    SourceKind,
    SourceOrigin,
    SourceStatus,
    User,
    UserRole,
)
from brzask.repositories import ArticleRepository

TEST_MODEL = "test/embedding"


def unit_vector(*weights: float) -> list[float]:
    """A normalised vector whose first components are `weights`, the rest zero.

    `unit_vector(1, 0)` and `unit_vector(1, 1)` have cosine similarity 0.707.
    """
    norm = math.sqrt(sum(weight * weight for weight in weights))
    padded = [weight / norm for weight in weights]
    return padded + [0.0] * (EMBEDDING_DIMENSIONS - len(padded))


class Factories:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._sequence = itertools.count(1)

    def _add[T](self, row: T) -> T:
        self.session.add(row)
        self.session.flush()
        return row

    def user(
        self,
        username: str | None = None,
        *,
        role: UserRole = UserRole.ADMIN,
        password_hash: str | None = None,
        disabled_at: datetime | None = None,
    ) -> User:
        n = next(self._sequence)
        return self._add(
            User(
                username=username or f"user-{n}",
                role=role,
                password_hash=password_hash,
                disabled_at=disabled_at,
            )
        )

    def owner(self) -> User:
        """The admin every migrated database starts with."""
        owner = self.session.scalar(select(User).where(User.username == "owner"))
        return owner or self.user("owner")

    def source(
        self,
        name: str | None = None,
        *,
        status: SourceStatus = SourceStatus.ACTIVE,
        kind: SourceKind = SourceKind.FEED,
        origin: SourceOrigin = SourceOrigin.MANUAL,
        **fields: Any,
    ) -> Source:
        n = next(self._sequence)
        fields.setdefault("url", f"https://source-{n}.example/feed.xml")
        return self._add(
            Source(name=name or f"Source {n}", status=status, kind=kind, origin=origin, **fields)
        )

    def interest(
        self,
        topic: str | None = None,
        *,
        keywords: Sequence[str] = (),
        notes: str = "",
        active: bool = True,
    ) -> Interest:
        n = next(self._sequence)
        return self._add(
            Interest(
                topic=topic or f"Topic {n}", keywords=list(keywords), notes=notes, active=active
            )
        )

    def article(
        self,
        source: Source | None = None,
        *,
        first_seen_at: datetime | None = None,
        embedding: Sequence[float] | None = None,
        embedding_model: str | None = None,
        digest_date: date | None = None,
        digest_position: int | None = None,
        **fields: Any,
    ) -> Article:
        """An article; giving `digest_date` makes it shown in that day's digest.

        `embedding` stores a vector of `embedding_model` (default TEST_MODEL).

        The position defaults to the next free one for that day, `shown_at`
        to `first_seen_at`.
        """
        n = next(self._sequence)
        fields.setdefault("link", f"https://news.example/articles/{n}")
        fields.setdefault("title", f"Article {n}")
        seen = first_seen_at or datetime.now(UTC)
        if digest_date is not None:
            fields.setdefault("state", ArticleState.SHOWN)
            fields.setdefault("shown_at", seen)
            fields["digest_date"] = digest_date
            fields["digest_position"] = (
                digest_position
                if digest_position is not None
                else (ArticleRepository(self.session).last_digest_position(digest_date) or 0) + 1
            )
        article = self._add(
            Article(source_id=source.id if source else None, first_seen_at=seen, **fields)
        )
        if embedding is not None:
            self.embedding(article, embedding, embedding_model or TEST_MODEL)
        return article

    def embedding(
        self, article: Article, vector: Sequence[float], model: str = TEST_MODEL
    ) -> ArticleEmbedding:
        return self._add(
            ArticleEmbedding(article_id=article.id, model=model, embedding=list(vector))
        )

    def deep_dive(
        self,
        article: Article,
        *,
        focus: str = "",
        status: DeepDiveStatus = DeepDiveStatus.QUEUED,
        **fields: Any,
    ) -> DeepDive:
        return self._add(DeepDive(article_id=article.id, focus=focus, status=status, **fields))

    def answer(
        self,
        article: Article,
        finished_at: datetime,
        *,
        cost: float | None = None,
        usage: dict[str, Any] | None = None,
        status: MessageStatus = MessageStatus.DONE,
    ) -> ConversationMessage:
        """A finished answer in the article's conversation; `cost` fills its usage
        as a fully priced call reports it."""
        conversation = self.session.scalar(
            select(Conversation).where(Conversation.article_id == article.id)
        ) or self._add(Conversation(article_id=article.id))
        if usage is None and cost is not None:
            usage = {"calls": 1, "cost_usd": cost, "cost_usd_known": cost, "unpriced_calls": 0}
        return self._add(
            ConversationMessage(
                conversation_id=conversation.id,
                role=MessageRole.ASSISTANT,
                status=status,
                usage=usage or {},
                created_at=finished_at,
                finished_at=finished_at,
            )
        )

    def run(
        self,
        started_at: datetime,
        *,
        cost: float | None = None,
        stats: dict[str, Any] | None = None,
        kind: RunKind = RunKind.DIGEST,
        status: RunStatus = RunStatus.OK,
        dry_run: bool = False,
        error: str | None = None,
        started_by: str | None = None,
    ) -> Run:
        """A finished run; `cost` fills its usage as a fully priced run reports it."""
        if stats is None:
            stats = (
                {}
                if cost is None
                else {
                    "usage": {
                        "calls": 1,
                        "cost_usd": cost,
                        "cost_usd_known": cost,
                        "unpriced_calls": 0,
                    }
                }
            )
        return self._add(
            Run(
                id=uuid.uuid4(),
                kind=kind,
                started_at=started_at,
                finished_at=started_at,
                status=status,
                dry_run=dry_run,
                error=error,
                stats=stats,
                started_by=started_by,
            )
        )
