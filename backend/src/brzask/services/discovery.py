"""Discovery: new sources from a web search per interest, vetted by a judge.

For each active interest the web search proposes sites; each is resolved to a
feed (blog, YouTube channel, GitHub releases), feeds whose dated items are
all old are dropped, and the judge scores the rest on what they actually publish: how
regularly it serves an interest, and how much of it is substance rather than
marketing. Code turns the two scores into a status:

  enabled at once     fit >= 2 of 3 and substance >= 1.5 of 2,
  rejected            fit < 1: it does not serve the interests (never proposed again),
  pending             anything else, such as a relevant feed full of sponsor
                      posts, for a person to decide.

A missing verdict leaves the feed pending: nothing is enabled or rejected on
no evidence. Two kinds of feed are rejected without the judge, as copies of a
source already known: a GitHub fork is replaced by its parent first, and a feed
whose recent items are mostly one known source's articles (the same blog on
another URL, a mirror of release notes) is stored as rejected, naming that source;
a copy of a working feed only other profiles read proposes that feed instead.
"""

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any, Protocol
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from brzask import prompts
from brzask.clients.feed_finder import FeedFinder, FoundFeed
from brzask.clients.feeds import FeedEntry, FeedFetcher
from brzask.clients.http import AddressNotAllowedError
from brzask.clients.judge import Judge, JudgeError, Score, build_judge
from brzask.clients.usage import UsageMeter
from brzask.clients.web_search import WebSearch, WebSearchError, build_web_search
from brzask.concurrency import ContextThreadPoolExecutor
from brzask.config import get_settings
from brzask.config.settings import BudgetSettings
from brzask.db.models import RunKind, SourceHealth, SourceOrigin, SubscriptionStatus
from brzask.log import get_logger
from brzask.repositories import ArticleRepository, SourceRepository, SubscriptionRepository
from brzask.services.budget import check_budget
from brzask.services.digest.ranking import interest_context
from brzask.services.profile_runs import for_each_profile, runnable_profiles
from brzask.services.runs import RunContext, SkipRunError, require_profile
from brzask.services.sources import propose_source
from brzask.services.visited import FindsFeeds, known_hosts
from brzask.urls import feed_key, host_matches, host_of, item_key

log = get_logger(__name__)

ACTOR = "pipeline:discovery"

# Results asked of the web search per interest.
SEARCH_RESULTS = 10
# Newest feed items sampled, and how many of them the judge sees.
SAMPLE_ITEMS = 10
SAMPLE_IN_PROMPT = 8
# Characters of each sampled item's summary the judge sees.
SNIPPET_CHARS = 200
# A feed with no item this recent is not worth judging.
RECENT_WINDOW = timedelta(days=60)
# Sites resolved to feeds, and feeds judged, at once.
WORKERS = 5

QUESTIONS: dict[str, Score] = {
    "interest_fit": Score(
        "How regularly do the items in `feed.recent_items` serve the reader's interests "
        "(`reader.interests`)? An interest's notes are the reader's own words and outrank "
        "its keywords. Judge the feed by its items and its own title, never by the name it "
        "was proposed under (`feed.proposed_as`), which came from a web search and is "
        "sometimes wrong.",
        [
            "Never: its items serve none of the interests",
            "Now and then, among mostly unrelated items",
            "Often: a good share of its items serve an interest",
            "Mostly: the feed is focused on an interest",
        ],
    ),
    "substance": Score(
        "How much of `feed.recent_items` is substance (news, analysis, technical writing, "
        "release notes with real changes) rather than marketing, sponsor posts, SEO filler "
        "or announcements without content?",
        [
            "Mostly marketing, sponsor posts or filler",
            "Mixed",
            "Mostly substance",
        ],
    ),
}
# Scores (probability-weighted levels) a feed needs to be enabled without a person,
# and below which it is rejected. Compared on one real run of 16 feeds (2026-10-20)
# with a 0-10 LLM judge, Jev answering: the same four enabled, 12 of 16 statuses the
# same, and every difference a feed one of the two left pending, the other rejected.
ENABLE_FIT, ENABLE_SUBSTANCE = 2.0, 1.5
REJECT_FIT = 1.0

# A feed copies a known source when at least this many of its sampled items, and at
# least this share of them, are that source's articles, and they are at least this
# share of the source's own newest items too. Measured on one instance's 6,235
# articles (2026-11-02): no two different sources shared even 2 of one's 10 newest
# items, while four real copies (a blog under a second feed URL or host, a mirror of
# release notes, a fork's tags) shared 7-10 of their 10 sampled items, and 7-10 of
# the original's newest.
DUPLICATE_MIN_ITEMS = 3
DUPLICATE_MIN_SHARE = 1 / 3
# Known sources' articles compared against, by when they were first seen.
KNOWN_ITEMS_WINDOW = timedelta(days=365)

_WORD = re.compile(r"\w{4,}")


class FindsSourceFeeds(FindsFeeds, Protocol):
    """Finds feeds and sees through GitHub forks (`FeedFinder`)."""

    def upstream(self, found: FoundFeed) -> FoundFeed: ...


@dataclass(frozen=True, slots=True)
class Proposal:
    """A page the web search proposed for an interest."""

    url: str
    title: str
    reason: str
    interest: str


@dataclass(frozen=True, slots=True)
class Candidate:
    """A proposal resolved to a working feed, with what the judge needs."""

    proposal: Proposal
    feed: FoundFeed
    sample: list[FeedEntry]  # newest first
    # None when no sampled item has a date: some feeds (formula1.com) date
    # nothing, and the digest keeps undated entries, so such a feed is judged.
    recent_count: int | None
    latest: datetime | None
    name_mismatch: bool


@dataclass(frozen=True, slots=True)
class Verdict:
    candidate: Candidate
    status: SubscriptionStatus
    scores: dict[str, float] | None  # by question; None when the judge gave no verdict
    reason: str


def search_query(interest: dict[str, Any], *, conversational: bool) -> str:
    return prompts.render(
        "discovery_search",
        topic=interest["topic"],
        keywords=interest["keywords"],
        conversational=conversational,
    ).strip()


def unique_sites(proposed: Iterable[Proposal], known_sites: set[str]) -> list[Proposal]:
    """The first proposal per site, skipping sites a source already follows.

    A site's article pages all lead to the same feed, so one is enough. On
    YouTube and GitHub each channel or repository is a feed of its own, so
    there the channel or repository path counts instead of the host.
    """
    seen: set[str] = set()
    unique: list[Proposal] = []
    for proposal in proposed:
        key = _site_key(proposal.url)
        if not key or key in seen or ("/" not in key and key in known_sites):
            continue
        seen.add(key)
        unique.append(proposal)
    return unique


def name_mismatch(proposed: str, feed_title: str | None) -> bool:
    """True when the feed's own title shares no word (4+ letters) with the proposed name.

    Web search names are sometimes simply wrong, so the judge is told; one
    shared word is enough ("Claude Code Releases" vs "anthropics/claude-code").
    """
    proposed_words = set(_WORD.findall(proposed.lower()))
    feed_words = set(_WORD.findall((feed_title or "").lower()))
    return bool(proposed_words and feed_words) and not proposed_words & feed_words


def to_candidate(proposal: Proposal, feed: FoundFeed, now: datetime) -> Candidate:
    oldest = datetime.min.replace(tzinfo=UTC)
    sample = sorted(feed.entries, key=lambda e: e.published_at or oldest, reverse=True)
    sample = sample[:SAMPLE_ITEMS]
    dates = [entry.published_at for entry in sample if entry.published_at is not None]
    return Candidate(
        proposal=proposal,
        feed=feed,
        sample=sample,
        recent_count=(
            None if sample and not dates else sum(date >= now - RECENT_WINDOW for date in dates)
        ),
        latest=max(dates, default=None),
        name_mismatch=name_mismatch(proposal.title, feed.title),
    )


@dataclass(frozen=True, slots=True)
class KnownSource:
    """Item keys (`item_key`) of a known source's articles."""

    items: set[str]
    newest: set[str]  # its SAMPLE_ITEMS newest, the counterpart of a candidate's sample


def known_items(links: Iterable[tuple[int, str]]) -> dict[int, KnownSource]:
    """Known sources by ID, from (source ID, link) pairs newest first."""
    items: defaultdict[int, set[str]] = defaultdict(set)
    newest: defaultdict[int, list[str]] = defaultdict(list)
    for source_id, link in links:
        key = item_key(link)
        if key not in items[source_id] and len(newest[source_id]) < SAMPLE_ITEMS:
            newest[source_id].append(key)
        items[source_id].add(key)
    return {
        source_id: KnownSource(keys, set(newest[source_id])) for source_id, keys in items.items()
    }


def duplicate_of(candidate: Candidate, known: Mapping[int, KnownSource]) -> int | None:
    """The known source the candidate copies, if any.

    Its articles must make up most of the candidate's sample, and the
    candidate must carry a good part of that source's own newest items too:
    an aggregator links to other sites' posts, so without the second test a
    blog it often links to would pass for a copy of the aggregator.
    """
    sample = {item_key(entry.link) for entry in candidate.sample}
    needed = max(DUPLICATE_MIN_ITEMS, math.ceil(len(sample) * DUPLICATE_MIN_SHARE))
    best, most = None, 0
    for source_id, source in known.items():
        shared = len(sample & source.items)
        if shared < needed or shared <= most:
            continue
        if len(sample & source.newest) < math.ceil(len(source.newest) * DUPLICATE_MIN_SHARE):
            continue
        best, most = source_id, shared
    return best


def judge_state(candidate: Candidate, interests: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """What the judge reads about one feed."""
    c = candidate
    return {
        "reader": {"interests": [dict(interest) for interest in interests]},
        "feed": {
            "url": c.feed.url,
            "title": c.feed.title,
            "proposed_as": c.proposal.title or c.proposal.url,
            "title_differs_from_proposed_name": c.name_mismatch,
            "suggested_because": c.proposal.reason or None,
            "items": len(c.feed.entries),
            f"items_in_last_{RECENT_WINDOW.days}_days": c.recent_count,
            "latest": c.latest.date().isoformat() if c.latest else None,
            "recent_items": [
                {
                    "title": entry.title,
                    "date": entry.published_at.date().isoformat() if entry.published_at else None,
                    "summary": (entry.summary or "")[:SNIPPET_CHARS],
                }
                for entry in c.sample[:SAMPLE_IN_PROMPT]
            ],
        },
    }


def status_for(fit: float, substance: float) -> SubscriptionStatus:
    if fit >= ENABLE_FIT and substance >= ENABLE_SUBSTANCE:
        return SubscriptionStatus.ACTIVE
    if fit < REJECT_FIT:
        return SubscriptionStatus.REJECTED
    return SubscriptionStatus.PENDING


def judge_feed(
    candidate: Candidate,
    judge: Judge,
    interests: Sequence[dict[str, Any]],
    meter: UsageMeter | None = None,
) -> Verdict:
    """The judge's verdict on one feed; pending when it cannot give one."""
    try:
        judgement = judge.ask(
            judge_state(candidate, interests), QUESTIONS, purpose="discovery", meter=meter
        )
    except JudgeError as error:
        log.warning("feed not judged", url=candidate.feed.url, error=str(error))
        return Verdict(
            candidate, SubscriptionStatus.PENDING, None, "no usable verdict from the judge"
        )
    scores = {name: round(judgement.score(name).score, 2) for name in QUESTIONS}
    fit, substance = scores["interest_fit"], scores["substance"]
    reason = f"interest fit {fit:g}/3, substance {substance:g}/2"
    return Verdict(candidate, status_for(fit, substance), scores, reason)


def discover_sources(
    context: RunContext,
    search: WebSearch | None,
    finder: FindsSourceFeeds,
    judge: Judge,
    *,
    budget: BudgetSettings | None = None,
    timezone: tzinfo = UTC,
) -> None:
    """Search, resolve, sample and judge; store verdicts outside a dry run.

    Skipped when a spending limit is reached: nearly all of its cost is the
    web search, so there is no cheaper way to run it.
    """
    if search is None:
        raise SkipRunError("no web search configured (WEB_SEARCH)")
    now = context.started_at
    with context.sessions.begin() as session:
        state = check_budget(session, now, budget, timezone) if budget is not None else None
        profile_id = require_profile(context)
        interests = interest_context(session, profile_id)
        catalogue = SourceRepository(session).find()
        # What the profile already has, whatever its status, is never proposed again;
        # a feed only other profiles read is proposed from the catalogue.
        mine = [sub.source for sub in SubscriptionRepository(session, profile_id).find()]
        known_urls = {feed_key(source.url) for source in mine}
        known_sites = known_hosts([s.url for s in mine] + [s.site_url for s in mine])
        read = SourceRepository(session).subscribers([source.id for source in catalogue])
        working = {
            source.id: FoundFeed(source.url, source.name, source.site_url or source.url)
            for source in catalogue
            if source.id in read and source.status is SourceHealth.ACTIVE
        }
        in_catalogue = {feed_key(found.url) for found in working.values()}
        mine_ids = {source.id for source in mine}
        # A feed of the catalogue nobody reads is judged like a new one, not as a copy
        # of itself.
        catalogue_ids = {feed_key(source.url): source.id for source in catalogue}
        names = {source.id: source.name for source in catalogue}
        known = known_items(ArticleRepository(session).links_by_source(now - KNOWN_ITEMS_WINDOW))
    if not interests:
        raise SkipRunError("no active interests")
    if state is not None:
        context.stats["budget"] = state.stats(["discovery"] if state.over else [])
        if state.reason is not None:
            raise SkipRunError(state.reason)

    proposed: list[Proposal] = []
    failed_searches: list[str] = []
    with context.stage("search"):
        for interest in interests:
            query = search_query(interest, conversational=search.name == "llm-online")
            try:
                results = search.search(query, limit=SEARCH_RESULTS, meter=context.usage)
            except WebSearchError as error:
                # One interest's failed search must not cost the others.
                log.warning("web search failed", interest=interest["topic"], error=str(error))
                failed_searches.append(interest["topic"])
                continue
            proposed.extend(Proposal(r.url, r.title, r.snippet, interest["topic"]) for r in results)
    proposed = unique_sites(proposed, known_sites)

    with context.stage("resolve"), ContextThreadPoolExecutor(max_workers=WORKERS) as pool:
        found = list(pool.map(lambda p: _resolve(finder, p.url), proposed))
    candidates: list[Candidate] = []
    from_catalogue: list[Candidate] = []
    feed_urls = set(known_urls)
    for proposal, feed in zip(proposed, found, strict=True):
        # The same feed can come back for two proposals, or be a source already.
        if feed is not None and feed_key(feed.url) not in feed_urls:
            feed_urls.add(feed_key(feed.url))
            candidate = to_candidate(proposal, feed, now)
            # Another profile reads a working feed: judged by its readers already, so
            # only proposed.
            group = from_catalogue if feed_key(feed.url) in in_catalogue else candidates
            group.append(candidate)
    active: list[Candidate] = []
    copies: list[Verdict] = []
    for candidate in (c for c in candidates if c.recent_count != 0):
        itself = catalogue_ids.get(feed_key(candidate.feed.url))
        others = known if itself is None else {k: v for k, v in known.items() if k != itself}
        source_id = duplicate_of(candidate, others)
        if source_id is None:
            active.append(candidate)
            continue
        original = working.get(source_id) if source_id not in mine_ids else None
        if original is not None:
            # A copy of a working feed only other profiles read: that feed is what
            # to propose; rejecting the copy would hide both from this profile.
            if feed_key(original.url) not in feed_urls:
                feed_urls.add(feed_key(original.url))
                from_catalogue.append(to_candidate(candidate.proposal, original, now))
            continue
        reason = f"same items as source {source_id} ({names.get(source_id, 'unknown')})"
        log.info("feed copies a known source", url=candidate.feed.url, source_id=source_id)
        copies.append(Verdict(candidate, SubscriptionStatus.REJECTED, None, reason))

    with context.stage("judge"), ContextThreadPoolExecutor(max_workers=WORKERS) as pool:
        verdicts = list(pool.map(lambda c: judge_feed(c, judge, interests, context.usage), active))
    if verdicts and all(verdict.scores is None for verdict in verdicts):
        # An unusable judge would store every feed as pending, and pending feeds
        # are never proposed again; failing the run keeps them for the next one.
        raise JudgeError(f"no verdict for any of {len(verdicts)} feeds")

    if not context.dry_run:
        with context.sessions.begin() as session:
            for verdict in verdicts:
                _store(
                    session, profile_id, verdict, search.name, f"discovery judge: {verdict.reason}"
                )
            for verdict in copies:
                _store(session, profile_id, verdict, search.name, f"discovery: {verdict.reason}")
            for candidate in from_catalogue:
                propose_source(
                    session,
                    profile_id,
                    candidate.feed,
                    status=SubscriptionStatus.PENDING,
                    origin=SourceOrigin.DISCOVERY,
                    actor=ACTOR,
                    origin_detail=f"catalogue: {candidate.proposal.interest}",
                    note="discovery: another profile reads this feed",
                )

    context.stats.update(
        {
            "interests": len(interests),
            "failed_searches": failed_searches,
            "proposed": len(proposed),
            "resolved": len(candidates),
            "from_catalogue": [c.feed.url for c in from_catalogue],
            "inactive": [c.feed.url for c in candidates if c.recent_count == 0],
            "duplicates": [{"url": v.candidate.feed.url, "reason": v.reason} for v in copies],
            "judged": len(verdicts),
            **{
                status.value: [
                    {"url": v.candidate.feed.url, "scores": v.scores}
                    for v in verdicts
                    if v.status is status
                ]
                for status in (
                    SubscriptionStatus.ACTIVE,
                    SubscriptionStatus.PENDING,
                    SubscriptionStatus.REJECTED,
                )
            },
        }
    )
    log.info(
        "discovery finished",
        proposed=len(proposed),
        resolved=len(candidates),
        judged=len(verdicts),
    )


def run_discovery(context: RunContext) -> None:
    """Discovery with clients built from the settings."""
    settings = get_settings()
    finder = FeedFinder(FeedFetcher.from_settings(settings.fetch))
    judge = build_judge(settings)
    search = build_web_search(settings)
    with context.sessions.begin() as session:
        profiles = runnable_profiles(session, RunKind.DISCOVERY, context.only_profile_id)
        session.expunge_all()
    try:
        for_each_profile(
            context,
            profiles,
            lambda child: discover_sources(
                child,
                search,
                finder,
                judge,
                budget=settings.budget,
                timezone=settings.scheduler.timezone,
            ),
        )
    finally:
        finder.close()
        judge.close()
        if search is not None:
            search.close()


def _resolve(finder: FindsSourceFeeds, url: str) -> FoundFeed | None:
    try:
        found = finder.find(url)
    except AddressNotAllowedError as error:
        log.info("site not fetched", url=url, reason=str(error))
        return None
    return finder.upstream(found) if found is not None else None


def _store(session: Session, profile_id: int, verdict: Verdict, adapter: str, note: str) -> None:
    candidate = verdict.candidate
    propose_source(
        session,
        profile_id,
        candidate.feed,
        status=verdict.status,
        origin=SourceOrigin.DISCOVERY,
        actor=ACTOR,
        # Which search found it and for which interest, for source survival stats.
        origin_detail=f"{adapter}: {candidate.proposal.interest}",
        note=note,
    )


def _site_key(url: str) -> str:
    """What identifies a proposal's feed: the host, or the channel/repository path."""
    host = host_of(url)
    if not host:
        return ""
    if host == "github.com" or host_matches(host, "youtube.com"):
        segments = [s for s in urlsplit(url).path.split("/") if s][:2]
        return "/".join([host, *segments])
    return host
