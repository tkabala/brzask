"""Each profile keeps its own view of a shared article."""

from datetime import UTC, date, datetime

from sqlalchemy.orm import Session

from brzask.db.models import ArticleState
from brzask.repositories import ProfileArticleRepository
from brzask.repositories.articles import DigestEntry
from tests.factories import TEST_MODEL, Factories, unit_vector

NOW = datetime(2026, 11, 30, 7, tzinfo=UTC)
TODAY = date(2026, 11, 30)


def entry(article_id: int, position: int) -> DigestEntry:
    return DigestEntry(
        article_id=article_id,
        position=position,
        title=f"Title {position}",
        summary="Summary",
        why_it_matters="Why",
        topic="Topic",
    )


def test_two_profiles_keep_their_own_state_on_one_article(
    session: Session, make: Factories
) -> None:
    first, second = make.profile(slug="a"), make.profile(slug="b")
    article = make.article(make.source(), first_seen_at=NOW)
    a = ProfileArticleRepository(session, first.id)
    b = ProfileArticleRepository(session, second.id)
    a.ensure_seen([article.id])
    b.ensure_seen([article.id])

    a.mark_shown(TODAY, [entry(article.id, 1)], NOW)
    a.record_open(article.id, NOW)

    assert [row.article_id for row in a.digest(TODAY)] == [article.id]
    assert b.digest(TODAY) == []
    in_b = b.get(article.id)
    assert in_b is not None
    assert (in_b.state, in_b.opened_at) == (ArticleState.SEEN, None)


def test_search_finds_only_articles_of_the_profile(session: Session, make: Factories) -> None:
    mine, theirs = make.profile(slug="mine"), make.profile(slug="theirs")
    source = make.source()
    kept = make.article(source, title="Kernel news", profile=mine, embedding=unit_vector(1, 0))
    make.article(source, title="Kernel gossip", profile=theirs, embedding=unit_vector(1, 0))
    articles = ProfileArticleRepository(session, mine.id)

    assert [row.article_id for row in articles.search_text("kernel", 10)] == [kept.id]
    similar = articles.search_similar(unit_vector(1, 0), TEST_MODEL, 10)
    assert [hit.article.article_id for hit in similar] == [kept.id]


def test_ensure_seen_is_idempotent(session: Session, make: Factories) -> None:
    profile = make.profile()
    article = make.article(make.source())
    articles = ProfileArticleRepository(session, profile.id)
    articles.ensure_seen([article.id])
    articles.mark_shown(TODAY, [entry(article.id, 1)], NOW)

    articles.ensure_seen([article.id])

    row = articles.get(article.id)
    assert row is not None
    assert row.state == ArticleState.SHOWN


def test_digest_positions_are_per_profile(session: Session, make: Factories) -> None:
    first, second = make.profile(slug="a"), make.profile(slug="b")
    one, two = make.article(make.source()), make.article(make.source())
    a = ProfileArticleRepository(session, first.id)
    b = ProfileArticleRepository(session, second.id)
    a.ensure_seen([one.id])
    b.ensure_seen([two.id])

    a.mark_shown(TODAY, [entry(one.id, 1)], NOW)
    b.mark_shown(TODAY, [entry(two.id, 1)], NOW)

    assert a.last_digest_position(TODAY) == 1
    assert b.last_digest_position(TODAY) == 1
