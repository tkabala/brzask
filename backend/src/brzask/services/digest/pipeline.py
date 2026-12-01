"""The digest pipeline: pool → ranking → extraction → deduplication → selection → briefs."""

from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import date, tzinfo

from brzask import prompts
from brzask.clients.embeddings import Embedder
from brzask.clients.extractors import build_chain
from brzask.clients.extractors.adapters import PAGE_TIMEOUT
from brzask.clients.feeds import FeedFetcher
from brzask.clients.http import new_client, public_client
from brzask.clients.judge import Judge, build_judge
from brzask.clients.llm import LLMClient
from brzask.config import get_settings
from brzask.config.settings import BudgetSettings
from brzask.db.models import RunKind
from brzask.log import get_logger
from brzask.prompts import Language
from brzask.repositories import ContentRepository, ProfileArticleRepository
from brzask.repositories.articles import DigestEntry
from brzask.services import briefs
from brzask.services.budget import check_budget
from brzask.services.digest.dedup import Deduplicated, deduplicate_candidates
from brzask.services.digest.extraction import (
    DocumentEmbedder,
    TextExtractor,
    content_kind,
    extract_and_embed,
)
from brzask.services.digest.pool import (
    Candidate,
    FeedReader,
    FetchedFeeds,
    fetch_feeds,
    profile_pool,
)
from brzask.services.digest.ranking import ChatModel, rank_candidates
from brzask.services.digest.selection import Pick, select_digest
from brzask.services.embeddings import active_model
from brzask.services.pause import paused_until
from brzask.services.profile_runs import for_each_profile, runnable_profiles
from brzask.services.runs import RunContext, SkipRunError, require_profile

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class DigestClients:
    feeds: FeedReader
    llm: ChatModel
    extractor: TextExtractor
    embedder: DocumentEmbedder
    language: Language
    timezone: tzinfo  # the digest date is the local date when the run starts
    judge: Judge | None = None  # ranks by composite score instead of the LLM when set
    dedup_judge: Judge | None = None  # decides same-day grey-zone pairs when set
    budget: BudgetSettings | None = None  # spending limits; over them ranking and dedup are cheap


def build_digest(context: RunContext, clients: DigestClients) -> None:
    """Fetch the feeds once, then build today's digest of every profile.

    Skipped when paused (unless forced). A profile that has today's digest is
    skipped, unless forced, keeping the fetched entries in its pool; the run is
    skipped before fetching when every profile has one. A forced run on a day
    that has a digest appends to it, numbering on from the last position. A
    dry run computes everything and writes nothing. One profile's failure is
    recorded in its stats and the others go on; the run fails only when all of
    them failed.
    """
    now = context.started_at
    day = now.astimezone(clients.timezone).date()
    context.stats["date"] = day.isoformat()
    with context.sessions.begin() as session:
        pause = paused_until(session, now)
        profiles = runnable_profiles(session, RunKind.DIGEST, context.only_profile_id)
        ids = [profile.id for profile in profiles]
        # A run for one profile leaves the others' feeds as their own runs need them.
        left_out = (
            [p.id for p in runnable_profiles(session, RunKind.DIGEST) if p.id not in ids]
            if context.only_profile_id is not None
            else []
        )
        languages = {profile.id: profile.language for profile in profiles}
        done = all(
            ProfileArticleRepository(session, profile_id).last_digest_position(day) is not None
            for profile_id in ids
        )
        session.expunge_all()
    if pause is not None and not context.force:
        raise SkipRunError(f"paused until {pause.isoformat()}")
    if not ids:
        raise SkipRunError("no profile to run")
    if done and not context.force:
        # Before the fetch: its validators would be stored with no pool to keep the entries.
        raise SkipRunError("today's digest already exists")
    fetched = fetch_feeds(context, clients.feeds, ids, left_out)

    def step(profile_context: RunContext) -> None:
        language = languages.get(require_profile(profile_context))
        profile_clients = (
            replace(clients, language=prompts.language(language)) if language else clients
        )
        build_profile_digest(profile_context, profile_clients, fetched, day)

    for_each_profile(context, profiles, step)


def build_profile_digest(
    context: RunContext, clients: DigestClients, fetched: FetchedFeeds, day: date
) -> None:
    """Today's digest of the context's profile, from the run's fetch.

    When a spending limit is reached (checked before each profile: the limit
    is for all of them together), the pool order replaces the ranking and
    duplicates are decided without the judge; selection still writes the 7.

    Once the digest is stored, the picks of today and yesterday that lack a
    brief in the profile's language get one (`briefs.write_missing`), unless
    the limit is reached. The briefs never fail the profile: its digest is
    already committed.
    """
    now = context.started_at
    profile_id = require_profile(context)
    with context.sessions.begin() as session:
        existing = ProfileArticleRepository(session, profile_id).last_digest_position(day)
        budget = (
            check_budget(session, now, clients.budget, clients.timezone)
            if clients.budget is not None
            else None
        )
    if existing is not None and not context.force:
        if not context.dry_run:
            # The feeds were fetched for the other profiles, and the next fetch is
            # conditional: the entries are kept in the pool, to be carried over.
            profile_pool(context, fetched)
        raise SkipRunError("today's digest already exists")
    over = False
    if budget is not None:
        over = budget.over
        context.stats["budget"] = budget.stats(
            ["ranking", "deduplication_judge", "briefs"] if over else []
        )
        if over:
            log.warning(
                "LLM budget reached; ranking, dedup judge and briefs skipped", reason=budget.reason
            )

    pool = profile_pool(context, fetched)
    if not pool:
        raise SkipRunError("no candidates")
    top = rank_candidates(
        context, pool, clients.llm, judge=None if over else clients.judge, pool_order=over
    )
    extracted = extract_and_embed(context, top, clients.extractor, clients.embedder)
    deduplicated = deduplicate_candidates(
        context, extracted, clients.embedder.model, judge=None if over else clients.dedup_judge
    )
    picks = select_digest(context, deduplicated.survivors, clients.llm, clients.language)

    if not context.dry_run:
        with context.sessions.begin() as session:
            articles = ProfileArticleRepository(session, profile_id)
            # Read again inside the writing transaction: a forced run appends.
            offset = articles.last_digest_position(day) or 0
            articles.mark_shown(day, [_entry(pick, offset) for pick in picks], shown_at=now)
            articles.mark_repeats(repeats(extracted, deduplicated, picks))
            contents = ContentRepository(session)
            for pick in picks:
                candidate = pick.candidate
                if candidate.article_id is not None and candidate.full_text:
                    contents.save(
                        candidate.article_id,
                        candidate.full_text,
                        content_kind(candidate.extracted_by),
                        candidate.extracted_by,
                    )
        if not over:
            _write_briefs(context, clients, day)


def _write_briefs(context: RunContext, clients: DigestClients, day: date) -> None:
    """The briefs stage, after the digest is stored; its errors are recorded, never raised."""
    try:
        briefs.write_missing(context, clients.llm, clients.language, day)
    except Exception as error:
        log.warning("briefs stage failed", error=f"{type(error).__name__}: {error}")
        # Keep the counts of the briefs written before the error.
        context.stats.setdefault("briefs", {})["error"] = f"{type(error).__name__}: {error}"


def run_digest(context: RunContext) -> None:
    """The digest with clients built from the settings, embedding with the active model."""
    settings = get_settings()
    with context.sessions.begin() as session:
        model = active_model(session, settings.embedding.model)
    if model != settings.embedding.model:
        log.warning(
            "EMBEDDING_MODEL differs from the active model; using the active one "
            "(brzask reembed switches models)",
            configured=settings.embedding.model,
            active=model,
        )
    with ExitStack() as stack:
        feeds = FeedFetcher.from_settings(settings.fetch)
        stack.callback(feeds.close)
        proxy = settings.fetch.proxy_target()
        pages = public_client(PAGE_TIMEOUT, settings.fetch.allowed_private_networks, proxy=proxy)
        stack.callback(pages.close)
        services = new_client(PAGE_TIMEOUT)
        stack.callback(services.close)
        llm = LLMClient.from_settings(settings.llm)
        stack.callback(llm.client.close)
        embedder = Embedder.from_settings(settings, model)
        stack.callback(embedder.client.close)
        digest = settings.digest
        judge = None
        if "judge" in (digest.ranking, digest.deduplication):
            judge = build_judge(settings)
            stack.callback(judge.close)
        build_digest(
            context,
            DigestClients(
                feeds=feeds,
                llm=llm,
                extractor=build_chain(settings.extractors, pages, services, proxy),
                embedder=embedder,
                language=prompts.language(settings.digest.language),
                timezone=settings.scheduler.timezone,
                judge=judge if digest.ranking == "judge" else None,
                dedup_judge=judge if digest.deduplication == "judge" else None,
                budget=settings.budget,
            ),
        )


def repeats(
    candidates: Sequence[Candidate], deduplicated: Deduplicated, picks: Sequence[Pick]
) -> list[int]:
    """Article IDs of the candidates dropped as repeats of articles shown by now.

    That is every cross-day drop, and a same-day drop whose kept duplicate is
    in today's digest; when the kept one is not picked, the drop stays a
    candidate for later days. Without the mark they stay in the pool for the
    carry-over week, and a repeat that ranks high takes a top slot again every
    day (a daily roundup was dropped as a same-day duplicate two days running).
    """
    picked = {pick.candidate.link for pick in picks}
    links = {
        drop.link
        for drop in deduplicated.drops
        if drop.reason == "cross_day" or drop.duplicate_of in picked
    }
    return [c.article_id for c in candidates if c.link in links and c.article_id is not None]


def _entry(pick: Pick, offset: int) -> DigestEntry:
    if pick.candidate.article_id is None:  # every candidate is stored outside a dry run
        raise RuntimeError(f"{pick.candidate.link} was picked but never stored")
    return DigestEntry(
        article_id=pick.candidate.article_id,
        position=offset + pick.position,
        title=pick.title,
        summary=pick.summary,
        why_it_matters=pick.why_it_matters,
        topic=pick.topic,
    )
