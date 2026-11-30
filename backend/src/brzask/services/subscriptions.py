"""Subscriptions between profiles: giving a new reader the feeds another one reads."""

from sqlalchemy.orm import Session

from brzask.db.models import ChangeStatus, Profile, SourceOrigin, SubscriptionStatus
from brzask.repositories import ChangeRepository, SubscriptionRepository


def copy_subscriptions(
    session: Session,
    origin: Profile,
    target: Profile,
    *,
    statuses: tuple[SubscriptionStatus, ...] = (SubscriptionStatus.ACTIVE,),
    actor: str,
) -> int:
    """Subscribe `target` to the feeds `origin` has with one of `statuses`, as added by
    hand; feeds `target` already has, in any status, are left alone. Returns how many
    were added."""
    mine = SubscriptionRepository(session, target.id)
    added = 0
    for subscription in SubscriptionRepository(session, origin.id).find():
        if subscription.status not in statuses:
            continue
        copied = mine.add(subscription.source_id, subscription.status, SourceOrigin.MANUAL)
        if copied is None:
            continue
        added += 1
        source = subscription.source
        ChangeRepository(session).record(
            actor=actor,
            action="source.add",
            entity_type="source",
            entity_id=str(source.id),
            status=ChangeStatus.APPLIED,
            after={"name": source.name, "url": source.url, "status": copied.status.value},
            reason=f"copied from {origin.user.username}/{origin.slug}",
            profile_id=target.id,
        )
    return added
