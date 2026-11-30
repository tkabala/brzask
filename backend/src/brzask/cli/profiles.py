"""`brzask profiles ...`"""

from typing import Annotated

import typer
from sqlalchemy.orm import Session

from brzask.cli.common import ACTOR, errors_as_messages, table, unit_of_work
from brzask.db.models import User
from brzask.services import profiles, users

app = typer.Typer(no_args_is_help=True, help="Create and manage a user's reading profiles.")

Slug = Annotated[str, typer.Argument(help="The profile's slug, its part of URLs, e.g. 'main'.")]
UserOption = Annotated[
    str | None,
    typer.Option("--user", "-u", help="Whose profiles; the first admin when left out."),
]


def _user(session: Session, name: str | None) -> User:
    return users.first_admin(session) if name is None else users.get_user(session, name)


@app.command("list")
def list_command(user: UserOption = None) -> None:
    """List a user's profiles in their order."""
    with errors_as_messages(), unit_of_work() as session:
        rows = [
            (p.slug, p.name, p.language or "")
            for p in profiles.list_profiles(session, _user(session, user))
        ]
    table(("SLUG", "NAME", "LANGUAGE"), rows)


@app.command()
def create(
    slug: Slug,
    name: Annotated[
        str | None, typer.Option("--name", "-n", help="Shown in the app; the slug if left out.")
    ] = None,
    user: UserOption = None,
) -> None:
    """Create a profile with its own interests, digests and opens."""
    with errors_as_messages(), unit_of_work() as session:
        profile = profiles.create_profile(
            session, _user(session, user), slug, name or slug.strip(), actor=ACTOR
        )
        created = profile.slug
    typer.echo(f"Created {created}.")


@app.command()
def rename(
    slug: Slug,
    new_slug: Annotated[str | None, typer.Option("--slug", help="The new slug.")] = None,
    name: Annotated[str | None, typer.Option("--name", "-n", help="The new name.")] = None,
    user: UserOption = None,
) -> None:
    """Change a profile's slug or name; links with the old slug stop working."""
    with errors_as_messages(), unit_of_work() as session:
        profile = profiles.rename_profile(
            session, _user(session, user), slug, new_slug=new_slug, name=name, actor=ACTOR
        )
        renamed = f"{profile.slug} ({profile.name})"
    typer.echo(f"Renamed {slug.strip()} to {renamed}.")


@app.command()
def delete(slug: Slug, user: UserOption = None) -> None:
    """Delete a profile with its digests, opens, interests and tokens; the last one stays."""
    with errors_as_messages(), unit_of_work() as session:
        profiles.delete_profile(session, _user(session, user), slug, actor=ACTOR)
    typer.echo(f"Deleted {slug.strip()}.")
