"""What each profile does with the feeds of the catalogue."""

from collections.abc import Collection, Sequence

from sqlalchemy import ColumnElement, and_, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from brzask.db.models import (
    Source,
    SourceHealth,
    SourceOrigin,
    SourceStatus,
    Subscription,
    SubscriptionStatus,
)


def view_filter(statuses: Collection[SourceStatus]) -> ColumnElement[bool]:
    """Subscriptions whose status, as a profile sees it, is one of `statuses`."""
    conditions: list[ColumnElement[bool]] = []
    if SourceStatus.DEAD in statuses:
        conditions.append(Source.status == SourceHealth.DEAD)
    own = [SubscriptionStatus(s.value) for s in statuses if s is not SourceStatus.DEAD]
    if own:
        conditions.append(and_(Source.status == SourceHealth.ACTIVE, Subscription.status.in_(own)))
    return or_(*conditions)


class SubscriptionRepository:
    def __init__(self, session: Session, profile_id: int) -> None:
        self.session = session
        self.profile_id = profile_id

    def get(self, source_id: int) -> Subscription | None:
        return self.session.get(Subscription, (self.profile_id, source_id))

    def get_for_update(self, source_id: int) -> Subscription | None:
        """The subscription, locked until the transaction ends."""
        return self.session.get(Subscription, (self.profile_id, source_id), with_for_update=True)

    def find(self, *statuses: SourceStatus) -> Sequence[Subscription]:
        """The profile's subscriptions by source name, or those with one of `statuses`."""
        query = (
            select(Subscription)
            .join(Subscription.source)
            .where(Subscription.profile_id == self.profile_id)
            .order_by(Source.name)
        )
        if statuses:
            query = query.where(view_filter(statuses))
        return self.session.scalars(query).all()

    def page(
        self,
        limit: int,
        statuses: Collection[SourceStatus] = (),
        after: tuple[str, int] | None = None,
    ) -> Sequence[Subscription]:
        """Up to `limit` subscriptions by source name, after the (name, id) key `after`."""
        query = (
            select(Subscription)
            .join(Subscription.source)
            .where(Subscription.profile_id == self.profile_id)
            .order_by(Source.name, Source.id)
            .limit(limit)
        )
        if statuses:
            query = query.where(view_filter(statuses))
        if after is not None:
            query = query.where(tuple_(Source.name, Source.id) > tuple_(*after))
        return self.session.scalars(query).all()

    def statuses(self, source_ids: Collection[int]) -> dict[int, SubscriptionStatus]:
        """The profile's own status for each of `source_ids` it has a subscription to."""
        if not source_ids:
            return {}
        query = select(Subscription.source_id, Subscription.status).where(
            Subscription.profile_id == self.profile_id, Subscription.source_id.in_(source_ids)
        )
        return {source_id: status for source_id, status in self.session.execute(query)}

    def count_by_status(self) -> dict[SourceStatus, int]:
        """Subscriptions per status as the profile sees them (a dead feed counts as dead)."""
        dead = Source.status == SourceHealth.DEAD
        query = (
            select(dead, Subscription.status, func.count())
            .join(Subscription.source)
            .where(Subscription.profile_id == self.profile_id)
            .group_by(dead, Subscription.status)
        )
        counts: dict[SourceStatus, int] = {}
        for is_dead, status, count in self.session.execute(query):
            key = SourceStatus.DEAD if is_dead else SourceStatus(status.value)
            counts[key] = counts.get(key, 0) + count
        return counts

    def add(
        self,
        source_id: int,
        status: SubscriptionStatus,
        origin: SourceOrigin,
        *,
        origin_detail: str | None = None,
        note: str | None = None,
    ) -> Subscription | None:
        """Subscribe; None when the profile already has a subscription, whatever its status.

        A rejected subscription keeps its row, so a feed is never proposed to
        the same profile twice.
        """
        statement = (
            insert(Subscription)
            .values(
                profile_id=self.profile_id,
                source_id=source_id,
                status=status,
                origin=origin,
                origin_detail=origin_detail,
                note=note,
            )
            .on_conflict_do_nothing()
            .returning(Subscription.source_id)
        )
        if self.session.scalars(statement).one_or_none() is None:
            return None
        return self.get(source_id)

    def set_status(
        self, subscription: Subscription, status: SubscriptionStatus, note: str | None = None
    ) -> None:
        subscription.status = status
        subscription.note = note
        self.session.flush()


def subscribed_profiles(session: Session, source_id: int) -> list[int]:
    """Profiles with an active subscription to the source."""
    query = select(Subscription.profile_id).where(
        Subscription.source_id == source_id, Subscription.status == SubscriptionStatus.ACTIVE
    )
    return list(session.scalars(query))
