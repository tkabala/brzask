"""Adding, muting, enabling and moving sources."""

from collections.abc import Collection, Sequence
from datetime import datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from brzask.clients.feed_finder import FoundFeed, without_feeds
from brzask.clients.http import AddressNotAllowedError
from brzask.db.models import (
    ChangeStatus,
    Profile,
    Source,
    SourceHealth,
    SourceKind,
    SourceOrigin,
    SourceStatus,
    Subscription,
    SubscriptionStatus,
)
from brzask.log import get_logger
from brzask.repositories import ChangeRepository, SourceRepository, SubscriptionRepository
from brzask.repositories.sources import SourceStats
from brzask.services.errors import ConflictError, NotFoundError, ServiceError
from brzask.services.refs import as_id

log = get_logger(__name__)


class SiteFeedFinder(Protocol):
    """Finds the feed of a site from any of its pages (`FeedFinder`)."""

    def find(self, url: str) -> FoundFeed | None: ...


# The window of the per-source counts shown next to each source.
RECENT = timedelta(days=30)


def is_release_feed(url: str) -> bool:
    """GitHub release feeds (`.../<owner>/<repo>/releases.atom`) carry release notes."""
    return urlsplit(url).path.rstrip("/").endswith("/releases.atom")


def default_name(url: str) -> str:
    """A readable name from the feed URL: its host without `www.`.

    Release feeds keep the project path (`github.com/<owner>/<repo>`), since
    many of them share one host.
    """
    parts = urlsplit(url)
    host = (parts.hostname or url).removeprefix("www.")
    if is_release_feed(url):
        project = parts.path.rstrip("/").removesuffix("/releases.atom")
        return f"{host}{project}"
    return host


def name_from_feed(url: str, title: str | None) -> str:
    """The feed's title, or the name `default_name` gives.

    Release feeds are named after their project, which tells them apart
    better; a numeric title would read as an ID, so the host names it instead.
    """
    feed_title = "" if is_release_feed(url) else (title or "").strip()
    return (feed_title if as_id(feed_title) is None else "") or default_name(url)


def unique_name(session: Session, name: str, url: str) -> str:
    """`name`, or `name (host)`, or `name (2)`, ...: the first not taken, ignoring case."""
    sources = SourceRepository(session)
    host = urlsplit(url).hostname or ""
    tried = [name, f"{name} ({host.removeprefix('www.')})"] if host else [name]
    for candidate in tried:
        if sources.get_by_name(candidate) is None:
            return candidate
    number = 2
    while sources.get_by_name(f"{name} ({number})") is not None:
        number += 1
    return f"{name} ({number})"


_PROPOSAL_ACTIONS = {
    SubscriptionStatus.ACTIVE: "source.add",
    SubscriptionStatus.PENDING: "source.propose",
    SubscriptionStatus.REJECTED: "source.reject",
}


def propose_source(
    session: Session,
    profile_id: int,
    found: FoundFeed,
    *,
    status: SubscriptionStatus,
    origin: SourceOrigin,
    actor: str,
    origin_detail: str | None = None,
    note: str | None = None,
    name: str | None = None,
    revive: bool = True,
) -> Subscription | None:
    """Subscribe a profile to a feed a pipeline found; None when it already has one.

    A feed new to the catalogue is added under a free name first; `name` is
    one a person chose (in an imported file) and wins over the one the feed
    gives, but a number would read as an ID, so it is not used. A subscription
    counts whatever its status, so a feed rejected in a profile is never
    proposed to it again. An active subscription to a dead feed revives it,
    unless `revive` is False (a member's: only admins bring a dead feed back).
    """
    subscriptions = SubscriptionRepository(session, profile_id)
    source = catalogue_source(
        session,
        profile_id,
        found.url,
        actor=actor,
        site_url=found.site_url,
        title=found.title,
        name=name,
    )
    if source is None or subscriptions.get(source.id) is not None:
        return None
    subscription = subscriptions.add(
        source.id, status, origin, origin_detail=origin_detail, note=note
    )
    if subscription is None:  # subscribed by another process since the check above
        return None
    revived = revive and status is SubscriptionStatus.ACTIVE and source.status is SourceHealth.DEAD
    dead_note = source.health_note
    if revived:
        _revive(session, source)  # read from now on, as when a person enables it
    ChangeRepository(session).record(
        actor=actor,
        action=_PROPOSAL_ACTIONS.get(status, f"source.{status.value}"),
        entity_type="source",
        entity_id=str(source.id),
        status=ChangeStatus.APPLIED,
        before={"dead_note": dead_note} if revived else None,
        after={"name": source.name, "url": source.url, "status": status.value}
        | ({"revived": True} if revived else {}),
        reason=note,
        profile_id=profile_id,
    )
    return subscription


def catalogue_source(
    session: Session,
    profile_id: int,
    url: str,
    *,
    actor: str,
    site_url: str | None = None,
    title: str | None = None,
    name: str | None = None,
) -> Source | None:
    """The catalogue's source for the feed `url`, added under a free name when new.

    None only when another process added the same URL at the same moment.
    """
    sources = SourceRepository(session)
    known = sources.get_by_url(url)
    if known is not None:
        return known
    chosen = (name or "").strip()
    base = chosen if chosen and as_id(chosen) is None else name_from_feed(url, title)
    source = sources.add(
        name=unique_name(session, base, url),
        url=url,
        kind=SourceKind.RELEASE if is_release_feed(url) else SourceKind.FEED,
        site_url=site_url,
        added_by=_user_of(session, profile_id),
    )
    return source or sources.get_by_url(url)


def find_source(session: Session, ref: str) -> Source:
    """A catalogue source by ID, feed URL or name (ignoring case)."""
    sources = SourceRepository(session)
    source_id = as_id(ref)
    source = (
        sources.get(source_id)
        if source_id is not None
        else sources.get_by_url(ref) or sources.get_by_name(ref)
    )
    if source is None:
        raise NotFoundError(f"no source {ref!r}")
    return source


def find_subscription(session: Session, profile_id: int, ref: str) -> Subscription:
    """The profile's subscription to the source `ref` (ID, feed URL or name)."""
    try:
        source = find_source(session, ref)
    except NotFoundError:
        source = None
    subscription = (
        SubscriptionRepository(session, profile_id).get(source.id) if source is not None else None
    )
    if subscription is None:
        raise NotFoundError(f"no source {ref!r}")
    return subscription


def list_sources(
    session: Session, profile_id: int, *statuses: SourceStatus
) -> Sequence[Subscription]:
    """The profile's subscriptions by source name, or only those with one of `statuses`."""
    return SubscriptionRepository(session, profile_id).find(*statuses)


def page_sources(
    session: Session,
    profile_id: int,
    limit: int,
    statuses: Collection[SourceStatus] = (),
    after: tuple[str, int] | None = None,
) -> Sequence[Subscription]:
    """Subscriptions by source name, `limit` at a time; `after` is the (name, id) of the
    last one seen."""
    return SubscriptionRepository(session, profile_id).page(limit, statuses, after)


def get_source(session: Session, source_id: int) -> Source:
    source = SourceRepository(session).get(source_id)
    if source is None:
        raise NotFoundError(f"no source {source_id}")
    return source


def get_subscription(session: Session, profile_id: int, source_id: int) -> Subscription:
    subscription = SubscriptionRepository(session, profile_id).get(source_id)
    if subscription is None:
        raise NotFoundError(f"no source {source_id}")
    return subscription


def recent_stats(
    session: Session, profile_id: int, now: datetime, source_ids: Collection[int]
) -> dict[int, SourceStats]:
    """What the sources `source_ids` produced over the last `RECENT` days, as the profile
    saw it."""
    return SourceRepository(session).stats(now - RECENT, source_ids, profile_id=profile_id)


def ensure_unknown(session: Session, profile_id: int, url: str) -> None:
    """Raise when the profile already has a subscription to `url`, whatever its status."""
    known = SourceRepository(session).get_by_url(url)
    if known is None:
        return
    subscription = SubscriptionRepository(session, profile_id).get(known.id)
    if subscription is not None:
        raise ConflictError(f"{url} is already a source ({subscription.view_status.value})")


def find_feed(finder: SiteFeedFinder, url: str) -> FoundFeed:
    """The feed of the site `url` belongs to; `url` may be the feed itself or any page."""
    if reason := without_feeds(url):
        raise NotFoundError(f"{reason}: {url}")
    try:
        found = finder.find(url)
    except AddressNotAllowedError as error:
        address = str(error).removesuffix(" (ALLOWED_PRIVATE_NETWORKS)")
        raise NotFoundError(
            f"{url}: {address}; list its network in ALLOWED_PRIVATE_NETWORKS "
            "to follow a feed on your own network"
        ) from error
    if found is None:
        raise NotFoundError(f"no RSS or Atom feed found for {url}")
    return found


def add_source(
    session: Session,
    profile_id: int,
    url: str,
    *,
    actor: str,
    name: str | None = None,
    title: str | None = None,
    site_url: str | None = None,
    revive: bool = True,
) -> Subscription:
    """Subscribe the profile to a feed by its URL; it is read from the next digest on.

    A dead feed is fetched again for everyone, unless `revive` is False (a
    member's subscription: only admins bring a dead feed back); it then stays
    dead until an admin marks it working.

    A feed already in the catalogue keeps its name. A new one gets `name`, or
    the feed's `title`, or the host; release feeds are named after their
    project instead, which tells them apart better.
    """
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ServiceError(f"not an http(s) URL: {url!r}")
    sources = SourceRepository(session)
    ensure_unknown(session, profile_id, url)
    source = sources.get_by_url(url)
    if source is None:
        name = (name or "").strip()
        if as_id(name) is not None:
            raise ServiceError(f"a source name cannot be a number ({name}); it would read as an ID")
        name = name or name_from_feed(url, title)
        if sources.get_by_name(name) is not None:
            raise ConflictError(f"a source named {name!r} already exists; choose another name")
        source = sources.add(
            name=name,
            url=url,
            kind=SourceKind.RELEASE if is_release_feed(url) else SourceKind.FEED,
            site_url=site_url,
            added_by=_user_of(session, profile_id),
        )
        if source is None:  # added by another process since the checks above
            if sources.get_by_url(url) is not None:
                raise ConflictError(f"{url} is already a source")
            raise ConflictError(f"a source named {name!r} already exists; choose another name")
    subscription = SubscriptionRepository(session, profile_id).add(
        source.id, SubscriptionStatus.ACTIVE, SourceOrigin.MANUAL
    )
    if subscription is None:
        raise ConflictError(f"{url} is already a source")
    revived = revive and source.status is SourceHealth.DEAD
    dead_note = source.health_note
    if revived:
        _revive(session, source)
    ChangeRepository(session).record(
        actor=actor,
        action="source.add",
        entity_type="source",
        entity_id=str(source.id),
        status=ChangeStatus.APPLIED,
        # An undo marks a revived feed dead again, with the note it had.
        before={"dead_note": dead_note} if revived else None,
        after={
            "name": source.name,
            "url": source.url,
            "kind": source.kind.value,
            "site_url": source.site_url,
        }
        | ({"revived": True} if revived else {}),
        reason="the feed was dead; it is fetched again" if revived else None,
        profile_id=profile_id,
    )
    return subscription


def _user_of(session: Session, profile_id: int) -> int | None:
    profile = session.get(Profile, profile_id)
    return profile.user_id if profile is not None else None


def rename_source(session: Session, source: Source, name: str, *, actor: str) -> bool:
    """Give a source another name, unique ignoring case. False when it already had it."""
    name = name.strip()
    if not name:
        raise ServiceError("a source name must not be empty")
    if as_id(name) is not None:
        raise ServiceError(f"a source name cannot be a number ({name}); it would read as an ID")
    if name == source.name:
        return False
    other = SourceRepository(session).get_by_name(name)
    if other is not None and other.id != source.id:
        raise ConflictError(f"a source named {name!r} already exists; choose another name")
    before = source.name
    source.name = name
    session.flush()
    ChangeRepository(session).record(
        actor=actor,
        action="source.rename",
        entity_type="source",
        entity_id=str(source.id),
        status=ChangeStatus.APPLIED,
        before={"name": before},
        after={"name": name},
    )
    return True


def set_note(session: Session, subscription: Subscription, note: str | None, *, actor: str) -> bool:
    """Replace a subscription's note; blank clears it. False when it already had that note."""
    note = (note or "").strip() or None
    if note == subscription.note:
        return False
    before = subscription.note
    subscription.note = note
    session.flush()
    ChangeRepository(session).record(
        actor=actor,
        action="source.note",
        entity_type="source",
        entity_id=str(subscription.source_id),
        status=ChangeStatus.APPLIED,
        before={"note": before},
        after={"note": note},
        profile_id=subscription.profile_id,
    )
    return True


def move_source(session: Session, source: Source, url: str, *, actor: str) -> bool:
    """Point a source at the URL its feed moved to for good. False when nothing changed.

    Keeping the old URL would let discovery add the new one as a second source
    of the same feed. A source no profile reads that holds the new URL (often
    the duplicate discovery added, then muted) is merged into this one: its
    articles and subscriptions move here and its row goes. When a profile reads
    both, both stay, and a person decides which to keep.
    """
    if url == source.url:
        return False
    sources = SourceRepository(session)
    other = sources.get_by_url(url)
    if other is not None and other.id == source.id:
        other = None  # the same feed in another case (`/r/Python` → `/r/python`)
    if other is not None and sources.subscribers([other.id]):
        log.warning("source moved to a followed feed", source=source.id, other=other.id, url=url)
        return False
    before: dict[str, Any] = {"url": source.url}
    reason = "the feed redirects here permanently"
    if other is not None:
        merged = {"id": other.id, "name": other.name}
        articles = sources.absorb(source, other)
        before["merged"] = merged
        reason += f"; merged source {merged['name']!r} ({articles} articles)"
    source.url = url
    session.flush()
    ChangeRepository(session).record(
        actor=actor,
        action="source.move",
        entity_type="source",
        entity_id=str(source.id),
        status=ChangeStatus.APPLIED,
        before=before,
        after={"url": url},
        reason=reason,
    )
    return True


def mute_source(
    session: Session, profile_id: int, ref: str, *, actor: str, reason: str | None = None
) -> bool:
    """Stop reading a source in the profile. False when it was already muted."""
    return change_status(
        session,
        find_subscription(session, profile_id, ref),
        SubscriptionStatus.MUTED,
        actor=actor,
        reason=reason,
    )


def enable_source(session: Session, profile_id: int, ref: str, *, actor: str) -> bool:
    """Read a source again in the profile, whatever its status. False when nothing changed.

    A dead feed is revived for everyone, and its fetch failures are
    forgotten, so it gets the full grace period again before the review can
    mark it dead.
    """
    return change_status(
        session,
        find_subscription(session, profile_id, ref),
        SubscriptionStatus.ACTIVE,
        actor=actor,
    )


_STATUS_ACTIONS = {
    SubscriptionStatus.MUTED: "source.mute",
    SubscriptionStatus.ACTIVE: "source.enable",
    # The same action as discovery's rejections, so one filter finds both.
    SubscriptionStatus.REJECTED: "source.reject",
}


def change_status(
    session: Session,
    subscription: Subscription,
    status: SubscriptionStatus,
    *,
    actor: str,
    reason: str | None = None,
    revive: bool = True,
) -> bool:
    """Set a subscription's status and record the change. False when nothing changed.

    Enabling a subscription to a dead feed revives the feed in the catalogue,
    unless `revive` is False (a member's: only admins bring a dead feed back).
    """
    source = subscription.source
    dead = source.status is SourceHealth.DEAD
    revive = revive and status is SubscriptionStatus.ACTIVE and dead
    before = subscription.status
    if before is status and not revive:
        return False
    logged_before: dict[str, Any] = {"status": before.value, "note": subscription.note}
    SubscriptionRepository(session, subscription.profile_id).set_status(
        subscription, status, reason
    )
    after: dict[str, Any] = {"status": status.value}
    if revive:
        logged_before["dead_note"] = source.health_note  # given back by an undo
        _revive(session, source)
        after["revived"] = True  # the dead feed is fetched again, for every profile
    elif status is SubscriptionStatus.ACTIVE and not dead:
        # Enabling forgets past failures, so the feed gets the full grace period
        # again before the review can mark it dead.
        SourceRepository(session).reset_fetch_health(source)
    ChangeRepository(session).record(
        actor=actor,
        action=_STATUS_ACTIONS.get(status, f"source.{status.value}"),
        entity_type="source",
        entity_id=str(subscription.source_id),
        status=ChangeStatus.APPLIED,
        before=logged_before,
        after=after,
        reason=reason,
        profile_id=subscription.profile_id,
    )
    return True


def mark_dead(session: Session, source: Source, *, actor: str, note: str | None = None) -> bool:
    """Mark a feed of the catalogue dead: no profile reads it. False when it already was."""
    if source.status is SourceHealth.DEAD:
        return False
    before_note = source.health_note
    SourceRepository(session).set_health(source, SourceHealth.DEAD, note)
    ChangeRepository(session).record(
        actor=actor,
        action="source.dead",
        entity_type="source",
        entity_id=str(source.id),
        status=ChangeStatus.APPLIED,
        before={"status": SourceHealth.ACTIVE.value, "note": before_note},
        after={"status": SourceHealth.DEAD.value},
        reason=note,
    )
    return True


def mark_alive(session: Session, source: Source, *, actor: str) -> bool:
    """Fetch a dead feed again, its failures forgotten. False when it was not dead."""
    if source.status is not SourceHealth.DEAD:
        return False
    before_note = source.health_note
    _revive(session, source)
    ChangeRepository(session).record(
        actor=actor,
        action="source.alive",
        entity_type="source",
        entity_id=str(source.id),
        status=ChangeStatus.APPLIED,
        before={"status": SourceHealth.DEAD.value, "note": before_note},
        after={"status": SourceHealth.ACTIVE.value},
    )
    return True


def _revive(session: Session, source: Source) -> None:
    """Fetch a dead feed again; its past failures are forgotten (a full grace period)."""
    sources = SourceRepository(session)
    sources.set_health(source, SourceHealth.ACTIVE)
    sources.reset_fetch_health(source)
