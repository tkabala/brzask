"""Source review: mute sources that publish without ever being worth reading,
and mark dead the ones whose feed stopped working.

Runs before discovery, so sources muted in the morning free their place the
same day. Fetch health is the catalogue's: a dead feed is dead for every
profile. Muting is each profile's: a feed one reader never opens may be
another's favourite.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from brzask.db.models import RunKind, Source, SourceHealth, Subscription, SubscriptionStatus
from brzask.log import get_logger
from brzask.repositories import SourceRepository, SubscriptionRepository
from brzask.repositories.sources import SourceStats
from brzask.services.profile_runs import for_each_profile, runnable_profiles
from brzask.services.runs import RunContext, require_profile
from brzask.services.sources import change_status, mark_dead

log = get_logger(__name__)

ACTOR = "pipeline:review"

# Articles first seen in this window are counted.
STATS_WINDOW = timedelta(days=30)
# A younger source is never muted: it has not had the chance to show what it publishes.
PROBATION = timedelta(days=21)
# Below this many articles, never reaching the top says little.
MIN_ARTICLES_TO_MUTE = 10
# Starting points, not yet measured: a feed answering 404, 410, 403 or "not a
# feed" for two weeks has moved or ended; any error for a month, the same.
# Rate limits and outages alone never kill a source within the month.
DEAD_AFTER_PERMANENT = timedelta(days=14)
DEAD_AFTER_ANY = timedelta(days=30)


class Decision(StrEnum):
    KEEP = "keep"
    PROBATION = "probation"  # too young to judge
    QUIET = "quiet"  # published nothing; costs nothing, so only reported
    MUTE = "mute"
    DEAD = "dead"


@dataclass(frozen=True, slots=True)
class Verdict:
    decision: Decision
    note: str | None = None  # stored as the note of the muted subscription or dead feed


def health_verdict(source: Source) -> Verdict | None:
    """`dead` when the feed's fetches have failed long enough, else None.

    A feed counts as failing for as long as its failed fetches span, from the
    first one to the last: a single failure before the digest was paused is
    not a month of failures.
    """
    permanent = source.permanent_failing_since
    if permanent is not None and _failed_for(source, permanent) >= DEAD_AFTER_PERMANENT:
        return Verdict(Decision.DEAD, _dead_note(source, permanent))
    failing = source.failing_since
    if failing is not None and _failed_for(source, failing) >= DEAD_AFTER_ANY:
        return Verdict(Decision.DEAD, _dead_note(source, failing))
    return None


def evaluate(
    source: Source, stats: SourceStats | None, now: datetime, *, since: datetime | None = None
) -> Verdict:
    """The decision for one active source, from its fetch health and its stats.

    `since` is when the profile subscribed: the probation runs from then, as a
    reader needs time with a feed before it can be judged (default: when the
    feed entered the catalogue).
    """
    dead = health_verdict(source)
    if dead is not None:
        return dead
    if now - (since or source.created_at) < PROBATION:
        return Verdict(Decision.PROBATION)
    articles = stats.articles if stats else 0
    if articles == 0:
        return Verdict(Decision.QUIET)
    if (
        stats is not None
        and articles >= MIN_ARTICLES_TO_MUTE
        and not stats.ranked
        and not stats.opened
    ):
        days = STATS_WINDOW.days
        return Verdict(
            Decision.MUTE,
            f"muted by the review: {articles} articles in {days} days,"
            " none in the top of the ranking, none opened",
        )
    return Verdict(Decision.KEEP)


def review_sources(context: RunContext) -> None:
    """Mark dead feeds in the catalogue, then review each profile's subscriptions."""
    review_catalogue(context)
    with context.sessions.begin() as session:
        profiles = runnable_profiles(session, RunKind.REVIEW, context.only_profile_id)
        session.expunge_all()
    if profiles:  # the catalogue was reviewed even when no profile reads a working feed
        for_each_profile(context, profiles, review_subscriptions)


def review_catalogue(context: RunContext) -> None:
    """Mark dead the working feeds someone reads whose fetches keep failing."""
    with context.sessions.begin() as session:
        repository = SourceRepository(session)
        alive = repository.find(SourceHealth.ACTIVE)
        read = repository.subscribers([source.id for source in alive])
        dead = [
            (source, verdict)
            for source in alive
            if source.id in read
            for verdict in [health_verdict(source)]
            if verdict is not None
        ]
        if not context.dry_run:
            for source, verdict in dead:
                mark_dead(session, source, actor=ACTOR, note=verdict.note)
        context.stats["dead"] = [{"name": s.name, "note": v.note} for s, v in dead]
    log.info("feeds checked", dead=len(dead))


def review_subscriptions(context: RunContext) -> None:
    """Review the profile's active subscriptions; mute outside a dry run."""
    now = context.started_at
    profile_id = require_profile(context)
    with context.sessions.begin() as session:
        subscriptions = SubscriptionRepository(session, profile_id)
        stats = SourceRepository(session).stats(now - STATS_WINDOW, profile_id=profile_id)
        verdicts: list[tuple[Subscription, Verdict]] = [
            (sub, evaluate(sub.source, stats.get(sub.source_id), now, since=sub.created_at))
            for sub in subscriptions.find()
            if sub.status is SubscriptionStatus.ACTIVE and sub.source.status is SourceHealth.ACTIVE
        ]
        if not context.dry_run:
            for sub, verdict in verdicts:
                if verdict.decision is Decision.MUTE:
                    change_status(
                        session, sub, SubscriptionStatus.MUTED, actor=ACTOR, reason=verdict.note
                    )
        context.stats.update(
            {
                "sources": len(verdicts),
                "decisions": {
                    decision.value: sum(v.decision is decision for _, v in verdicts)
                    for decision in Decision
                },
                "muted": [
                    {"name": s.source.name, "note": v.note}
                    for s, v in verdicts
                    if v.decision is Decision.MUTE
                ],
                "quiet": [s.source.name for s, v in verdicts if v.decision is Decision.QUIET],
            }
        )
    log.info("sources reviewed", **context.stats["decisions"])


def _failed_for(source: Source, since: datetime) -> timedelta:
    return (source.failed_at or since) - since


def _dead_note(source: Source, since: datetime) -> str:
    day = since.date().isoformat()
    return f"marked dead by the review: failing since {day} ({source.fetch_error})"
