"""`brzask users ...`"""

from datetime import UTC, datetime
from typing import Annotated

import typer

from brzask.cli.common import ACTOR, local, table, unit_of_work
from brzask.db.models import UserRole
from brzask.services import auth, users

app = typer.Typer(no_args_is_help=True, help="Create and manage the people who log in.")

UserName = Annotated[str, typer.Argument(help="User name, e.g. the one a reverse proxy sends.")]


def _new_password() -> str:
    password: str = typer.prompt("Password", hide_input=True, confirmation_prompt=True)
    if not password:
        raise typer.BadParameter("the password must not be empty")
    return auth.hash_password(password)


@app.command()
def create(
    name: UserName,
    admin: Annotated[
        bool, typer.Option("--admin", help="May do everything, including managing sources.")
    ] = False,
    no_password: Annotated[
        bool,
        typer.Option("--no-password", help="Without a password, for AUTH_MODE=header or none."),
    ] = False,
) -> None:
    """Create a user; asks for the password unless --no-password."""
    role = UserRole.ADMIN if admin else UserRole.MEMBER
    password_hash = None if no_password else _new_password()
    with unit_of_work() as session:
        user = users.create_user(session, name, role=role, password_hash=password_hash, actor=ACTOR)
        created = user.username
    typer.echo(f"Created {created} ({role.value}).")
    if role is UserRole.MEMBER:
        typer.echo(
            f"{created} is a member: members cannot use the API yet; "
            "add --admin to give full access.",
            err=True,
        )


@app.command()
def passwd(name: UserName) -> None:
    """Set a user's password."""
    password_hash = _new_password()
    with unit_of_work() as session:
        users.set_password(session, name, password_hash, actor=ACTOR)
    typer.echo(f"Password of {name.strip()} set.")


@app.command()
def rename(old: UserName, new: Annotated[str, typer.Argument(help="The new user name.")]) -> None:
    """Rename a user; their sessions and tokens keep working."""
    with unit_of_work() as session:
        renamed = users.rename_user(session, old, new, actor=ACTOR).username
    typer.echo(f"Renamed {old.strip()} to {renamed}.")


@app.command()
def role(name: UserName, new_role: Annotated[UserRole, typer.Argument(metavar="ROLE")]) -> None:
    """Make a user an admin or a member."""
    with unit_of_work() as session:
        users.set_role(session, name, new_role, actor=ACTOR)
    typer.echo(f"{name.strip()} is now {new_role.value}.")


@app.command()
def disable(name: UserName) -> None:
    """Stop a user from logging in and end their sessions; their tokens stop working."""
    with unit_of_work() as session:
        changed = users.disable_user(session, name, datetime.now(UTC), actor=ACTOR)
    typer.echo(f"Disabled {name.strip()}." if changed else f"{name.strip()} was already disabled.")


@app.command()
def enable(name: UserName) -> None:
    """Let a disabled user log in again."""
    with unit_of_work() as session:
        changed = users.enable_user(session, name, actor=ACTOR)
    typer.echo(f"Enabled {name.strip()}." if changed else f"{name.strip()} was not disabled.")


@app.command("list")
def list_command() -> None:
    """List users, disabled ones included."""
    with unit_of_work() as session:
        rows = [
            (
                u.username,
                u.role.value,
                "yes" if u.password_hash else "no",
                local(u.created_at),
                local(u.disabled_at) if u.disabled_at else "",
            )
            for u in users.list_users(session)
        ]
    table(("USER", "ROLE", "PASSWORD", "CREATED", "DISABLED"), rows)
