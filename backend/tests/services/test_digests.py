from datetime import UTC, date, datetime

from sqlalchemy.orm import Session

from brzask.services.digests import explain_ranking, recent_digests
from brzask.services.profiles import default_profile
from tests.factories import Factories


def test_recent_digests_newest_day_first(session: Session, make: Factories) -> None:
    for day in (date(2026, 11, 1), date(2026, 11, 3), date(2026, 11, 2)):
        make.article(digest_date=day)
        make.article(digest_date=day)
    make.article()  # never shown
    session.flush()

    result = recent_digests(session, default_profile(session).id, 2)

    assert [d.day for d in result] == [date(2026, 11, 3), date(2026, 11, 2)]
    assert [a.digest_position for a in result[0].articles] == [1, 2]
    assert all(a.digest_date == date(2026, 11, 3) for a in result[0].articles)


def test_recent_digests_without_any(session: Session) -> None:
    assert recent_digests(session, default_profile(session).id, 7) == []


def test_a_pick_is_explained_from_its_profiles_stats(session: Session, make: Factories) -> None:
    started = datetime(2026, 11, 10, 6, tzinfo=UTC)
    article = make.article(digest_date=date(2026, 11, 10), shown_at=started)
    make.run(
        started,
        stats={
            "date": "2026-11-10",
            "profiles": {
                "owner/main": {
                    "pool": {"candidates": 120},
                    "ranking": {"ranked": 40, "top": 20, "method": "llm"},
                    "deduplication": {"survivors": 15, "same_day_method": "threshold"},
                },
                "anna/main": {"pool": {"candidates": 3}},
            },
        },
    )

    explained = explain_ranking(session, default_profile(session).id, article.id)

    assert (explained.pool, explained.ranked, explained.top) == (120, 40, 20)
    assert (explained.ranking_method, explained.deduplicated_to) == ("llm", 15)
    assert explained.deduplication_method == "threshold"


def test_a_pick_is_explained_after_its_profile_was_renamed(
    session: Session, make: Factories
) -> None:
    started = datetime(2026, 11, 10, 6, tzinfo=UTC)
    article = make.article(digest_date=date(2026, 11, 10), shown_at=started)
    main = default_profile(session)
    make.run(
        started,
        stats={
            "date": "2026-11-10",
            "profiles": {
                "owner/before": {"profile_id": main.id, "pool": {"candidates": 120}},
                # Another profile has the name now: its entry is not this one's.
                "owner/main": {"profile_id": main.id + 1000, "pool": {"candidates": 3}},
            },
        },
    )

    assert explain_ranking(session, main.id, article.id).pool == 120
