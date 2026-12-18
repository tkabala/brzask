"""Notifications: "digest ready" once a day and "pipeline failed". Nothing else.

Messages go through Apprise to every URL in NOTIFY_URLS. Which runs send one
is decided by `message_after_run`; dry, skipped and interrupted runs never do,
and a forced second digest of the same day does not either. Sending never
raises: a service that is down only costs a warning in the log.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from sqlalchemy.orm import Session

from brzask.clients.apprise_log import quiet_apprise
from brzask.config.settings import NotificationSettings
from brzask.db.models import DeepDiveStatus, Profile, Run, RunKind, RunStatus
from brzask.log import get_logger
from brzask.repositories import DeepDiveRepository, ProfileArticleRepository, RunRepository
from brzask.services.digests import digest_for, profile_entry
from brzask.services.profiles import default_profile

log = get_logger(__name__)

ERROR_CHARS = 300  # enough for the exception line; the run row keeps all of it


@dataclass(frozen=True, slots=True)
class Message:
    title: str
    body: str


TEST_MESSAGE = Message("brzask: test notification", "If you can read this, notifications work.")


class Notifier(Protocol):
    def send(self, message: Message) -> bool:
        """Send to every target; False when any of them failed. Never raises."""
        ...


class AppriseNotifier:
    """Sends to Apprise URLs; logs a failure by service name, never by URL."""

    def __init__(self, targets: Sequence[str]) -> None:
        # Imported here: loading Apprise's plugins takes most of a second.
        from apprise import Apprise

        self._apprise = Apprise()
        # Each target's place in NOTIFY_URLS and service, by Apprise's id for its URL.
        self._entries: dict[str, tuple[int, str]] = {}
        with quiet_apprise():
            for position, target in enumerate(targets, start=1):
                server = Apprise.instantiate(target, suppress_exceptions=True)
                if server is None:
                    continue  # the settings refuse such a URL already
                self._apprise.add(server)
                url_id = server.url_id()  # type: ignore[no-untyped-call]  # untyped in Apprise
                self._entries[str(url_id)] = (position, str(server.service_name))

    def send(self, message: Message) -> bool:
        from apprise import AppriseResultStatus, NotifyFormat

        try:
            with quiet_apprise():
                result = self._apprise.notify(
                    body=message.body, title=message.title, body_format=NotifyFormat.TEXT
                )
        except Exception as error:
            log.warning("notification not sent", error=type(error).__name__)
            return False
        if result:
            return True
        # Which entries failed, by place and service: Apprise's reasons quote the URLs.
        failed = [
            {
                "entry": self._entries.get(item.url_id or "", (0, ""))[0],
                "service": item.name,
                "status": item.status.name.lower(),
            }
            for item in result.results
            if item.status is not AppriseResultStatus.SUCCESS
        ]
        log.warning("notification not sent", failed=sorted(failed, key=lambda f: f["entry"]))
        return False


def notifier_from_settings(settings: NotificationSettings) -> Notifier | None:
    """A notifier for NOTIFY_URLS; None when notifications are off."""
    return AppriseNotifier(settings.targets) if settings.targets else None


def digest_ready_message(titles: Sequence[str], public_url: str | None) -> Message:
    count = len(titles)
    title = f"brzask: today's {count} {'is' if count == 1 else 'are'} ready"
    body = "\n".join(f"{n}. {text}" for n, text in enumerate(titles, start=1))
    if public_url:
        body += f"\n\n{public_url}"
    return Message(title, body)


def run_failed_message(
    kind: RunKind, run_id: uuid.UUID, error: str | None, public_url: str | None
) -> Message:
    text = error or "no error recorded"
    if len(text) > ERROR_CHARS:
        text = text[: ERROR_CHARS - 1] + "…"
    lines = [text, f"run {run_id}"]
    if public_url:
        lines.append(f"{public_url}status")
    return Message(f"brzask: {kind.value} run failed", "\n".join(lines))


def deep_dive_ready_message(
    title: str, public_url: str | None, dive_id: int, *, profile: str = "main"
) -> Message | None:
    """A finished deep dive, linked in its profile; None without a public URL to link to."""
    if not public_url:
        return None
    return Message(f"Deep dive ready: {title}", f"{public_url}p/{profile}/deep-dives/{dive_id}")


def message_after_run(session: Session, run: Run, public_url: str | None) -> Message | None:
    """What to send for a finished run, if anything."""
    if run.dry_run:
        return None
    if run.kind is RunKind.DEEP_DIVE:
        # A failed dive is shown in its list; only a finished one is announced.
        return _deep_dive_message(session, run, public_url)
    if run.status is RunStatus.FAILED:
        if (run.error or "").startswith("interrupted ("):
            return None  # Ctrl-C or a shutdown: someone did that on purpose
        return run_failed_message(run.kind, run.id, run.error, public_url)
    if run.status is not RunStatus.OK or run.kind is not RunKind.DIGEST:
        return None
    day_text = run.stats.get("date")
    if not isinstance(day_text, str):
        return None
    day = date.fromisoformat(day_text)
    profile = default_profile(session)
    if not _built(run, profile):
        return None  # a run for other profiles only
    if any(
        _built(earlier, profile) for earlier in RunRepository(session).earlier_digests_on(day, run)
    ):
        return None  # once a day: a forced second run stays quiet
    articles = digest_for(session, profile.id, day)
    if not articles:
        return None
    return digest_ready_message(
        [row.digest_title or row.article.title for row in articles], public_url
    )


def _built(run: Run, profile: Profile) -> bool:
    """Whether the digest run built the digest of `profile`; runs from before
    profiles built the only one."""
    profiles = run.stats.get("profiles")
    if not isinstance(profiles, dict):
        return True
    entry = profile_entry(profiles, profile)
    return entry is not None and "skipped" not in entry and "error" not in entry


def _deep_dive_message(session: Session, run: Run, public_url: str | None) -> Message | None:
    if run.status is not RunStatus.OK:
        return None
    dive_id = (run.stats.get("deep_dive") or {}).get("dive_id")
    dive = DeepDiveRepository(session).get(dive_id) if isinstance(dive_id, int) else None
    if dive is None or dive.status is not DeepDiveStatus.DONE:
        return None
    profile = session.get(Profile, dive.profile_id)
    if profile is None or profile.user_id != default_profile(session).user_id:
        # The notifications go to the instance's owner, as the digest's do: another
        # user's dive is theirs to read, and its link would not open for the owner.
        return None
    reader = ProfileArticleRepository(session, dive.profile_id).get(dive.article_id)
    title = (reader.digest_title if reader is not None else None) or dive.article.title
    return deep_dive_ready_message(title, public_url, dive.id, profile=profile.slug)
