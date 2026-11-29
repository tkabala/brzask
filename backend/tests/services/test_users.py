from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session

from brzask.db.models import UserRole
from brzask.services import users
from brzask.services.errors import ServiceError
from tests.factories import Factories

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def test_first_admin_is_the_oldest_enabled_admin(session: Session, make: Factories) -> None:
    owner = make.owner()
    owner.disabled_at = NOW
    make.user("member", role=UserRole.MEMBER)
    second = make.user("second")
    make.user("third")

    assert users.first_admin(session) == second


def test_first_admin_without_any_is_an_error(session: Session, make: Factories) -> None:
    make.owner().role = UserRole.MEMBER

    with pytest.raises(ServiceError, match="no enabled admin"):
        users.first_admin(session)
