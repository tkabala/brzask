import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from brzask.db.models import RunKind, SourceHealth, SourceStatus, Subscription, SubscriptionStatus
from brzask.repositories import ChangeRepository, SourceRepository
from brzask.services.review import review_sources
from brzask.services.rollback import rollback_change
from brzask.services.runs import RunContext
from brzask.services.sources import add_source, enable_source, mute_source
from brzask.services.subscriptions import copy_subscriptions
from tests.factories import Factories, subscription_of

NOW = datetime(2026, 11, 30, 7, tzinfo=UTC)
URL = "https://shared.example/feed"


def test_a_known_feed_subscribes_instead_of_conflicting(session: Session, make: Factories) -> None:
    source = make.source("Shared", url=URL)
    anna = make.default_profile_of(make.user("anna"))

    subscription = add_source(session, anna.id, URL, actor="user:anna")

    assert subscription.source is source
    assert subscription_of(session, source, anna).view_status is SourceStatus.ACTIVE
    assert len(SourceRepository(session).find()) == 1
    [change] = ChangeRepository(session).find(limit=1)
    assert (change.entity_type, change.entity_id, change.profile_id) == (
        "source",
        str(source.id),
        anna.id,
    )


def test_enabling_a_dead_sources_subscription_revives_the_catalogue(
    session: Session, make: Factories
) -> None:
    main = make.default_profile()
    anna = make.default_profile_of(make.user("anna"))
    source = make.source("Gone", status=SourceStatus.DEAD, note="404", fetch_failures=9)
    make.subscription(anna, source, SubscriptionStatus.MUTED)

    assert enable_source(session, anna.id, "Gone", actor="user:anna")

    assert source.status is SourceHealth.ACTIVE
    assert source.fetch_failures == 0
    assert subscription_of(session, source, anna).view_status is SourceStatus.ACTIVE
    assert subscription_of(session, source, main).status is SubscriptionStatus.ACTIVE


def test_review_mutes_per_profile_and_marks_dead_once(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    main = make.default_profile()
    anna = make.default_profile_of(make.user("anna"))
    old = NOW - timedelta(days=60)
    noisy = make.source("Noisy", created_at=old)
    make.subscription(anna, noisy)
    for n in range(12):
        make.article(
            noisy, link=f"https://noisy.example/{n}", first_seen_at=NOW - timedelta(days=2)
        )
    # Anna opened one of them; the owner never did.
    make.article(
        noisy,
        link="https://noisy.example/read",
        first_seen_at=NOW - timedelta(days=2),
        profile=anna,
        opened_at=NOW - timedelta(days=1),
    )
    broken = make.source(
        "Broken",
        created_at=old,
        failing_since=NOW - timedelta(days=40),
        failed_at=NOW - timedelta(days=1),
    )
    make.subscription(anna, broken)
    for subscription in session.scalars(select(Subscription)):
        subscription.created_at = old  # past the probation in both profiles
    session.commit()

    for profile in (main, anna):
        context = RunContext(
            run_id=uuid.uuid4(),
            kind=RunKind.REVIEW,
            started_at=NOW,
            sessions=sessions,
            profile_id=profile.id,
        )
        review_sources(context)
    session.expire_all()

    assert subscription_of(session, noisy, main).view_status is SourceStatus.MUTED
    assert subscription_of(session, noisy, anna).view_status is SourceStatus.ACTIVE
    assert broken.status is SourceHealth.DEAD
    dead = [c for c in ChangeRepository(session).find(limit=20) if c.action == "source.dead"]
    assert len(dead) == 1


def test_rollback_of_a_subscription_mute(session: Session, make: Factories) -> None:
    anna = make.default_profile_of(make.user("anna"))
    source = make.source("Blog")
    make.subscription(anna, source)
    mute_source(session, anna.id, "Blog", actor="user:anna", reason="quiet")
    [change] = ChangeRepository(session).find(limit=1)

    rollback_change(session, change.id, NOW, actor="user:anna")

    assert subscription_of(session, source, anna).status is SubscriptionStatus.ACTIVE


def test_subscriptions_copy_skips_existing(session: Session, make: Factories) -> None:
    main = make.default_profile()
    anna = make.default_profile_of(make.user("anna"))
    a, b = make.source("A"), make.source("B")
    make.source("Muted", status=SourceStatus.MUTED)
    make.subscription(anna, b, SubscriptionStatus.REJECTED)

    assert copy_subscriptions(session, main, anna, actor="cli") == 1

    assert subscription_of(session, a, anna).status is SubscriptionStatus.ACTIVE
    assert subscription_of(session, b, anna).status is SubscriptionStatus.REJECTED
