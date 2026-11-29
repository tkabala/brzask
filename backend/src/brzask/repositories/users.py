"""Users, looked up by name ignoring case."""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from brzask.db.models import User, UserRole


class UserRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def first_admin(self) -> User | None:
        """The enabled admin created first."""
        query = (
            select(User)
            .where(User.role == UserRole.ADMIN, User.disabled_at.is_(None))
            .order_by(User.id)
            .limit(1)
        )
        return self.session.scalars(query).one_or_none()

    def get_by_name(self, username: str) -> User | None:
        query = select(User).where(func.lower(User.username) == username.lower())
        return self.session.scalars(query).one_or_none()

    def find(self) -> Sequence[User]:
        return self.session.scalars(select(User).order_by(User.id)).all()
