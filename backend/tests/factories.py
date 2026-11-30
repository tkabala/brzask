"""Factories for test rows: sensible defaults, override what the test is about."""

import itertools
import math
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any, Literal

from sqlalchemy import func, select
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
    Profile,
    ProfileArticle,
    Run,
    RunKind,
    RunStatus,
    Source,
    SourceHealth,
    SourceKind,
    SourceOrigin,
    SourceStatus,
    Subscription,
    SubscriptionStatus,
    User,
    UserRole,
)

TEST_MODEL = "test/embedding"

# Article fields that belong to one profile's view of it (`ProfileArticle`).
READER_FIELDS = frozenset(
    {
        "state",
        "rank",
        "shown_at",
        "opened_at",
        "brief_opened_at",
        "digest_title",
        "summary",
        "why_it_matters",
        "topic",
    }
)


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
        """A user with the profile `main`, as every user has."""
        n = next(self._sequence)
        user = self._add(
            User(
                username=username or f"user-{n}",
                role=role,
                password_hash=password_hash,
                disabled_at=disabled_at,
            )
        )
        self._add(Profile(user_id=user.id, slug="main", name="Main"))
        return user

    def owner(self) -> User:
        """The admin every migrated database starts with."""
        owner = self.session.scalar(select(User).where(User.username == "owner"))
        return owner or self.user("owner")

    def profile(
        self,
        user: User | None = None,
        slug: str | None = None,
        *,
        name: str | None = None,
        **fields: Any,
    ) -> Profile:
        n = next(self._sequence)
        owner = user or self.owner()
        return self._add(
            Profile(user_id=owner.id, slug=slug or f"p{n}", name=name or f"Profile {n}", **fields)
        )

    def default_profile_of(self, user: User) -> Profile:
        """`user`'s `main`."""
        return self.session.scalars(
            select(Profile).where(Profile.user_id == user.id, Profile.slug == "main")
        ).one()

    def default_profile(self) -> Profile:
        """The owner's `main`: the profile pipelines and the API act in by default."""
        owner = self.owner()
        found = self.session.scalar(
            select(Profile).where(Profile.user_id == owner.id, Profile.slug == "main")
        )
        return found or self.profile(owner, "main", name="Main")

    def source(
        self,
        name: str | None = None,
        *,
        status: SourceStatus = SourceStatus.ACTIVE,
        kind: SourceKind = SourceKind.FEED,
        origin: SourceOrigin = SourceOrigin.MANUAL,
        origin_detail: str | None = None,
        note: str | None = None,
        profile: Profile | None = None,
        subscribe: bool = True,
        **fields: Any,
    ) -> Source:
        """A feed of the catalogue, and (unless `subscribe` is False) a subscription of
        `profile` (default: the default profile) with `status`; `dead` makes the feed
        dead and the subscription active."""
        n = next(self._sequence)
        fields.setdefault("url", f"https://source-{n}.example/feed.xml")
        dead = status is SourceStatus.DEAD
        source = self._add(
            Source(
                name=name or f"Source {n}",
                status=SourceHealth.DEAD if dead else SourceHealth.ACTIVE,
                health_note=note if dead else None,
                kind=kind,
                **fields,
            )
        )
        if subscribe:
            subscription = self.subscription(
                profile or self.default_profile(),
                source,
                SubscriptionStatus.ACTIVE if dead else SubscriptionStatus(status.value),
                origin=origin,
                origin_detail=origin_detail,
                note=None if dead else note,
            )
            if "created_at" in fields:  # subscribed when the feed was added
                subscription.created_at = fields["created_at"]
                self.session.flush()
        return source

    def subscription(
        self,
        profile: Profile,
        source: Source,
        status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
        *,
        origin: SourceOrigin = SourceOrigin.MANUAL,
        origin_detail: str | None = None,
        note: str | None = None,
    ) -> Subscription:
        return self._add(
            Subscription(
                profile_id=profile.id,
                source_id=source.id,
                status=status,
                origin=origin,
                origin_detail=origin_detail,
                note=note,
            )
        )

    def interest(
        self,
        topic: str | None = None,
        *,
        keywords: Sequence[str] = (),
        notes: str = "",
        active: bool = True,
        profile: Profile | None = None,
    ) -> Interest:
        n = next(self._sequence)
        return self._add(
            Interest(
                profile_id=(profile or self.default_profile()).id,
                topic=topic or f"Topic {n}",
                keywords=list(keywords),
                notes=notes,
                active=active,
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
        profile: Profile | Literal[False] | None = None,
        **fields: Any,
    ) -> Article:
        """An article; giving `digest_date` makes it shown in that day's digest.

        The article enters the pool of `profile` (default: the owner's `main`;
        False: no profile). Per-reader fields (`state`, `opened_at`, `summary`,
        ...) and `digest_date` go to that row; `reader(article)` reads it.

        `embedding` stores a vector of `embedding_model` (default TEST_MODEL).

        The position defaults to the next free one for that day, `shown_at`
        to `first_seen_at`.
        """
        n = next(self._sequence)
        reader = {key: fields.pop(key) for key in READER_FIELDS & fields.keys()}
        fields.setdefault("link", f"https://news.example/articles/{n}")
        fields.setdefault("title", f"Article {n}")
        seen = first_seen_at or datetime.now(UTC)
        article = self._add(
            Article(source_id=source.id if source else None, first_seen_at=seen, **fields)
        )
        if profile is not False:  # stored articles entered a pool, the owner's by default
            self.reader_row(
                article,
                profile or None,
                digest_date=digest_date,
                digest_position=digest_position,
                **reader,
            )
        if embedding is not None:
            self.embedding(article, embedding, embedding_model or TEST_MODEL)
        return article

    def reader_row(
        self,
        article: Article,
        profile: Profile | None = None,
        *,
        digest_date: date | None = None,
        digest_position: int | None = None,
        **fields: Any,
    ) -> ProfileArticle:
        """`article` in `profile`'s pool (default: the owner's `main`); `digest_date`
        makes it shown in that day's digest, at the next free position."""
        profile = profile or self.default_profile()
        if digest_date is not None:
            fields.setdefault("state", ArticleState.SHOWN)
            fields.setdefault("shown_at", article.first_seen_at)
            if digest_position is None:
                last = self.session.scalar(
                    select(func.max(ProfileArticle.digest_position)).where(
                        ProfileArticle.profile_id == profile.id,
                        ProfileArticle.digest_date == digest_date,
                    )
                )
                digest_position = (last or 0) + 1
        return self._add(
            ProfileArticle(
                profile_id=profile.id,
                article_id=article.id,
                digest_date=digest_date,
                digest_position=digest_position if digest_date is not None else None,
                **fields,
            )
        )

    def reader(self, article: Article, profile: Profile | None = None) -> ProfileArticle:
        """`article`'s row in `profile` (default: the owner's `main`), fresh from the database."""
        profile = profile or self.default_profile()
        self.session.expire_all()
        row = self.session.get(ProfileArticle, (profile.id, article.id))
        if row is None:
            raise LookupError(f"article {article.id} is not in profile {profile.slug}")
        return row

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
        profile: Profile | None = None,
        **fields: Any,
    ) -> DeepDive:
        return self._add(
            DeepDive(
                profile_id=(profile or self.default_profile()).id,
                article_id=article.id,
                focus=focus,
                status=status,
                **fields,
            )
        )

    def answer(
        self,
        article: Article,
        finished_at: datetime,
        *,
        cost: float | None = None,
        usage: dict[str, Any] | None = None,
        status: MessageStatus = MessageStatus.DONE,
        profile: Profile | None = None,
    ) -> ConversationMessage:
        """A finished answer in the article's conversation in `profile`; `cost` fills
        its usage as a fully priced call reports it."""
        profile = profile or self.default_profile()
        conversation = self.session.scalar(
            select(Conversation).where(
                Conversation.article_id == article.id, Conversation.profile_id == profile.id
            )
        ) or self._add(Conversation(profile_id=profile.id, article_id=article.id))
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


def viewed(article: Article, **fields: Any) -> ProfileArticle:
    """`article` as a profile sees it, without the database: `fields` are per-reader
    (`digest_title`, `summary`, `state`, ...)."""
    return ProfileArticle(profile_id=1, article_id=article.id, article=article, **fields)


def subscription_of(
    session: Session, source: Source, profile: Profile | None = None
) -> Subscription:
    """`source`'s subscription in `profile` (default: the default profile)."""
    from brzask.services.profiles import default_profile

    profile_id = (profile or default_profile(session)).id
    found = session.get(Subscription, (profile_id, source.id))
    if found is None:
        raise LookupError(f"no subscription to {source.name} in profile {profile_id}")
    return found
