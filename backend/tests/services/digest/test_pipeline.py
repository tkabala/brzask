"""The digest pipeline end to end, on Postgres, with fake clients."""

import re
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from brzask import prompts
from brzask.clients.feeds import FeedEntry, FeedResult, FetchStatus
from brzask.clients.llm import Completion
from brzask.clients.usage import CallUsage, UsageMeter
from brzask.config.settings import BudgetSettings
from brzask.db.models import (
    Article,
    ArticleBrief,
    ArticleContent,
    ArticleState,
    ContentKind,
    Profile,
    ProfileArticle,
    RunKind,
    RunStatus,
    Source,
)
from brzask.repositories import EmbeddingRepository, ProfileArticleRepository
from brzask.services import briefs
from brzask.services.digest import pipeline
from brzask.services.digest.dedup import Deduplicated, Drop
from brzask.services.digest.pipeline import DigestClients, build_digest, repeats, run_digest
from brzask.services.digest.pool import Candidate
from brzask.services.digest.ranking import rank_candidates
from brzask.services.digest.selection import DIGEST_SIZE, Pick
from brzask.services.embeddings import switch_model
from brzask.services.pause import pause
from brzask.services.profiles import default_profile
from brzask.services.runs import RunContext, run_pipeline
from tests.factories import TEST_MODEL, Factories, unit_vector
from tests.services.digest.fakes import (
    NOW,
    FakeEmbedder,
    FakeExtractor,
    FakeFeeds,
    FakeJudge,
    context,
)

WARSAW = ZoneInfo("Europe/Warsaw")
# 07:00 UTC on 18 October is 09:00 in Warsaw: the digest date is the 18th.
TODAY = NOW.astimezone(WARSAW).date()


BRIEF = {"gist": "G.", "points": ["a", "b", "c", "d"], "caveats": [], "chapters": []}


class FakeModel:
    """Ranks candidates in pool order, picks the first links of the selection prompt
    and answers briefs with `brief` (raised when it is an exception)."""

    def __init__(self, selection: Any = None, brief: Any = None) -> None:
        self.selection = selection
        self.brief = brief or BRIEF
        self.purposes: list[str] = []

    def complete_json(
        self, prompt: str, *, purpose: str, meter: UsageMeter | None = None
    ) -> tuple[Any, Completion]:
        self.purposes.append(purpose)
        usage = CallUsage("test/model", purpose, 100, 10, 0.001, 1)
        if meter is not None:
            meter.add(usage)
        if purpose == "ranking":
            return {"ranking": list(range(1, 41))}, Completion("{}", usage)
        if purpose == "brief":
            if isinstance(self.brief, Exception):
                raise self.brief
            return self.brief, Completion("{}", usage)
        if self.selection is not None:
            return self.selection, Completion("{}", usage)
        links = re.findall(r"^   Link: (\S+)$", prompt, re.MULTILINE)
        articles = [
            {"link": link, "title": f"T {link}", "summary": "S", "whyItMatters": "W", "topic": "X"}
            for link in links[:DIGEST_SIZE]
        ]
        return {"articles": articles}, Completion("{}", usage)


def feeds_for(sources: list[Source], per_source: int = 4, etag: str | None = None) -> FakeFeeds:
    """Entries with distinct text, so deduplication keeps them all."""
    return FakeFeeds(
        {
            source.url: FeedResult(
                source.url,
                FetchStatus.OK,
                [
                    FeedEntry(link, link, f"About {link}", None, NOW - timedelta(hours=n))
                    for n in range(per_source)
                    for link in [f"https://{source.id}.example/{n}"]
                ],
                etag=etag,
            )
            for source in sources
        }
    )


def clients(feeds: FakeFeeds, model: FakeModel | None = None) -> DigestClients:
    return DigestClients(
        feeds=feeds,
        llm=model or FakeModel(),
        extractor=FakeExtractor(),
        embedder=FakeEmbedder(),
        language=prompts.language("en"),
        timezone=WARSAW,
    )


@pytest.fixture(autouse=True)
def interested(make: Factories) -> None:
    """The default profile follows a topic: a profile without one gets no digest."""
    make.interest("AI")


def run(
    sessions: sessionmaker[Session],
    digest: DigestClients,
    *,
    dry_run: bool = False,
    force: bool = False,
    profile_id: int | None = None,
) -> Any:
    def pipeline(context: RunContext) -> None:
        context.started_at = NOW
        build_digest(context, digest)

    return run_pipeline(
        sessions,
        RunKind.DIGEST,
        dry_run=dry_run,
        force=force,
        profile_id=profile_id,
        pipelines={RunKind.DIGEST: pipeline},
    )


def shown(session: Session) -> list[ProfileArticle]:
    session.expire_all()
    return list(ProfileArticleRepository(session, default_profile(session).id).digest(TODAY))


def test_a_run_builds_and_stores_todays_digest(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    model = FakeModel()

    finished = run(sessions, clients(feeds_for(sources), model))

    assert finished.status is RunStatus.OK, finished.error
    digest = shown(session)
    assert [a.digest_position for a in digest] == list(range(1, DIGEST_SIZE + 1))
    assert all(a.state is ArticleState.SHOWN and a.shown_at == NOW for a in digest)
    assert digest[0].digest_title == f"T {digest[0].article.link}"
    assert (digest[0].summary, digest[0].why_it_matters, digest[0].topic) == ("S", "W", "X")
    assert all(a.rank is not None for a in digest)
    vectors = EmbeddingRepository(session).of_articles([a.article_id for a in digest], TEST_MODEL)
    assert vectors.keys() == {a.article_id for a in digest}
    assert model.purposes == ["ranking", "selection"]
    stats = finished.stats
    assert stats["date"] == TODAY.isoformat()
    assert {"pool", "ranking", "extraction", "deduplication", "selection", "usage"} <= set(
        stats["profiles"]["owner/main"]
    )
    assert stats["usage"]["calls"] == 2
    # The rest of the pool stays seen, to be carried over.
    stored = session.scalar(select(func.count()).select_from(Article)) or 0
    assert stored == 6 * 4


def test_todays_digest_is_built_once_unless_forced(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    run(sessions, clients(feeds_for(sources)))

    feeds = feeds_for(sources)
    again = run(sessions, clients(feeds))
    assert again.status is RunStatus.SKIPPED
    assert again.stats["reason"] == "today's digest already exists"
    # Not fetched: the new validators would hide the entries from tomorrow's fetch.
    assert feeds.requests == []

    forced = run(sessions, clients(feeds_for(sources, per_source=6)), force=True)
    assert forced.status is RunStatus.OK, forced.error
    positions = [a.digest_position for a in shown(session)]
    assert positions == list(range(1, 2 * DIGEST_SIZE + 1))


def test_a_paused_digest_is_skipped_unless_forced(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    pause(session, NOW + timedelta(days=3), NOW, actor="user")

    skipped = run(sessions, clients(feeds_for(sources)))
    assert skipped.status is RunStatus.SKIPPED
    assert skipped.stats["reason"].startswith("paused until ")

    forced = run(sessions, clients(feeds_for(sources)), force=True)
    assert forced.status is RunStatus.OK
    assert len(shown(session)) == DIGEST_SIZE


def test_a_repeat_of_a_shown_article_is_marked_to_stay_out(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    yesterday = NOW - timedelta(days=1)
    make.article(first_seen_at=yesterday, digest_date=yesterday.date(), embedding=unit_vector(1))
    repeat = f"https://{sources[0].id}.example/0"
    embedder = FakeEmbedder()
    embedder.vectors[f"About {repeat}"] = unit_vector(1)  # the shown article's vector
    digest = replace(clients(feeds_for(sources)), embedder=embedder)

    finished = run(sessions, digest)

    assert finished.status is RunStatus.OK, finished.error
    assert finished.stats["profiles"]["owner/main"]["deduplication"]["cross_day_dropped"] == 1
    stored = session.scalars(
        select(ProfileArticle).join(Article).where(Article.link == repeat)
    ).one()
    assert stored.state is ArticleState.REPEAT
    others = session.scalars(
        select(ProfileArticle).where(ProfileArticle.state == ArticleState.REPEAT)
    ).all()
    assert others == [stored]


def _candidate(n: int) -> Candidate:
    return Candidate(f"https://x.example/{n}", f"T{n}", n, "S", False, None, None, article_id=n)


def test_repeats_are_cross_day_drops_and_same_day_drops_of_a_picked_article() -> None:
    kept, picked_dup, unpicked_dup, cross, unstored = (_candidate(n) for n in range(1, 6))
    unstored = replace(unstored, article_id=None)
    other = _candidate(9)
    deduplicated = Deduplicated(
        survivors=[kept, other],
        drops=[
            Drop(picked_dup.link, "same_day", 0.9, duplicate_of=kept.link),
            Drop(unpicked_dup.link, "same_day", 0.9, duplicate_of=other.link),
            Drop(cross.link, "cross_day", 0.97),
            Drop(unstored.link, "cross_day", 0.97),
        ],
        same_day_threshold=None,
    )
    picks = [Pick(kept, 1, "T", "S", "W", "Topic")]  # `other` is not in the digest

    ids = repeats([kept, picked_dup, unpicked_dup, cross, unstored, other], deduplicated, picks)

    assert ids == [picked_dup.article_id, cross.article_id]


def test_a_dry_run_writes_nothing_but_the_run(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]

    finished = run(sessions, clients(feeds_for(sources)), dry_run=True)

    assert finished.status is RunStatus.OK, finished.error
    assert finished.stats["profiles"]["owner/main"]["selection"]["picked"] == DIGEST_SIZE
    assert shown(session) == []
    assert session.scalar(select(func.count()).select_from(Article)) == 0
    assert all(source.fetched_at is None for source in sources)


def test_digest_stores_content_for_picks_only(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    link = "https://1.example/0"
    digest = clients(feeds_for(sources))
    digest = replace(digest, extractor=FakeExtractor({link: "word " * 3000}))

    finished = run(sessions, digest)

    assert finished.status is RunStatus.OK, finished.error
    picked = shown(session)
    stored = session.scalars(select(ArticleContent)).all()
    assert {c.article_id for c in stored} == {a.article_id for a in picked}
    assert all(
        a.article.extracted_text is None or len(a.article.extracted_text) <= 4000 for a in picked
    )
    assert all(c.text for c in stored)
    long = [c for c in stored if len(c.text) > 4000]
    assert all(c.kind is ContentKind.PAGE for c in long)


def test_dry_run_stores_no_content(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]

    run(sessions, clients(feeds_for(sources)), dry_run=True)

    assert session.scalar(select(func.count()).select_from(ArticleContent)) == 0


def test_no_candidates_skips_the_run(sessions: sessionmaker[Session], make: Factories) -> None:
    source = make.source()
    finished = run(
        sessions, clients(FakeFeeds({source.url: FeedResult(source.url, FetchStatus.OK)}))
    )

    assert finished.status is RunStatus.SKIPPED
    assert finished.stats["reason"] == "no candidates"


def test_without_feeds_no_profile_runs(sessions: sessionmaker[Session]) -> None:
    finished = run(sessions, clients(FakeFeeds({})))

    assert finished.status is RunStatus.SKIPPED
    assert finished.stats["reason"] == "no profile to run"


def test_a_failed_selection_shows_nothing_and_keeps_the_pool(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(3)]
    model = FakeModel(selection={"articles": [{"link": "https://invented.example/"}]})

    with pytest.raises(Exception, match="named none of the candidates"):
        run(sessions, clients(feeds_for(sources), model))

    assert shown(session) == []
    stored = session.scalars(select(ProfileArticle)).all()
    assert len(stored) == 12
    assert all(article.state is ArticleState.SEEN for article in stored)


def test_the_digest_embeds_with_the_active_model(
    sessions: sessionmaker[Session], session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch_model(session, "new/embedding", TEST_MODEL, actor="user")
    monkeypatch.setenv("EMBEDDING_MODEL", TEST_MODEL)
    built: list[str] = []

    def build(context: RunContext, clients: DigestClients) -> None:
        built.append(clients.embedder.model)

    monkeypatch.setattr(pipeline, "build_digest", build)
    run_digest(context(sessions))

    assert built == ["new/embedding"]


@pytest.mark.parametrize(("ranking", "judge_model"), [("llm", None), ("judge", "liquid/d1")])
def test_the_ranking_setting_decides_whether_a_judge_ranks(
    sessions: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    ranking: str,
    judge_model: str | None,
) -> None:
    monkeypatch.setenv("DIGEST_RANKING", ranking)
    monkeypatch.setenv("JUDGE_MODEL", "liquid/d1")
    built: list[str | None] = []

    def build(context: RunContext, clients: DigestClients) -> None:
        built.append(clients.judge.model if clients.judge else None)

    monkeypatch.setattr(pipeline, "build_digest", build)
    run_digest(context(sessions))

    assert built == [judge_model]


def test_a_judge_ranks_the_pool_when_given(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    model = FakeModel()
    digest = replace(clients(feeds_for(sources), model), judge=FakeJudge())

    finished = run(sessions, digest)

    assert finished.status is RunStatus.OK, finished.error
    assert model.purposes == ["selection"]
    assert finished.stats["profiles"]["owner/main"]["ranking"]["method"] == "judge"
    assert finished.stats["usage"]["by_purpose"]["ranking"]["calls"] == 6 * 4


@pytest.mark.parametrize(
    ("ranking", "deduplication", "expected"),
    [("llm", "judge", (False, True)), ("judge", "judge", (True, True))],
)
def test_one_judge_serves_ranking_and_deduplication_as_set(
    sessions: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    ranking: str,
    deduplication: str,
    expected: tuple[bool, bool],
) -> None:
    monkeypatch.setenv("DIGEST_RANKING", ranking)
    monkeypatch.setenv("DIGEST_DEDUPLICATION", deduplication)
    built: list[tuple[bool, bool]] = []

    def build(context: RunContext, clients: DigestClients) -> None:
        built.append((clients.judge is not None, clients.dedup_judge is not None))
        if clients.judge and clients.dedup_judge:
            assert clients.judge is clients.dedup_judge

    monkeypatch.setattr(pipeline, "build_digest", build)
    run_digest(context(sessions))

    assert built == [expected]


# --- Spending limits --------------------------------------------------------------


def limited(digest: DigestClients, daily: str) -> DigestClients:
    return replace(digest, budget=BudgetSettings(daily_usd=Decimal(daily)))


def test_over_budget_the_digest_ranks_by_pool_and_skips_the_dedup_judge(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    make.run(NOW - timedelta(hours=1), cost=0.05)
    sources = [make.source() for _ in range(6)]
    model = FakeModel()
    judge = FakeJudge()
    digest = replace(clients(feeds_for(sources), model), judge=judge, dedup_judge=judge)

    finished = run(sessions, limited(digest, "0.01"))

    assert finished.status is RunStatus.OK, finished.error
    assert len(shown(session)) == DIGEST_SIZE
    assert model.purposes == ["selection"]
    assert judge.states == []
    assert finished.stats["profiles"]["owner/main"]["ranking"]["method"] == "pool (budget)"
    budget = finished.stats["budget"]
    assert budget["over"] is True
    assert budget["reason"] == "daily LLM budget $0.01 reached ($0.0500 spent today)"
    assert budget["skipped"] == ["ranking", "deduplication_judge", "briefs"]


def test_under_budget_the_digest_runs_in_full_and_records_the_budget(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    model = FakeModel()

    finished = run(sessions, limited(clients(feeds_for(sources), model), "1.00"))

    assert model.purposes == ["ranking", "selection"]
    assert finished.stats["budget"]["over"] is False
    assert finished.stats["budget"]["skipped"] == []


def test_without_a_budget_no_budget_stats(sessions: sessionmaker[Session], make: Factories) -> None:
    sources = [make.source() for _ in range(6)]

    finished = run(sessions, clients(feeds_for(sources)))

    assert "budget" not in finished.stats


def test_a_forced_rerun_after_the_limit_runs_degraded(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    first, second = FakeModel(), FakeModel()

    # Each fake call costs $0.001: the first run spends $0.002 and passes the limit.
    run(sessions, limited(clients(feeds_for(sources), first), "0.0015"))
    finished = run(sessions, limited(clients(feeds_for(sources), second), "0.0015"), force=True)

    assert first.purposes == ["ranking", "selection"]
    assert second.purposes == ["selection"]
    assert finished.stats["budget"]["over"] is True


def test_run_digest_passes_the_spending_limits(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_BUDGET_DAILY_USD", "0.5")
    built: list[BudgetSettings | None] = []

    def build(context: RunContext, clients: DigestClients) -> None:
        built.append(clients.budget)

    monkeypatch.setattr(pipeline, "build_digest", build)
    run_digest(context(sessions))

    assert built[0] is not None
    assert built[0].daily_usd == Decimal("0.5")


# --- Briefs -----------------------------------------------------------------------


def with_long_texts(digest: DigestClients, sources: list[Source]) -> DigestClients:
    """Every entry of `feeds_for(sources)` extracted as a text long enough to brief."""
    texts = {
        f"https://{source.id}.example/{n}": f"Text of {source.id}/{n}. " * 40
        for source in sources
        for n in range(4)
    }
    return replace(digest, extractor=FakeExtractor(texts))


def stored_briefs(session: Session) -> list[ArticleBrief]:
    session.expire_all()
    return list(session.scalars(select(ArticleBrief)))


def test_a_run_writes_a_brief_per_picked_article(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    model = FakeModel()

    finished = run(sessions, with_long_texts(clients(feeds_for(sources), model), sources))

    assert finished.status is RunStatus.OK, finished.error
    assert {b.article_id for b in stored_briefs(session)} == {a.article_id for a in shown(session)}
    assert finished.stats["profiles"]["owner/main"]["briefs"] == {
        "written": DIGEST_SIZE,
        "failed": 0,
        "skipped": 0,
        "empty": 0,
    }
    assert model.purposes == ["ranking", "selection"] + ["brief"] * DIGEST_SIZE
    assert "briefs" in finished.timings


def test_brief_failure_does_not_fail_the_digest(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    model = FakeModel(brief=RuntimeError("provider down"))

    finished = run(sessions, with_long_texts(clients(feeds_for(sources), model), sources))

    assert finished.status is RunStatus.OK, finished.error
    assert len(shown(session)) == DIGEST_SIZE
    assert stored_briefs(session) == []
    assert finished.stats["profiles"]["owner/main"]["briefs"] == {
        "written": 0,
        "failed": DIGEST_SIZE,
        "skipped": 0,
        "empty": 0,
    }


def test_an_error_around_the_briefs_is_recorded_not_raised(
    sessions: sessionmaker[Session],
    session: Session,
    make: Factories,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = [make.source() for _ in range(6)]

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(briefs, "write_missing", broken)
    finished = run(sessions, with_long_texts(clients(feeds_for(sources)), sources))

    assert finished.status is RunStatus.OK, finished.error
    assert len(shown(session)) == DIGEST_SIZE
    assert finished.stats["profiles"]["owner/main"]["briefs"] == {
        "error": "RuntimeError: database gone"
    }


def test_briefs_are_skipped_over_budget(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    make.run(NOW - timedelta(hours=1), cost=0.05)
    sources = [make.source() for _ in range(6)]
    model = FakeModel()
    digest = with_long_texts(clients(feeds_for(sources), model), sources)

    finished = run(sessions, limited(digest, "0.01"))

    assert finished.status is RunStatus.OK, finished.error
    assert "briefs" in finished.stats["budget"]["skipped"]
    assert "brief" not in model.purposes
    assert stored_briefs(session) == []


def test_dry_run_writes_no_briefs(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    model = FakeModel()

    finished = run(
        sessions, with_long_texts(clients(feeds_for(sources), model), sources), dry_run=True
    )

    assert finished.status is RunStatus.OK, finished.error
    assert "brief" not in model.purposes
    assert "briefs" not in finished.stats
    assert stored_briefs(session) == []


def test_a_forced_rerun_briefs_only_the_new_picks(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    sources = [make.source() for _ in range(6)]
    run(sessions, with_long_texts(clients(feeds_for(sources)), sources))
    first = {b.article_id: b.created_at for b in stored_briefs(session)}

    model = FakeModel()
    forced = run(sessions, with_long_texts(clients(feeds_for(sources), model), sources), force=True)

    assert forced.status is RunStatus.OK, forced.error
    after = {b.article_id: b.created_at for b in stored_briefs(session)}
    assert len(after) == 2 * DIGEST_SIZE
    assert {k: after[k] for k in first} == first
    assert model.purposes.count("brief") == DIGEST_SIZE


def two_profiles(make: Factories) -> tuple[Profile, Profile, list[Source], Source]:
    """The owner's main and anna's main; both read `shared`, only anna reads `hers`."""
    main = make.default_profile()
    anna = make.default_profile_of(make.user("anna"))
    make.interest("Rust", profile=anna)
    shared = [make.source() for _ in range(6)]
    for source in shared:
        make.subscription(anna, source)
    hers = make.source(profile=anna)
    return main, anna, shared, hers


def test_two_profiles_share_one_fetch_and_keep_their_own_digests(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    main, anna, shared, hers = two_profiles(make)
    feeds = feeds_for([*shared, hers])

    finished = run(sessions, clients(feeds))

    assert finished.status is RunStatus.OK, finished.error
    assert sorted(r.url for r in feeds.requests) == sorted(s.url for s in [*shared, hers])
    assert set(finished.stats["profiles"]) == {"owner/main", "anna/main"}
    mine = ProfileArticleRepository(session, main.id).digest(TODAY)
    theirs = ProfileArticleRepository(session, anna.id).digest(TODAY)
    assert [a.digest_position for a in mine] == list(range(1, DIGEST_SIZE + 1))
    assert [a.digest_position for a in theirs] == list(range(1, DIGEST_SIZE + 1))
    hers_links = {f"https://{hers.id}.example/{n}" for n in range(4)}
    seen_by_main = session.scalars(
        select(Article.link)
        .join(ProfileArticle, ProfileArticle.article_id == Article.id)
        .where(ProfileArticle.profile_id == main.id)
    ).all()
    assert hers_links.isdisjoint(seen_by_main)
    # Every link is stored once, whichever profiles' pools it entered.
    assert session.scalar(select(func.count()).select_from(Article)) == 7 * 4


def test_shown_in_one_profile_stays_a_candidate_in_the_other(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    main, anna, shared, hers = two_profiles(make)
    link = f"https://{shared[0].id}.example/0"
    make.article(shared[0], link=link, digest_date=TODAY - timedelta(days=1))
    session.commit()

    run(sessions, clients(feeds_for([*shared, hers])))

    article_id = session.scalars(select(Article.id).where(Article.link == link)).one()
    assert ProfileArticleRepository(session, anna.id).get(article_id) is not None
    mine = ProfileArticleRepository(session, main.id).get(article_id)
    assert mine is not None and mine.digest_date == TODAY - timedelta(days=1)


def test_one_profiles_error_leaves_the_others_digest(
    sessions: sessionmaker[Session],
    session: Session,
    make: Factories,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main, anna, shared, hers = two_profiles(make)

    def rank(context: RunContext, *args: Any, **kwargs: Any) -> Any:
        if context.profile_id == main.id:
            raise RuntimeError("ranking down")
        return rank_candidates(context, *args, **kwargs)

    monkeypatch.setattr("brzask.services.digest.pipeline.rank_candidates", rank)

    finished = run(sessions, clients(feeds_for([*shared, hers])))

    assert finished.status is RunStatus.OK, finished.error
    assert finished.stats["profiles"]["owner/main"]["error"] == "RuntimeError: ranking down"
    assert len(ProfileArticleRepository(session, anna.id).digest(TODAY)) == DIGEST_SIZE
    assert ProfileArticleRepository(session, main.id).digest(TODAY) == []


def test_a_profile_with_todays_digest_keeps_the_entries_fetched_for_another(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    main, _anna, shared, hers = two_profiles(make)
    make.article(shared[0], link="https://earlier.example/1", digest_date=TODAY)
    session.commit()

    finished = run(sessions, clients(feeds_for([*shared, hers])))

    assert finished.status is RunStatus.OK, finished.error
    assert finished.stats["profiles"]["owner/main"]["skipped"] == "today's digest already exists"
    # The fetch answered with the shared feeds' entries once; the next one is conditional,
    # so they stay in the main profile's pool for tomorrow.
    seen_by_main = set(
        session.scalars(
            select(Article.link)
            .join(ProfileArticle, ProfileArticle.article_id == Article.id)
            .where(
                ProfileArticle.profile_id == main.id,
                ProfileArticle.state == ArticleState.SEEN,
            )
        )
    )
    assert {f"https://{s.id}.example/{n}" for s in shared for n in range(4)} <= seen_by_main
    assert ProfileArticleRepository(session, main.id).last_digest_position(TODAY) == 1


def test_a_run_for_one_profile_leaves_the_others_feeds_to_fetch_again(
    sessions: sessionmaker[Session], session: Session, make: Factories
) -> None:
    _main, anna, shared, hers = two_profiles(make)
    feeds = feeds_for([*shared, hers], etag='"v1"')

    finished = run(sessions, clients(feeds), profile_id=anna.id)

    assert finished.status is RunStatus.OK, finished.error
    assert set(finished.stats["profiles"]) == {"anna/main"}
    session.expire_all()
    # The owner's next run sends no validators for the shared feeds, so it gets their entries.
    assert {s.etag for s in shared} == {None}
    assert hers.etag == '"v1"'
