"""What the instance holds and what ran last."""

from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy.orm import Session

from brzask.db.models import PIPELINE_KINDS, Run, RunKind, SourceStatus
from brzask.repositories import (
    EmbeddingRepository,
    ProfileArticleRepository,
    RunRepository,
    SubscriptionRepository,
)
from brzask.repositories.articles import ArticleCounts
from brzask.services.embeddings import active_model
from brzask.services.pause import paused_until
from brzask.services.profiles import default_profile


@dataclass(frozen=True, slots=True)
class Status:
    articles: ArticleCounts
    sources: dict[SourceStatus, int]  # every status, zero included
    last_digest: date | None
    paused_until: datetime | None
    last_runs: dict[RunKind, Run | None]  # every pipeline, None when it never ran
    embedding_model: str  # the active one
    embeddings: dict[str, int]  # stored vectors by model


def get_status(session: Session, now: datetime, configured_model: str) -> Status:
    """`configured_model` is EMBEDDING_MODEL, active until `reembed` switches."""
    profile_id = default_profile(session).id
    counts = SubscriptionRepository(session, profile_id).count_by_status()
    runs = RunRepository(session)
    articles = ProfileArticleRepository(session, profile_id)
    return Status(
        articles=articles.counts(),
        sources={status: counts.get(status, 0) for status in SourceStatus},
        last_digest=articles.latest_digest_date(),
        paused_until=paused_until(session, now),
        last_runs={kind: runs.latest(kind) for kind in PIPELINE_KINDS},
        embedding_model=active_model(session, configured_model),
        embeddings=EmbeddingRepository(session).counts_by_model(),
    )
