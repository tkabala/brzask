"""Running a pipeline's per-profile part once for each profile, keeping their outcomes apart."""

from collections.abc import Callable, Sequence

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from brzask.db.models import (
    Interest,
    Profile,
    RunKind,
    Source,
    SourceHealth,
    Subscription,
    SubscriptionStatus,
    User,
)
from brzask.log import get_logger
from brzask.services.errors import ServiceError
from brzask.services.profiles import label
from brzask.services.runs import RunContext, SkipRunError

log = get_logger(__name__)

# Pipelines that read the profile's interests; a profile without one has nothing to do.
_NEED_INTERESTS = frozenset({RunKind.DIGEST, RunKind.VISITED, RunKind.DISCOVERY})
# Pipelines that read the profile's feeds.
_NEED_FEEDS = frozenset({RunKind.DIGEST, RunKind.REVIEW})


class ProfilesFailedError(ServiceError):
    """Every profile a run ran for failed."""


def runnable_profiles(session: Session, kind: RunKind, only: int | None = None) -> list[Profile]:
    """The profiles a run of `kind` works for, oldest first; `only` limits it to one.

    A disabled user's profiles are left out. Profiles without an active interest
    (for the pipelines that read interests) or without an active subscription
    to a working feed (for those that read feeds) have nothing to do.
    """
    query = (
        select(Profile)
        .join(User, User.id == Profile.user_id)
        .where(User.disabled_at.is_(None))
        .order_by(Profile.created_at, Profile.id)
    )
    if only is not None:
        query = query.where(Profile.id == only)
    if kind in _NEED_INTERESTS:
        query = query.where(
            exists().where(Interest.profile_id == Profile.id, Interest.active.is_(True))
        )
    if kind in _NEED_FEEDS:
        query = query.where(
            exists().where(
                Subscription.profile_id == Profile.id,
                Subscription.status == SubscriptionStatus.ACTIVE,
                Source.id == Subscription.source_id,
                Source.status == SourceHealth.ACTIVE,
            )
        )
    return list(session.scalars(query))


def for_each_profile(
    context: RunContext, profiles: Sequence[Profile], step: Callable[[RunContext], None]
) -> None:
    """Run `step` for each profile; a profile's error or skip is recorded and the others go on.

    Each profile's stats, timings and usage go to `stats["profiles"][<user>/<slug>]`;
    its stage timings are also added to the run's. The run's spending limit state
    (`budget`) is the last profile's that checked it: the limit is the instance's.
    The run is skipped when there is no profile or every profile skipped, and
    fails when every profile that ran failed.
    """
    if not profiles:
        raise SkipRunError("no profile to run")
    results: dict[str, dict[str, object]] = context.stats.setdefault("profiles", {})
    skipped: list[str] = []
    failed: list[str] = []
    for profile in profiles:
        name = label(profile)
        child = context.for_profile(profile.id)
        outcome: dict[str, object] = {}
        try:
            step(child)
        except SkipRunError as skip:
            outcome["skipped"] = skip.reason
            skipped.append(skip.reason)
        except Exception as error:
            message = f"{type(error).__name__}: {error}"
            log.warning("profile failed", profile=name, error=message, exc_info=True)
            outcome["error"] = message
            failed.append(f"{name}: {message}")
        for stage, ms in child.timings.items():
            # The run's stage times add up its profiles', as the dashboards read them.
            context.timings[stage] = context.timings.get(stage, 0) + ms
        results[name] = {
            **child.stats,
            **outcome,
            # Found by ID too: the name changes when the profile or its user is renamed.
            "profile_id": profile.id,
            "timings": child.timings,
            "usage": child.usage.summary(),
        }
        if child.stats.get("budget"):
            context.stats["budget"] = child.stats["budget"]
    if len(skipped) == len(profiles):
        reasons = set(skipped)
        raise SkipRunError(reasons.pop() if len(reasons) == 1 else "every profile skipped")
    if len(failed) + len(skipped) == len(profiles):
        raise ProfilesFailedError("every profile failed: " + "; ".join(failed))
