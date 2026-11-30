"""`brzask subscriptions ...`"""

from typing import Annotated

import typer

from brzask.cli.common import ACTOR, unit_of_work
from brzask.db.models import SubscriptionStatus
from brzask.services import profiles
from brzask.services.subscriptions import copy_subscriptions

app = typer.Typer(no_args_is_help=True, help="Share feeds between profiles.")


@app.command()
def copy(
    origin: Annotated[str, typer.Option("--from", help="Copy this profile's sources...")],
    target: Annotated[str, typer.Option("--to", help="...into this one.")],
    status: Annotated[
        list[SubscriptionStatus] | None,
        typer.Option("--status", "-s", help="Copy sources with this status; default: active."),
    ] = None,
) -> None:
    """Give a profile the sources another one reads; the ones it has stay as they are."""
    with unit_of_work() as session:
        added = copy_subscriptions(
            session,
            profiles.profile_by_ref(session, origin),
            profiles.profile_by_ref(session, target),
            statuses=tuple(status or [SubscriptionStatus.ACTIVE]),
            actor=ACTOR,
        )
    typer.echo(f"Copied {added} sources from {origin} to {target}.")
