import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from brzask.db.models import (
    ApiToken,
    Change,
    ChangeStatus,
    Interest,
    Profile,
    ProfileArticle,
    TokenScope,
    UserRole,
)
from brzask.services import interests, profiles, proposals, tokens, users
from brzask.services.errors import ConflictError, NotFoundError, ServiceError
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


def test_slugs_are_unique_per_user_and_lower_case(session: Session, make: Factories) -> None:
    owner = make.owner()
    alice = make.user("alice", role=UserRole.MEMBER)

    fun = profiles.create_profile(session, owner, " Fun ", "Fun", actor="cli")
    theirs = profiles.create_profile(session, alice, "fun", "Fun", actor="cli")

    assert (fun.slug, theirs.slug) == ("fun", "fun")
    with pytest.raises(ConflictError, match="fun"):
        profiles.create_profile(session, owner, "FUN", "Again", actor="cli")
    assert [p.slug for p in profiles.list_profiles(session, owner)] == ["main", "fun"]


@pytest.mark.parametrize("slug", ["Main!", "", "-x", "a" * 33, "a b"])
def test_a_bad_slug_is_refused(session: Session, make: Factories, slug: str) -> None:
    with pytest.raises(ServiceError, match="slug"):
        profiles.create_profile(session, make.owner(), slug, "Name", actor="cli")


def test_a_profile_is_found_and_renamed(session: Session, make: Factories) -> None:
    owner = make.owner()
    profiles.create_profile(session, owner, "fun", "Fun", actor="cli")

    renamed = profiles.rename_profile(
        session, owner, "fun", new_slug="play", name="Play time", actor="cli"
    )

    assert (renamed.slug, renamed.name) == ("play", "Play time")
    assert profiles.get_profile(session, owner, "play") is renamed
    with pytest.raises(NotFoundError):
        profiles.get_profile(session, owner, "fun")
    with pytest.raises(ConflictError):
        profiles.rename_profile(session, owner, "play", new_slug="main", name=None, actor="cli")


def test_the_last_profile_cannot_be_deleted(session: Session, make: Factories) -> None:
    alice = make.user("alice", role=UserRole.MEMBER)

    with pytest.raises(ServiceError, match="last profile"):
        profiles.delete_profile(session, alice, "main", actor="cli")


def test_deleting_a_profile_removes_its_reader_state_and_tokens(
    session: Session, make: Factories
) -> None:
    owner = make.owner()
    fun = profiles.create_profile(session, owner, "fun", "Fun", actor="cli")
    article = make.article(profile=fun, opened_at=None)
    make.reader_row(article)  # also in `main`
    make.interest("Games", profile=fun)
    tokens.create_token(session, "ci", TokenScope.READ, user=owner, profile=fun, actor="cli")

    profiles.delete_profile(session, owner, "fun", actor="cli")

    session.expire_all()
    assert session.scalars(select(ProfileArticle.profile_id)).all() == [make.default_profile().id]
    assert session.scalars(select(Interest).where(Interest.topic == "Games")).all() == []
    assert session.scalars(select(ApiToken)).all() == []


def test_deleting_a_profile_rejects_its_pending_proposals(
    session: Session, make: Factories
) -> None:
    owner = make.owner()
    fun = profiles.create_profile(session, owner, "fun", "Fun", actor="cli")
    change = proposals.propose(
        session, lambda: interests.add_interest(session, fun.id, "Games", actor="agent:x")
    )
    assert change is not None

    profiles.delete_profile(session, owner, "fun", actor="cli")

    session.expire_all()
    assert session.get(Change, change.id).status is ChangeStatus.REJECTED  # type: ignore[union-attr]


def test_a_bare_slug_names_a_profile_of_the_first_admin_only(
    session: Session, make: Factories
) -> None:
    owner = make.owner()
    work = make.profile(make.user("second-admin"), "work")

    assert profiles.profile_by_ref(session, "main").user_id == owner.id
    assert profiles.profile_by_ref(session, "second-admin/work").id == work.id
    with pytest.raises(NotFoundError):
        profiles.profile_by_ref(session, "work")
