"""Replay: past digests chosen again, and the new picks scored by what the reader opened.

For each past digest day, the pool is rebuilt from the articles stored by the
end of that day's run, then ranked, deduplicated and selected again with the
current prompts and model, or with a candidate configuration. The picks are
compared with the reader's opens, next to the digest that was really shown.
Nothing is written: no ranks, no digests, no runs.

What the measure can and cannot say:
- Only shown articles could be opened, so a pick that was never shown counts
  as not opened even if the reader would have liked it. A replay matches the
  real digest's opens by picking the same articles; it cannot beat them by
  much, and a large drop means the change loses what the reader reads.
- Article text and vectors exist only for articles that were in a real top 15;
  others go to deduplication and selection with their feed snippet.
- Interests and reader notes are today's, not those of the replayed day; opens
  in the ranking prompt are only those before the replayed run.
- Each day is replayed against the real history: what the real digests showed
  before it, not what the replay picked, so one article can be picked on two
  replayed days.
- The model does not answer the same prompt the same way twice; compare a
  change with more than one replay of the current setup.
"""

import tomllib
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy.orm import Session, sessionmaker

from brzask import prompts
from brzask.clients.judge import Judge, build_judge
from brzask.clients.llm import LLMClient
from brzask.clients.retry import APIError
from brzask.clients.usage import CallUsage, UsageMeter
from brzask.concurrency import ContextThreadPoolExecutor
from brzask.config import get_settings
from brzask.config.settings import LLMSettings
from brzask.db.models import Article, Profile, RunKind
from brzask.log import get_logger
from brzask.prompts import Language
from brzask.repositories import EmbeddingRepository, ProfileArticleRepository, SourceRepository
from brzask.repositories.articles import DigestRun
from brzask.services.digest import pool, ranking, scoring, selection
from brzask.services.digest.dedup import Thresholds, deduplicate_candidates
from brzask.services.digest.pool import (
    Candidate,
    FeedSource,
    carried_candidates,
    filter_candidates,
    take_in_turns,
)
from brzask.services.digest.ranking import ChatModel, RankingLimits, rank_candidates
from brzask.services.digest.selection import SelectionError, select_digest
from brzask.services.embeddings import active_model
from brzask.services.errors import ServiceError
from brzask.services.profiles import only_profile
from brzask.services.runs import Pipeline, RunContext

log = get_logger(__name__)

# Bounds for a replay an agent starts (limits, not measurements): 50 sources is
# more than a week's review mutes. Measured on daily use (2026-11-13): 10 digest
# days, both sides, took 53 calls, $0.149 and 36 minutes with 2 days at once.
MAX_DAYS = 30
MAX_EXCLUDED = 50
REPLAY_WORKERS = 4  # days replayed at once, as `brzask replay` does by default


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PoolConfig(_Section):
    max_age_days: PositiveInt = pool.MAX_AGE.days
    carry_over_days: PositiveInt = pool.CARRY_OVER.days
    cap: PositiveInt = pool.POOL_CAP
    # Sources whose articles the pool never sees, as if muted before each day.
    exclude_sources: tuple[PositiveInt, ...] = ()


class RankingConfig(_Section):
    method: Literal["llm", "judge"] | None = None  # None: DIGEST_RANKING (the CLI fills it)
    rank_limit: PositiveInt = ranking.RANK_LIMIT
    top_n: PositiveInt = ranking.TOP_N
    max_per_source: PositiveInt = ranking.MAX_PER_SOURCE
    min_candidates: PositiveInt = ranking.MIN_CANDIDATES
    # Composite score weights (method = "judge"); dimensions left out keep theirs.
    weights: dict[str, float] = Field(default_factory=dict)

    @field_validator("weights")
    @classmethod
    def _known_dimensions(cls, weights: dict[str, float]) -> dict[str, float]:
        unknown = sorted(set(weights) - set(scoring.DIMENSIONS))
        if unknown:
            raise ValueError(
                f"unknown dimensions {', '.join(unknown)}; known: {', '.join(scoring.DIMENSIONS)}"
            )
        return weights


class DeduplicationConfig(_Section):
    # "judge": grey-zone pairs are asked about (needs a judge, see judge_model).
    method: Literal["threshold", "judge"] | None = None  # None: DIGEST_DEDUPLICATION
    # Both or neither; neither keeps the embedding model's own thresholds.
    cross_day: float | None = Field(None, gt=0, le=1)
    same_day: tuple[float, ...] | None = Field(None, min_length=1)

    @model_validator(mode="after")
    def _both_thresholds(self) -> Self:
        if (self.cross_day is None) != (self.same_day is None):
            raise ValueError("set both cross_day and same_day, or neither")
        return self


class SelectionConfig(_Section):
    digest_size: PositiveInt = selection.DIGEST_SIZE


class ReplayConfig(_Section):
    """What a replay changes; everything left out keeps the digest's own value.

    Read from TOML with the same sections, e.g. `[ranking]` `top_n = 20`.
    """

    llm_model: str | None = None  # None: LLM_MODEL
    judge_model: str | None = None  # None: JUDGE_MODEL; for the methods set to "judge"
    # None: the active model. Another one compares its stored vectors, e.g. after
    # `brzask reembed --no-switch`, to check its thresholds before switching.
    embedding_model: str | None = None
    pool: PoolConfig = PoolConfig()
    ranking: RankingConfig = RankingConfig()
    deduplication: DeduplicationConfig = DeduplicationConfig()
    selection: SelectionConfig = SelectionConfig()

    @classmethod
    def load(cls, path: Path) -> Self:
        """Read a TOML file; raises ValueError naming what is wrong."""
        try:
            with path.open("rb") as file:
                return cls.model_validate(tomllib.load(file))
        except (OSError, tomllib.TOMLDecodeError, ValidationError) as error:
            raise ValueError(f"{path}: {error}") from error

    def limits(self) -> RankingLimits:
        return RankingLimits(**self.ranking.model_dump(exclude={"method", "weights"}))

    def weights(self) -> dict[str, float]:
        return {**scoring.WEIGHTS, **self.ranking.weights}

    def thresholds(self) -> Thresholds | None:
        """The thresholds to try; None keeps the model's own, with a warning if unmeasured."""
        dedup = self.deduplication
        if dedup.cross_day is None or dedup.same_day is None:
            return None
        return Thresholds(dedup.cross_day, dedup.same_day)

    def with_methods(self, ranking: str, deduplication: str) -> Self:
        """The methods left out set to these (the daily run's settings)."""
        return self.model_copy(
            update={
                "ranking": self.ranking.model_copy(
                    update={"method": self.ranking.method or ranking}
                ),
                "deduplication": self.deduplication.model_copy(
                    update={"method": self.deduplication.method or deduplication}
                ),
            }
        )

    def uses_judge(self) -> bool:
        return "judge" in (self.ranking.method, self.deduplication.method)


@dataclass(frozen=True, slots=True)
class ReplayClients:
    llm: ChatModel
    llm_model: str  # reported with the results
    embedding_model: str  # stored vectors of other models are not used
    language: Language
    judge: Judge | None = None  # required when the config uses a judge


@dataclass(frozen=True, slots=True)
class ReplayPick:
    article_id: int
    link: str
    title: str  # as written by the selection
    opened: bool
    shown: bool  # in that day's real digest


@dataclass(frozen=True, slots=True)
class DayReplay:
    day: date
    run_at: datetime  # start of the real run; the pool is what was stored by its end
    pool: int
    opened_in_pool: int  # the most opens any selection of this pool could score
    shown: int  # the real digest
    shown_opened: int
    picks: list[ReplayPick] = field(default_factory=list)
    top_with_text: int = 0  # top candidates with stored article text
    stats: dict[str, Any] = field(default_factory=dict)
    usage: list[CallUsage] = field(default_factory=list)
    error: str | None = None
    # Opened articles of the real digest from excluded sources: what leaving
    # them out certainly costs, whatever the model picks instead.
    lost: list[dict[str, Any]] = field(default_factory=list)  # {title, source_id}

    @property
    def picked_opened(self) -> int:
        return sum(pick.opened for pick in self.picks)

    @property
    def same(self) -> int:
        """Picks that were also in the real digest."""
        return sum(pick.shown for pick in self.picks)


@dataclass(frozen=True, slots=True)
class ReplaySummary:
    days: int  # replayed without error
    failed: int
    picked: int
    picked_opened: int
    shown: int
    shown_opened: int
    opened_in_pool: int
    same: int
    usage: dict[str, Any]


def replay_pool(articles: Iterable[Article], at: datetime, config: PoolConfig) -> list[Candidate]:
    """The pool a run started at `at` would have built from these stored articles.

    `articles` are those first seen in the carry-over window up to the run's
    end and not shown before `at`; those of excluded sources, and stale ones,
    are dropped and the cap applied as in a real run.
    """
    stored = [a for a in articles if a.source_id not in config.exclude_sources]
    sources = {a.source.id: FeedSource.of(a.source) for a in stored if a.source is not None}
    candidates, _ = carried_candidates(stored, sources)
    kept, _ = filter_candidates([], candidates, set(), at, timedelta(days=config.max_age_days))
    return take_in_turns(kept, config.cap)


def with_stored_text(
    candidates: Sequence[Candidate],
    articles: Mapping[int, Article],
    vectors: Mapping[int, Sequence[float]],
) -> list[Candidate]:
    """Candidates with the text a real run extracted and their stored vectors.

    `vectors` are of one embedding model, the one deduplication compares with.
    """
    result = []
    for candidate in candidates:
        article = articles.get(candidate.article_id) if candidate.article_id else None
        if article is None or candidate.article_id is None:
            result.append(candidate)
            continue
        vector = vectors.get(candidate.article_id)
        result.append(
            replace(
                candidate,
                text=article.extracted_text,
                extracted_by=article.extracted_by,
                embedding=list(vector) if vector is not None else None,
            )
        )
    return result


def replay_day(
    sessions: sessionmaker[Session],
    run: DigestRun,
    clients: ReplayClients,
    config: ReplayConfig,
    profile_id: int,
) -> DayReplay:
    """One day of the profile chosen again; a failed model call is reported on the day,
    not raised."""
    day, run_at = run.day, run.started_at
    since = run_at - timedelta(days=config.pool.carry_over_days)
    with sessions.begin() as session:
        articles = ProfileArticleRepository(session, profile_id)
        rows = articles.seen_between(since, run_at, run.finished_at)
        # Only what this run showed: a forced run later that day appends
        # articles that were never in this run's pool.
        shown = [row for row in articles.digest(day) if row.shown_at == run_at]
        vectors = EmbeddingRepository(session).of_articles(
            [row.article_id for row in rows], clients.embedding_model
        )
    stored = [row.article for row in rows]
    engaged = {row.article_id for row in rows if row.engaged_at is not None}
    by_id = {article.id: article for article in stored}
    candidates = replay_pool(stored, run_at, config.pool)
    result = DayReplay(
        day=day,
        run_at=run_at,
        pool=len(candidates),
        opened_in_pool=sum(c.article_id in engaged for c in candidates if c.article_id),
        shown=len(shown),
        shown_opened=sum(row.engaged_at is not None for row in shown),
        lost=[
            {"title": row.article.title, "source_id": row.article.source_id}
            for row in shown
            if row.engaged_at is not None and row.article.source_id in config.pool.exclude_sources
        ],
    )
    if not candidates:
        return replace(result, error="no stored candidates")

    # A dry run: the stages compute and never write.
    context = RunContext(
        run_id=uuid.uuid4(),
        kind=RunKind.DIGEST,
        started_at=run_at,
        sessions=sessions,
        profile_id=profile_id,
        dry_run=True,
    )
    try:
        if config.uses_judge() and clients.judge is None:
            raise ValueError("a method set to judge needs a judge client")
        ranking_judge = clients.judge if config.ranking.method == "judge" else None
        top = rank_candidates(
            context, candidates, clients.llm, config.limits(), ranking_judge, config.weights()
        )
        top = with_stored_text(top, by_id, vectors)
        survivors = deduplicate_candidates(
            context,
            top,
            clients.embedding_model,
            config.thresholds(),
            clients.judge if config.deduplication.method == "judge" else None,
        ).survivors
        picks = select_digest(
            context, survivors, clients.llm, clients.language, config.selection.digest_size
        )
    except (APIError, SelectionError) as error:
        log.warning("replayed day failed", day=day.isoformat(), error=str(error))
        return replace(
            result,
            stats=context.stats,
            usage=context.usage.calls,
            error=f"{type(error).__name__}: {error}",
        )

    shown_ids = {row.article_id for row in shown}
    return replace(
        result,
        picks=[
            ReplayPick(
                article_id=article_id,
                link=pick.candidate.link,
                title=pick.title,
                opened=article_id in engaged,
                shown=article_id in shown_ids,
            )
            for pick in picks
            if (article_id := pick.candidate.article_id) is not None
        ],
        top_with_text=sum(candidate.text is not None for candidate in top),
        stats=context.stats,
        usage=context.usage.calls,
    )


def replay(
    sessions: sessionmaker[Session],
    clients: ReplayClients,
    since: date,
    config: ReplayConfig | None = None,
    workers: int = 1,
    runs: Sequence[DigestRun] | None = None,
    profile_id: int | None = None,
) -> list[DayReplay]:
    """Every digest day of the profile (default: the only one) from `since` on, chosen
    again, oldest first.

    `runs` are those days' runs when the caller already has them, so two
    replays compare the same days even if a digest is built in between.
    Days run in parallel on `workers` threads: each waits on two model calls.
    """
    config = config or ReplayConfig()
    with sessions.begin() as session:
        stored = EmbeddingRepository(session).counts_by_model()
        if profile_id is None:
            profile_id = only_profile(session).id
        if runs is None:
            runs = ProfileArticleRepository(session, profile_id).digest_runs(since)
        profile = session.get(Profile, profile_id)
    if profile is not None and profile.language:
        # Selection writes in the profile's language, as the digest does.
        clients = replace(clients, language=prompts.language(profile.language))
    if stored and clients.embedding_model not in stored:
        # Deduplication would compare nothing and the replay would look valid.
        raise ServiceError(
            f"no vectors of {clients.embedding_model} are stored "
            "(brzask reembed --model ... --no-switch computes them)"
        )
    log.info("replaying digests", days=len(runs), since=since.isoformat())
    with ContextThreadPoolExecutor(max_workers=workers) as executor:
        return list(
            executor.map(
                lambda run: replay_day(sessions, run, clients, config, profile_id),
                runs,
            )
        )


def summarize(days: Sequence[DayReplay]) -> ReplaySummary:
    """Totals over the days replayed without error, so both sides cover the same days."""
    done = [day for day in days if day.error is None]
    meter = UsageMeter()
    for day in days:
        for call in day.usage:
            meter.add(call)
    return ReplaySummary(
        days=len(done),
        failed=len(days) - len(done),
        picked=sum(len(day.picks) for day in done),
        picked_opened=sum(day.picked_opened for day in done),
        shown=sum(day.shown for day in done),
        shown_opened=sum(day.shown_opened for day in done),
        opened_in_pool=sum(day.opened_in_pool for day in done),
        same=sum(day.same for day in done),
        usage=meter.summary(),
    )


def report(
    days: Sequence[DayReplay], clients: ReplayClients, config: ReplayConfig
) -> dict[str, Any]:
    """Everything about a replay as JSON-ready data."""
    return {
        "llm_model": clients.llm_model,
        "judge_model": clients.judge.model if clients.judge else None,
        "embedding_model": clients.embedding_model,
        "config": config.model_dump(mode="json"),
        "summary": asdict(summarize(days)),
        "days": [
            {
                "day": day.day.isoformat(),
                "run_at": day.run_at.isoformat(),
                "pool": day.pool,
                "opened_in_pool": day.opened_in_pool,
                "shown": day.shown,
                "shown_opened": day.shown_opened,
                "picked": len(day.picks),
                "picked_opened": day.picked_opened,
                "same": day.same,
                "top_with_text": day.top_with_text,
                "error": day.error,
                "lost": day.lost,
                "picks": [asdict(pick) for pick in day.picks],
                "stats": day.stats,
            }
            for day in days
        ],
    }


@contextmanager
def llm_client(settings: LLMSettings) -> Iterator[ChatModel]:
    client = LLMClient.from_settings(settings)
    try:
        yield client
    finally:
        client.client.close()


@contextmanager
def settings_clients(
    sessions: sessionmaker[Session], config: ReplayConfig
) -> Iterator[ReplayClients]:
    """The clients a replay with `config` uses, built from the settings; closed afterwards."""
    settings = get_settings()
    llm_settings = settings.llm
    if config.llm_model:
        llm_settings = llm_settings.model_copy(update={"model": config.llm_model})
    with sessions.begin() as session:
        embedding_model = config.embedding_model or active_model(session, settings.embedding.model)
    with ExitStack() as stack:
        llm = stack.enter_context(llm_client(llm_settings))
        judge = None
        if config.uses_judge():
            judge = build_judge(settings, config.judge_model)
            stack.callback(judge.close)
        yield ReplayClients(
            llm=llm,
            llm_model=llm_settings.model,
            embedding_model=embedding_model,
            language=prompts.language(settings.digest.language),
            judge=judge,
        )


def run_replay(
    context: RunContext,
    clients: ReplayClients,
    since: date,
    exclude: Sequence[int],
    config: ReplayConfig,
    workers: int = 1,
) -> None:
    """Replay the digest days from `since` with `config`, then without `exclude`.

    Both sides go into `context.stats`, compared over the days that replayed
    on both; every model call goes into the run's usage, so its cost counts.
    """
    with context.sessions.begin() as session:
        sources = SourceRepository(session).get_many(exclude)
        for source_id in exclude:
            if source_id not in sources:
                raise ServiceError(f"no source {source_id}")
        excluded = [{"id": i, "name": sources[i].name} for i in dict.fromkeys(exclude)]
        # Fetched once: a digest finished between the two sides adds a day.
        profile_id = context.only_profile_id or only_profile(session).id
        runs = ProfileArticleRepository(session, profile_id).digest_runs(since)
    candidate = config.model_copy(
        update={"pool": config.pool.model_copy(update={"exclude_sources": tuple(exclude)})}
    )
    current_days = replay(context.sessions, clients, since, config, workers, runs, profile_id)
    candidate_days = replay(context.sessions, clients, since, candidate, workers, runs, profile_id)
    for day in (*current_days, *candidate_days):
        for call in day.usage:
            context.usage.add(call)

    both = {
        a.day
        for a, b in zip(current_days, candidate_days, strict=True)
        if a.error is None and b.error is None
    }

    def totals(days: Sequence[DayReplay]) -> dict[str, Any]:
        summary = asdict(summarize([day for day in days if day.day in both]))
        del summary["usage"]  # the run's own usage holds every call
        return summary

    context.stats.update(
        {
            "days": len(current_days),
            "excluded": excluded,
            "current": totals(current_days),
            "candidate": totals(candidate_days),
            "per_day": [
                {
                    "day": a.day.isoformat(),
                    "shown_opened": a.shown_opened,
                    "current_opened": a.picked_opened,
                    "candidate_opened": b.picked_opened,
                    "lost": b.lost,
                }
                for a, b in zip(current_days, candidate_days, strict=True)
            ],
            "failed_days": len(current_days) - len(both),
        }
    )


def replay_pipeline(days: int, exclude: Sequence[int]) -> Pipeline:
    """A replay run of the last `days` digest days, with the daily settings."""

    def pipeline(context: RunContext) -> None:
        settings = get_settings()
        today = context.started_at.astimezone(settings.scheduler.timezone).date()
        config = ReplayConfig().with_methods(settings.digest.ranking, settings.digest.deduplication)
        with settings_clients(context.sessions, config) as clients:
            run_replay(
                context,
                clients,
                today - timedelta(days=days - 1),
                exclude,
                config,
                REPLAY_WORKERS,
            )

    return pipeline
