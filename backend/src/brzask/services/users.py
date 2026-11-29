"""Users: who logs in, with which role."""

from sqlalchemy.orm import Session

from brzask.db.models import User
from brzask.repositories import UserRepository
from brzask.services.errors import ServiceError

# The first admin, created by the migration that added users.
OWNER = "owner"


def first_admin(session: Session) -> User:
    """The enabled admin created first: who acts when nobody logs in (AUTH_MODE=none)."""
    admin = UserRepository(session).first_admin()
    if admin is None:
        raise ServiceError("no enabled admin; create one with `brzask users create --admin`")
    return admin
