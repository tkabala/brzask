import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.orm import Session, sessionmaker

from brzask.clients.usage import CallUsage
from brzask.db.models import Profile, RunKind
from brzask.services.profile_runs import ProfilesFailedError, for_each_profile, runnable_profiles
from brzask.services.runs import RunContext, SkipRunError, require_profile
from tests.factories import Factories

NOW = datetime(2026, 11, 30, 7, tzinfo=UTC)


def context(sessions: sessionmaker[Session]) -> RunContext:
    return RunContext(run_id=uuid.uuid4(), kind=RunKind.DIGEST, started_at=NOW, sessions=sessions)


def two(make: Factories) -> list[Profile]:
    return [make.default_profile(), make.default_profile_of(make.user("anna"))]


def test_one_failing_profile_keeps_the_run_going(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    main, anna = two(make)
    run = context(sessions)

    def step(child: RunContext) -> None:
        if require_profile(child) == main.id:
            raise RuntimeError("down")
        child.stats["picked"] = 7

    for_each_profile(run, [main, anna], step)

    assert run.stats["profiles"]["owner/main"]["error"] == "RuntimeError: down"
    assert run.stats["profiles"]["anna/main"]["picked"] == 7


def test_every_profile_failing_fails_the_run(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    def step(child: RunContext) -> None:
        raise RuntimeError("down")

    with pytest.raises(ProfilesFailedError, match="owner/main: RuntimeError: down; anna/main"):
        for_each_profile(context(sessions), two(make), step)


def test_every_profile_skipped_skips_the_run_with_the_reason(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    def step(child: RunContext) -> None:
        raise SkipRunError("today's digest already exists")

    with pytest.raises(SkipRunError, match="today's digest already exists"):
        for_each_profile(context(sessions), two(make), step)
    with pytest.raises(SkipRunError, match="no profile to run"):
        for_each_profile(context(sessions), [], step)


def test_child_usage_counts_in_the_profile_and_the_run(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    run = context(sessions)

    def step(child: RunContext) -> None:
        child.usage.add(CallUsage("m", "ranking", 10, 1, 0.01, 5))

    for_each_profile(run, two(make), step)

    assert run.stats["profiles"]["anna/main"]["usage"]["calls"] == 1
    assert run.usage.summary()["calls"] == 2


def test_runnable_profiles_need_interests_and_working_feeds(
    session: Session, make: Factories
) -> None:
    main, anna = two(make)
    make.interest("AI")
    make.source()
    make.interest("Rust", profile=anna)  # no feeds

    assert [p.id for p in runnable_profiles(session, RunKind.DIGEST)] == [main.id]
    assert [p.id for p in runnable_profiles(session, RunKind.DISCOVERY)] == [main.id, anna.id]
    assert runnable_profiles(session, RunKind.DIGEST, only=anna.id) == []


def test_the_runs_budget_is_the_last_profiles_that_checked_it(
    sessions: sessionmaker[Session], make: Factories
) -> None:
    main, anna = two(make)
    run = context(sessions)

    def step(child: RunContext) -> None:
        if require_profile(child) == main.id:
            child.stats["budget"] = {"over": False, "skipped": []}
        else:
            child.stats["budget"] = {"over": True, "skipped": ["discovery"]}
            raise SkipRunError("daily LLM budget reached")

    for_each_profile(run, [main, anna], step)

    assert run.stats["budget"] == {"over": True, "skipped": ["discovery"]}
