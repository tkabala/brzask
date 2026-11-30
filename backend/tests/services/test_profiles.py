import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.db.models import Profile, TokenScope, UserRole
from brzask.services import tokens, users
from brzask.services.errors import ServiceError
from brzask.services.profiles import default_profile
from tests.factories import Factories


def test_a_new_user_gets_main(session: Session) -> None:
    alice = users.create_user(
        session, "alice", role=UserRole.MEMBER, password_hash=None, actor="cli"
    )

    profiles = session.scalars(select(Profile).where(Profile.user_id == alice.id)).all()

    assert [(p.slug, p.name) for p in profiles] == [("main", "Main")]


def test_a_token_belongs_to_its_users_first_profile_by_default(
    session: Session, make: Factories
) -> None:
    owner = make.owner()

    token, _ = tokens.create_token(session, "ci", TokenScope.READ, user=owner, actor="cli")

    assert token.profile_id == make.default_profile().id


def test_a_token_for_another_users_profile_is_refused(session: Session, make: Factories) -> None:
    alice = make.user("alice", role=UserRole.MEMBER)

    with pytest.raises(ServiceError, match="profile"):
        tokens.create_token(
            session,
            "ci",
            TokenScope.READ,
            user=alice,
            profile=make.default_profile(),
            actor="cli",
        )


def test_the_default_profile_is_the_first_admins_first(session: Session, make: Factories) -> None:
    owner = make.owner()
    make.profile(owner, "fun", position=1)

    assert default_profile(session).id == make.default_profile().id
