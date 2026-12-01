"""Helpers shared by the CLI commands."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
from typing import Annotated

import typer
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from brzask.clients.embeddings import Embedder
from brzask.clients.feed_finder import FeedFinder
from brzask.clients.feeds import FeedFetcher
from brzask.config import get_settings
from brzask.config.settings import GROUPS, Settings, env_name
from brzask.db.session import create_db_engine, session_factory
from brzask.services.digest.extraction import DocumentEmbedder
from brzask.services.errors import ServiceError

# Recorded as the actor in the change log for changes made from the command line.
ACTOR = "user"


@lru_cache(maxsize=1)
def get_sessions() -> sessionmaker[Session]:
    return session_factory(create_db_engine())


@lru_cache(maxsize=1)
def get_snapshot_sessions() -> sessionmaker[Session]:
    """Read-only sessions that see one snapshot for the whole transaction (`brzask export`)."""
    return session_factory(
        create_db_engine().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        )
    )


@lru_cache(maxsize=1)
def get_read_only_sessions() -> sessionmaker[Session]:
    """Sessions whose transactions the database keeps read-only (`brzask replay`)."""
    return session_factory(create_db_engine().execution_options(postgresql_readonly=True))


@contextmanager
def embedder(settings: Settings, model: str) -> Iterator[DocumentEmbedder]:
    client = Embedder.from_settings(settings, model)
    try:
        yield client
    finally:
        client.client.close()


def get_feed_finder() -> FeedFinder:
    return FeedFinder(FeedFetcher.from_settings(get_settings().fetch))


@contextmanager
def errors_as_messages() -> Iterator[None]:
    """Show a service error as one line on stderr and exit with status 1."""
    try:
        yield
    except ServiceError as error:
        typer.secho(f"Error: {error}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from error


def configuration_problems(error: ValidationError) -> list[str]:
    """One line per invalid setting, named by its environment variable."""
    group = next((group for group in GROUPS if group.__name__ == error.title), None)
    problems = []
    for problem in error.errors():
        field = str(problem["loc"][0]) if problem["loc"] else ""
        name = env_name(group, field) if group and field in group.model_fields else field
        problems.append(f"{name}: {problem['msg']}")
    return problems


@contextmanager
def unit_of_work() -> Iterator[Session]:
    """A transaction committed when the command succeeds."""
    with errors_as_messages(), get_sessions().begin() as session:
        yield session


def local(moment: datetime | None) -> str:
    """A timestamp in the configured time zone, to the minute."""
    if moment is None:
        return "-"
    return moment.astimezone(get_settings().scheduler.timezone).strftime("%Y-%m-%d %H:%M")


def parse_moment(value: str) -> datetime:
    """A date (start of that day) or a date and time, in the configured time zone."""
    zone = get_settings().scheduler.timezone
    try:
        # A date alone parses as midnight.
        moment = datetime.fromisoformat(value)
    except ValueError as error:
        raise typer.BadParameter(
            f"expected YYYY-MM-DD or YYYY-MM-DDTHH:MM, got {value!r}"
        ) from error
    return moment if moment.tzinfo else moment.replace(tzinfo=zone)


def table(headers: Sequence[str], rows: Sequence[Sequence[object]], *, err: bool = False) -> None:
    """Print rows as left-aligned columns (to stderr with `err`)."""
    cells = [[str(cell) for cell in row] for row in [headers, *rows]]
    widths = [max(len(row[column]) for row in cells) for column in range(len(headers))]
    for row in cells:
        typer.echo(
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip(),
            err=err,
        )


_PROFILE_HELP = "The profile, as <user>/<slug> (or a slug of the first admin)"

# `--profile` of the commands that act in one profile.
ProfileOption = Annotated[
    str | None,
    typer.Option(
        "--profile", "-p", help=f"{_PROFILE_HELP}; default: the first admin's first profile."
    ),
]

# `--profile` of `run`, which otherwise runs every profile.
RunProfileOption = Annotated[
    str | None,
    typer.Option("--profile", "-p", help=f"{_PROFILE_HELP}; default: every profile."),
]

# `--profile` of `replay`, which needs one as soon as there are several.
ReplayProfileOption = Annotated[
    str | None,
    typer.Option(
        "--profile", "-p", help=f"{_PROFILE_HELP}; required when there are several profiles."
    ),
]
