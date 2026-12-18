from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from brzask.clients.feed_finder import FoundFeed
from brzask.clients.feeds import FeedEntry
from brzask.clients.http import AddressNotAllowedError
from brzask.clients.judge import JudgeError, Judgement, ScoreAnswer, Text
from brzask.clients.usage import CallUsage, UsageMeter
from brzask.clients.web_search import SearchResult, WebSearchError
from brzask.config.settings import BudgetSettings
from brzask.db.models import Source, SourceOrigin, SourceStatus, Subscription, SubscriptionStatus
from brzask.repositories import ChangeRepository
from brzask.services import discovery
from brzask.services.discovery import (
    ACTOR,
    RECENT_WINDOW,
    SAMPLE_ITEMS,
    KnownSource,
    Proposal,
    discover_sources,
    duplicate_of,
    judge_feed,
    judge_state,
    known_items,
    name_mismatch,
    run_discovery,
    search_query,
    status_for,
    to_candidate,
    unique_sites,
)
from brzask.services.profile_runs import ProfilesFailedError
from brzask.services.runs import SkipRunError
from tests.factories import Factories, subscription_of
from tests.services.digest.fakes import NOW, context

DAY = timedelta(days=1)


def proposal(url: str, title: str = "", interest: str = "Rust") -> Proposal:
    return Proposal(url, title, "", interest)


def entries(count: int, newest_days_ago: int = 1) -> tuple[FeedEntry, ...]:
    return tuple(
        FeedEntry(
            f"https://x.example/{n}",
            f"Post {n}",
            f"About {n}",
            None,
            NOW - (newest_days_ago + n) * DAY,
        )
        for n in range(count)
    )


def feed(url: str, title: str | None = "A Blog", items: tuple[FeedEntry, ...] = ()) -> FoundFeed:
    return FoundFeed(url, title, url.rsplit("/", 1)[0], items or entries(3))


# --- Pure parts ------------------------------------------------------------------------


def test_search_query_for_an_online_llm_or_a_search_engine() -> None:
    interest = {"topic": "Rust", "keywords": ["cargo"], "notes": "skip: crypto"}

    assert search_query(interest, conversational=False) == "Rust cargo blog"
    request = search_query(interest, conversational=True)
    assert "staying up to date on Rust (cargo)" in request
    assert "crypto" not in request


def test_unique_sites_keep_one_page_per_site_and_skip_followed_sites() -> None:
    proposed = [
        proposal("https://blog.example/post-1"),
        proposal("https://www.blog.example/post-2"),
        proposal("https://followed.example/"),
        proposal("https://www.youtube.com/@first"),
        proposal("https://www.youtube.com/@second/videos"),
        proposal("https://youtube.com/@first"),
        proposal("https://github.com/a/one"),
        proposal("https://github.com/a/two/issues"),
        proposal("not a url"),
    ]

    kept = unique_sites(proposed, {"followed.example", "github.com", "youtube.com"})

    assert [p.url for p in kept] == [
        "https://blog.example/post-1",
        "https://www.youtube.com/@first",
        "https://www.youtube.com/@second/videos",
        "https://github.com/a/one",
        "https://github.com/a/two/issues",
    ]


@pytest.mark.parametrize(
    ("proposed", "title", "expected"),
    [
        ("AI Engineer", "Istanbul street photography", True),
        ("Claude Code Releases", "Release notes from anthropics/claude-code", False),
        ("Simon Willison", "Simon Willison's Weblog", False),
        ("AI", "Turkish photos", False),  # no word long enough to compare
        ("Some Blog", None, False),
    ],
)
def test_name_mismatch(proposed: str, title: str | None, expected: bool) -> None:
    assert name_mismatch(proposed, title) is expected


def test_candidates_sample_the_newest_items_and_count_recent_ones() -> None:
    old = entries(3, newest_days_ago=RECENT_WINDOW.days + 1)
    undated = (FeedEntry("https://x.example/u", "Undated", None, None, None),)
    items = (*old, *entries(SAMPLE_ITEMS + 2), *undated)

    candidate = to_candidate(
        proposal("https://x.example/"), feed("https://x.example/feed", items=items), NOW
    )

    assert len(candidate.sample) == SAMPLE_ITEMS
    assert candidate.sample[0].title == "Post 0"
    assert candidate.recent_count == SAMPLE_ITEMS
    assert candidate.latest == NOW - DAY


def test_inactive_feeds_have_no_recent_items() -> None:
    items = entries(4, newest_days_ago=RECENT_WINDOW.days + 1)

    candidate = to_candidate(
        proposal("https://x.example/"), feed("https://x.example/feed", items=items), NOW
    )

    assert candidate.recent_count == 0


def test_a_feed_that_dates_nothing_has_unknown_activity_and_an_empty_one_none() -> None:
    undated = tuple(
        FeedEntry(f"https://x.example/{n}", f"Post {n}", None, None, None) for n in range(3)
    )
    empty = FoundFeed("https://y.example/feed", "Empty", "https://y.example", ())

    candidate = to_candidate(
        proposal("https://x.example/"), feed("https://x.example/feed", items=undated), NOW
    )

    assert candidate.recent_count is None
    assert to_candidate(proposal("https://y.example/"), empty, NOW).recent_count == 0


@pytest.mark.parametrize(
    ("fit", "substance", "status"),
    [
        (3, 2, SubscriptionStatus.ACTIVE),
        (2, 1.5, SubscriptionStatus.ACTIVE),
        (1.99, 2, SubscriptionStatus.PENDING),
        (3, 1.49, SubscriptionStatus.PENDING),
        (3, 0, SubscriptionStatus.PENDING),  # relevant, but a person decides about the noise
        (1, 0, SubscriptionStatus.PENDING),
        (0.99, 2, SubscriptionStatus.REJECTED),
    ],
)
def test_status_for_scores(fit: float, substance: float, status: SubscriptionStatus) -> None:
    assert status_for(fit, substance) is status


def test_the_judge_reads_what_the_feed_publishes() -> None:
    candidate = to_candidate(
        proposal("https://x.example/", "AI Engineer"),
        feed("https://x.example/feed", "Street photography"),
        NOW,
    )
    interests = [{"topic": "Rust", "keywords": [], "notes": "skip: crypto"}]

    state = judge_state(candidate, interests)

    assert state["reader"] == {"interests": interests}
    assert state["feed"] == {
        "url": "https://x.example/feed",
        "title": "Street photography",
        "proposed_as": "AI Engineer",
        "title_differs_from_proposed_name": True,
        "suggested_because": None,
        "items": 3,
        f"items_in_last_{RECENT_WINDOW.days}_days": 3,
        "latest": "2026-10-17",
        "recent_items": [
            {"title": f"Post {n}", "date": f"2026-10-{17 - n}", "summary": f"About {n}"}
            for n in range(3)
        ],
    }


def test_a_verdict_names_the_scores_and_a_failed_judge_leaves_the_feed_pending() -> None:
    candidate = to_candidate(proposal("https://x.example/"), feed("https://x.example/feed"), NOW)

    verdict = judge_feed(candidate, FakeJudge({"https://x.example/feed": (2.5, 1.75)}), [])
    unjudged = judge_feed(candidate, FakeJudge({}), [])

    assert (verdict.status, verdict.scores, verdict.reason) == (
        SubscriptionStatus.ACTIVE,
        {"interest_fit": 2.5, "substance": 1.75},
        "interest fit 2.5/3, substance 1.75/2",
    )
    assert (unjudged.status, unjudged.scores) == (SubscriptionStatus.PENDING, None)


def linked(*links: str) -> tuple[FeedEntry, ...]:
    return tuple(
        FeedEntry(link, f"Item {n}", "", None, NOW - (n + 1) * DAY) for n, link in enumerate(links)
    )


def test_known_items_by_source() -> None:
    items = known_items(
        [(1, "https://www.a.example/p/"), (1, "https://a.example/q"), (2, "https://b.example/p")]
    )

    assert items == {
        1: KnownSource({"a.example/p", "a.example/q"}, {"a.example/p", "a.example/q"}),
        2: KnownSource({"b.example/p"}, {"b.example/p"}),
    }


def test_a_known_sources_newest_items_are_its_first_ones() -> None:
    links = [(1, f"https://a.example/{n}") for n in range(SAMPLE_ITEMS + 5)]

    [source] = known_items(links).values()

    assert len(source.items) == SAMPLE_ITEMS + 5
    assert source.newest == {f"a.example/{n}" for n in range(SAMPLE_ITEMS)}


def test_a_feed_made_of_a_known_sources_items_is_a_duplicate() -> None:
    # the same blog under another feed URL: 7 of 10 items both ways, as measured
    known = known_items([(48, f"https://www.latent.space/p/{n}") for n in range(20)])
    links = [f"https://latent.space/p/{n}/" for n in range(7)]
    links += [f"https://latent.space/p/new-{n}" for n in range(3)]
    copy = to_candidate(
        proposal("https://latent.space"), feed("https://l/f", items=linked(*links)), NOW
    )

    assert duplicate_of(copy, known) == 48


def test_a_mirror_of_release_notes_is_a_duplicate_of_the_original() -> None:
    known = known_items(
        [(1, f"https://github.com/anthropics/claude-code/releases/tag/v2.1.{n}") for n in range(9)]
    )
    mirror = linked(
        *(f"https://github.com/someone/claude-code-update/releases/tag/2.1.{n}" for n in range(5))
    )

    candidate = to_candidate(
        proposal("https://github.com/someone/claude-code-update"),
        feed("https://m/f", items=mirror),
        NOW,
    )

    assert duplicate_of(candidate, known) == 1


@pytest.mark.parametrize(
    ("shared", "sampled", "expected"),
    [
        (2, 2, None),  # fewer than DUPLICATE_MIN_ITEMS, however small the sample
        (3, 10, None),  # under a third of the sample
        (4, 10, 7),
        (3, 9, 7),
    ],
)
def test_a_duplicate_needs_enough_shared_items(
    shared: int, sampled: int, expected: int | None
) -> None:
    known = known_items([(7, f"https://k.example/{n}") for n in range(shared)])
    links = [f"https://k.example/{n}" for n in range(shared)]
    links += [f"https://own.example/{n}" for n in range(sampled - shared)]
    candidate = to_candidate(
        proposal("https://own.example"), feed("https://own.example/f", items=linked(*links)), NOW
    )

    assert duplicate_of(candidate, known) == expected


def test_a_blog_is_not_a_copy_of_an_aggregator_linking_to_it() -> None:
    # The aggregator's newest items are mostly other sites' posts: it carries
    # the blog's posts, the blog carries little of it.
    aggregator = [(5, f"https://site{n}.example/post") for n in range(10)]
    aggregator += [(5, f"https://blog.example/{n}") for n in range(6)]
    blog = linked(*(f"https://blog.example/{n}" for n in range(8)))
    candidate = to_candidate(
        proposal("https://blog.example"), feed("https://blog.example/f", items=blog), NOW
    )

    assert duplicate_of(candidate, known_items(aggregator)) is None


def test_the_source_sharing_most_items_is_named() -> None:
    known = known_items(
        [(1, f"https://k.example/{n}") for n in range(4)]
        + [(2, f"https://k.example/{n}") for n in range(6)]
    )
    candidate = to_candidate(
        proposal("https://k.example"),
        feed("https://k2.example/f", items=linked(*(f"https://k.example/{n}" for n in range(8)))),
        NOW,
    )

    assert duplicate_of(candidate, known) == 2


# --- The pipeline --------------------------------------------------------------------------


class FakeSearch:
    name = "llm-online"

    def __init__(self, results: dict[str, list[SearchResult] | Exception]) -> None:
        self.results = results  # by a word of the query
        self.queries: list[str] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def search(
        self, query: str, *, limit: int = 10, meter: UsageMeter | None = None
    ) -> list[SearchResult]:
        self.queries.append(query)
        for word, results in self.results.items():
            if word in query:
                if isinstance(results, Exception):
                    raise results
                return results
        return []


class FakeFinder:
    def __init__(self, feeds: dict[str, FoundFeed]) -> None:
        self.feeds = feeds
        self.parents: dict[str, FoundFeed] = {}  # a fork's feed URL -> its parent's feed

    def find(self, url: str) -> FoundFeed | None:
        return self.feeds.get(url)

    def upstream(self, found: FoundFeed) -> FoundFeed:
        return self.parents.get(found.url, found)


class FakeJudge:
    """Scores feeds by URL as (interest fit, substance); unlisted feeds fail."""

    model = "test/judge"

    def __init__(self, scores: dict[str, tuple[float, float]]) -> None:
        self.scores = scores
        self.states: list[Any] = []

    def ask(
        self,
        state: Text,
        questions: Any,
        *,
        purpose: str,
        meter: UsageMeter | None = None,
    ) -> Judgement:
        assert isinstance(state, dict)
        self.states.append(state)
        url = state["feed"]["url"]
        if url not in self.scores:
            raise JudgeError(f"{purpose}: no answer for {url}")
        values = dict(zip(questions, self.scores[url], strict=True))
        answers = {name: ScoreAnswer(value, (1.0,), 1.0) for name, value in values.items()}
        return Judgement(answers, CallUsage(self.model, purpose, 1, 0, None, 1))

    def close(self) -> None:
        pass


def result(url: str, title: str = "") -> SearchResult:
    return SearchResult(url, title, "Found by search")


def setup(make: Factories) -> tuple[FakeSearch, FakeFinder]:
    make.interest("Rust", keywords=["cargo"])
    make.interest("Postgres")
    make.interest("Knitting", active=False)
    make.source(url="https://known.example/feed", site_url="https://known.example")
    make.source(url="https://rejected.example/feed", status=SourceStatus.REJECTED)
    search = FakeSearch(
        {
            "Rust": [
                result("https://great.example/", "Great Rust"),
                result("https://meh.example/", "Meh"),
                result("https://spam.example/", "Spam"),
                result("https://known.example/post"),  # a followed site
                result("https://stale.example/", "Stale"),
                result("https://nofeed.example/"),
            ],
            "Postgres": [
                result("https://great.example/other-post"),  # same site, other interest
                result("https://mirror.example/"),  # the rejected source's feed, in another case
                result("https://unjudged.example/", "Unjudged"),
            ],
        }
    )
    finder = FakeFinder(
        {
            "https://great.example/": feed("https://great.example/feed", "Great Rust"),
            "https://meh.example/": feed("https://meh.example/feed", "Meh"),
            "https://spam.example/": feed("https://spam.example/feed", "Spam"),
            "https://stale.example/": feed(
                "https://stale.example/feed", "Stale", entries(2, newest_days_ago=90)
            ),
            "https://mirror.example/": feed("HTTPS://Rejected.example/feed", "Mirror"),
            "https://unjudged.example/": feed("https://unjudged.example/feed", "Unjudged"),
        }
    )
    return search, finder


SCORES = {
    "https://great.example/feed": (2.5, 2.0),
    "https://meh.example/feed": (1.5, 1.0),
    "https://spam.example/feed": (0.2, 0.1),
}


def stored(session: Session, url: str) -> Source:
    return session.scalars(select(Source).where(Source.url == url)).one()


def test_discovery_stores_each_verdict(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    search, finder = setup(make)
    judge = FakeJudge(SCORES)
    run = context(sessions)

    discover_sources(run, search, finder, judge)

    assert len(search.queries) == 2
    great = stored(session, "https://great.example/feed")
    great_sub = subscription_of(session, great)
    assert (great_sub.view_status, great_sub.origin, great_sub.origin_detail) == (
        SourceStatus.ACTIVE,
        SourceOrigin.DISCOVERY,
        "llm-online: Rust",
    )
    assert (
        subscription_of(session, great).note == "discovery judge: interest fit 2.5/3, substance 2/2"
    )
    assert (
        subscription_of(session, stored(session, "https://meh.example/feed")).view_status
        is SourceStatus.PENDING
    )
    assert (
        subscription_of(session, stored(session, "https://spam.example/feed")).view_status
        is SourceStatus.REJECTED
    )
    unjudged = stored(session, "https://unjudged.example/feed")
    assert subscription_of(session, unjudged).view_status is SourceStatus.PENDING
    assert (
        subscription_of(session, unjudged).note
        == "discovery judge: no usable verdict from the judge"
    )
    assert session.scalars(select(Source).where(Source.url.like("%stale%"))).all() == []
    assert "Knitting" not in search.queries[0] + search.queries[1]
    assert run.stats["proposed"] == 7
    assert run.stats["resolved"] == 5
    assert run.stats["inactive"] == ["https://stale.example/feed"]
    assert [entry["url"] for entry in run.stats["active"]] == ["https://great.example/feed"]
    assert run.stats["failed_searches"] == []
    assert {"search", "resolve", "judge"} <= run.timings.keys()


def test_copies_of_known_sources_are_rejected_without_the_judge(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    search, finder = setup(make)
    blog = make.source(name="Known Blog", url="https://blog.example/feed")
    for n in range(5):
        make.article(blog, link=f"https://blog.example/{n}", first_seen_at=NOW - n * DAY)
    rust = search.results["Rust"]
    assert isinstance(rust, list)
    rust += [
        result("https://alias.example/", "Known Blog again"),
        result("https://github.com/someone/fork", "A fork"),
    ]
    alias_items = linked(*(f"https://www.blog.example/{n}/" for n in range(5)))
    finder.feeds["https://alias.example/"] = feed(
        "https://alias.example/feed", "Alias", alias_items
    )
    finder.feeds["https://github.com/someone/fork"] = feed(
        "https://github.com/someone/fork/releases.atom"
    )
    # the fork's parent is a source already, so nothing of it is stored
    finder.parents["https://github.com/someone/fork/releases.atom"] = feed(
        "https://known.example/feed"
    )
    judge = FakeJudge(SCORES)
    run = context(sessions)

    discover_sources(run, search, finder, judge)

    alias = stored(session, "https://alias.example/feed")
    assert subscription_of(session, alias).view_status is SourceStatus.REJECTED
    assert (
        subscription_of(session, alias).note
        == f"discovery: same items as source {blog.id} (Known Blog)"
    )
    assert "https://alias.example/feed" not in [state["feed"]["url"] for state in judge.states]
    assert session.scalars(select(Source).where(Source.url.like("%someone%"))).all() == []
    assert run.stats["duplicates"] == [
        {
            "url": "https://alias.example/feed",
            "reason": f"same items as source {blog.id} (Known Blog)",
        }
    ]
    assert run.stats["rejected"] == [
        {"url": "https://spam.example/feed", "scores": {"interest_fit": 0.2, "substance": 0.1}}
    ]


def test_a_failed_search_skips_only_its_interest(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    search, finder = setup(make)
    search.results["Postgres"] = WebSearchError("down")

    run = context(sessions)
    discover_sources(run, search, finder, FakeJudge(SCORES))

    assert run.stats["failed_searches"] == ["Postgres"]
    assert (
        subscription_of(session, stored(session, "https://great.example/feed")).view_status
        is SourceStatus.ACTIVE
    )


def test_a_judge_that_answers_nothing_fails_the_run_and_stores_nothing(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    search, finder = setup(make)

    with pytest.raises(JudgeError, match="no verdict"):
        discover_sources(context(sessions), search, finder, FakeJudge({}))

    assert (
        session.scalars(
            select(Subscription).where(Subscription.origin == SourceOrigin.DISCOVERY)
        ).all()
        == []
    )


def test_a_dry_run_judges_but_stores_nothing(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    search, finder = setup(make)
    judge = FakeJudge(SCORES)
    run = context(sessions, dry_run=True)

    discover_sources(run, search, finder, judge)

    assert judge.states
    assert [entry["url"] for entry in run.stats["active"]] == ["https://great.example/feed"]
    assert (
        session.scalars(
            select(Subscription).where(Subscription.origin == SourceOrigin.DISCOVERY)
        ).all()
        == []
    )


def test_without_a_web_search_or_interests_discovery_is_skipped(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    with pytest.raises(SkipRunError, match="WEB_SEARCH"):
        discover_sources(context(sessions), None, FakeFinder({}), FakeJudge({}))
    with pytest.raises(SkipRunError, match="no active interests"):
        discover_sources(context(sessions), FakeSearch({}), FakeFinder({}), FakeJudge({}))


def test_changes_are_recorded_as_the_discovery_pipeline(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    search, finder = setup(make)
    discover_sources(context(sessions), search, finder, FakeJudge(SCORES))

    actions = {
        (c.actor, c.action) for c in ChangeRepository(session).find(limit=20) if c.actor == ACTOR
    }
    assert actions == {(ACTOR, "source.add"), (ACTOR, "source.propose"), (ACTOR, "source.reject")}


def test_run_discovery_closes_the_web_search_when_the_run_fails(
    sessions: sessionmaker[Session], make: Factories, monkeypatch: pytest.MonkeyPatch
) -> None:
    make.interest("Rust")
    search = FakeSearch({})
    monkeypatch.setattr(discovery, "build_web_search", lambda settings: search)

    def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("judge down")

    monkeypatch.setattr(discovery, "discover_sources", fail)

    with pytest.raises(ProfilesFailedError, match="owner/main: RuntimeError: judge down"):
        run_discovery(context(sessions))

    assert search.closed


def test_over_budget_discovery_is_skipped_without_searching(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    make.interest("Rust")
    make.run(NOW - timedelta(hours=1), cost=0.05)
    search = FakeSearch({})
    run = context(sessions)

    with pytest.raises(SkipRunError, match=r"^daily LLM budget \$0\.01 reached"):
        discover_sources(
            run,
            search,
            FakeFinder({}),
            FakeJudge({}),
            budget=BudgetSettings(daily_usd=Decimal("0.01")),
        )

    assert search.queries == []
    assert run.stats["budget"]["over"] is True
    assert run.stats["budget"]["skipped"] == ["discovery"]


def test_under_budget_discovery_runs_and_records_the_budget(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    search, finder = setup(make)
    run = context(sessions, dry_run=True)

    discover_sources(
        run, search, finder, FakeJudge(SCORES), budget=BudgetSettings(daily_usd=Decimal("1"))
    )

    assert len(search.queries) == 2
    assert run.stats["budget"]["over"] is False
    assert run.stats["budget"]["skipped"] == []


def test_run_discovery_passes_the_spending_limits_and_time_zone(
    sessions: sessionmaker[Session], make: Factories, monkeypatch: pytest.MonkeyPatch
) -> None:
    make.interest("Rust")
    monkeypatch.setenv("LLM_BUDGET_MONTHLY_USD", "2")
    monkeypatch.setenv("TZ", "Europe/Warsaw")
    monkeypatch.setattr(discovery, "build_web_search", lambda settings: FakeSearch({}))
    seen: dict[str, Any] = {}
    monkeypatch.setattr(discovery, "discover_sources", lambda *args, **kwargs: seen.update(kwargs))

    run_discovery(context(sessions))

    assert seen["budget"].monthly_usd == Decimal("2")
    assert str(seen["timezone"]) == "Europe/Warsaw"


def test_a_refused_address_resolves_to_no_feed() -> None:
    class Refusing(FakeFinder):
        def find(self, url: str) -> FoundFeed | None:
            raise AddressNotAllowedError(
                "address 10.0.0.5 is not public (ALLOWED_PRIVATE_NETWORKS)"
            )

    assert discovery._resolve(Refusing({}), "http://10.0.0.5/feed") is None


def test_only_a_working_feed_another_profile_reads_skips_the_judge(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    search, finder = setup(make)
    anna = make.default_profile_of(make.user("anna"))
    read = make.source(url="https://read.example/feed", profile=anna)
    unread = make.source(
        url="https://unread.example/feed", profile=anna, status=SourceStatus.REJECTED
    )
    for n in range(5):  # the unread feed's own items are no copy of it
        make.article(unread, link=f"https://unread.example/{n}", first_seen_at=NOW - n * DAY)
    dead = make.source(url="https://dead.example/feed", profile=anna, status=SourceStatus.DEAD)
    rust = search.results["Rust"]
    assert isinstance(rust, list)
    rust += [result(f"https://{name}.example/", name) for name in ("read", "unread", "dead")]
    finder.feeds["https://read.example/"] = feed("https://read.example/feed")
    finder.feeds["https://unread.example/"] = feed(
        "https://unread.example/feed",
        items=linked(*(f"https://unread.example/{n}" for n in range(5))),
    )
    finder.feeds["https://dead.example/"] = feed("https://dead.example/feed")
    judge = FakeJudge(
        SCORES
        | {"https://unread.example/feed": (2.5, 2.0), "https://dead.example/feed": (2.5, 2.0)}
    )
    run = context(sessions)

    discover_sources(run, search, finder, judge)

    session.expire_all()
    assert run.stats["from_catalogue"] == ["https://read.example/feed"]
    assert subscription_of(session, read).status is SubscriptionStatus.PENDING
    judged = [state["feed"]["url"] for state in judge.states]
    assert {"https://unread.example/feed", "https://dead.example/feed"} <= set(judged)
    assert subscription_of(session, unread).view_status is SourceStatus.ACTIVE
    # Judged worth reading: the dead feed is fetched again.
    assert subscription_of(session, dead).view_status is SourceStatus.ACTIVE


def test_a_copy_of_a_feed_only_another_profile_reads_proposes_that_feed(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    search, finder = setup(make)
    anna = make.default_profile_of(make.user("anna"))
    blog = make.source(name="Anna's Blog", url="https://blog.example/feed", profile=anna)
    for n in range(5):
        make.article(blog, link=f"https://blog.example/{n}", first_seen_at=NOW - n * DAY)
    rust = search.results["Rust"]
    assert isinstance(rust, list)
    rust.append(result("https://alias.example/", "Anna's Blog again"))
    finder.feeds["https://alias.example/"] = feed(
        "https://alias.example/feed",
        "Alias",
        linked(*(f"https://www.blog.example/{n}/" for n in range(5))),
    )
    judge = FakeJudge(SCORES)
    run = context(sessions)

    discover_sources(run, search, finder, judge)

    session.expire_all()
    assert subscription_of(session, blog).status is SubscriptionStatus.PENDING
    assert run.stats["from_catalogue"] == ["https://blog.example/feed"]
    assert run.stats["duplicates"] == []
    assert session.scalars(select(Source).where(Source.url.like("%alias%"))).all() == []
