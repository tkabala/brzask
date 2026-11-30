"""Interests: topics, keywords and reader notes."""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from brzask.db.models import Interest


class InterestRepository:
    """The interests of one profile; another profile's are never found."""

    def __init__(self, session: Session, profile_id: int) -> None:
        self.session = session
        self.profile_id = profile_id

    def _mine(self, interest: Interest | None) -> Interest | None:
        return interest if interest is not None and interest.profile_id == self.profile_id else None

    def get(self, interest_id: int) -> Interest | None:
        return self._mine(self.session.get(Interest, interest_id))

    def get_for_update(self, interest_id: int) -> Interest | None:
        """The interest, locked until the transaction ends."""
        return self._mine(self.session.get(Interest, interest_id, with_for_update=True))

    def get_by_topic(self, topic: str) -> Interest | None:
        """Topics are compared ignoring case, as people type them (and unique that way)."""
        query = select(Interest).where(
            Interest.profile_id == self.profile_id,
            func.lower(Interest.topic) == func.lower(topic),
        )
        return self.session.scalars(query).one_or_none()

    def find(self, *, active_only: bool = False) -> Sequence[Interest]:
        """Interests in the order they were added; prompts list them the same way."""
        query = select(Interest).where(Interest.profile_id == self.profile_id).order_by(Interest.id)
        if active_only:
            query = query.where(Interest.active)
        return self.session.scalars(query).all()

    def add(
        self, topic: str, *, keywords: Sequence[str] = (), notes: str = "", active: bool = True
    ) -> Interest:
        interest = Interest(
            profile_id=self.profile_id,
            topic=topic,
            keywords=list(keywords),
            notes=notes,
            active=active,
        )
        self.session.add(interest)
        self.session.flush()
        return interest
