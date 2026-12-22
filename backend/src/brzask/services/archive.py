"""Portable archive of an instance: every durable table as gzip'd JSON Lines.

An archive does not depend on the Postgres version, pgvector or the schema
version it came from: a newer brzask imports an older archive. One JSON
object per line: a header naming the format and the schema revision, one
line per row (`{"table": ..., "row": {...}}`, tables in foreign-key order,
rows by primary key), and a trailer with the number of rows per table. A
file cut short has no trailer, so it is never mistaken for a whole one.
"""

import gzip
import json
import uuid
import zlib
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime
from typing import IO, Any

from sqlalchemy import (
    Date,
    DateTime,
    Enum,
    Integer,
    Table,
    Uuid,
    delete,
    exists,
    func,
    insert,
    select,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from brzask.db import migrations
from brzask.db.base import Base
from brzask.db.models import RunKind, UserRole
from brzask.services.errors import ServiceError
from brzask.services.runs import pipeline_lock, session_bind
from brzask.services.users import OWNER

FORMAT = "brzask-export"
FORMAT_VERSION = 1

# In foreign-key order, so rows can be inserted as they are read.
TABLES: tuple[Table, ...] = tuple(
    Base.metadata.tables[name]
    for name in (
        "users",
        "profiles",
        "sources",
        "subscriptions",
        "interests",
        "articles",
        "profile_articles",
        "article_embeddings",
        "article_contents",
        "article_briefs",
        "runs",
        "deep_dives",
        "conversations",
        "conversation_messages",
        "conversation_sources",
        "settings",
        "change_log",
        "api_tokens",
    )
)
# The first revision with profiles. Older archives keep each reader's article
# state on the article rows, name no profile, and list users after the change log.
PROFILES_REVISION = "ef8ab28d56f3"
_LEGACY_ORDER = (
    "sources",
    "interests",
    "articles",
    "article_embeddings",
    "article_contents",
    "article_briefs",
    "runs",
    "deep_dives",
    "conversations",
    "conversation_messages",
    "conversation_sources",
    "settings",
    "change_log",
    "users",
    "api_tokens",
)
# Article columns that older archives carry and `profile_articles` holds now.
_READER_COLUMNS = (
    "state",
    "rank",
    "shown_at",
    "opened_at",
    "brief_opened_at",
    "digest_date",
    "digest_position",
    "digest_title",
    "summary",
    "why_it_matters",
    "topic",
)
# The first revision with subscriptions. Older archives keep a reader's status,
# origin and note of a source on the source row, and briefs name no language.
SUBSCRIPTIONS_REVISION = "6df20a8d8469"
_SUBSCRIPTION_COLUMNS = ("status", "origin", "origin_detail", "note")
_OWNED_BY_PROFILE = frozenset({"interests", "deep_dives", "conversations"})
# Stands in for the archive's first admin until its users are read: an ID that
# identity columns never hand out.
_PLACEHOLDER_USER = 0
# Login sessions last days and only sign a browser in; after a restore everyone
# signs in again instead of an archive carrying them around.
EXCLUDED = frozenset({"login_sessions"})

Counts = dict[str, int]

# Rows fetched from the database, or inserted into it, at a time.
BATCH = 500


class ArchiveError(ServiceError):
    pass


def encode_row(table: Table, row: Mapping[Any, Any]) -> dict[str, Any]:
    """`row` as plain JSON values: timestamps and dates in ISO 8601, UUIDs as text."""
    return {name: _encode(value) for name, value in row.items()}


def _encode(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def decode_row(table: Table, row: Mapping[str, Any]) -> dict[str, Any]:
    """`row` read from an archive, with values of the column types; only the columns given.

    Only the column type decides: text inside a JSON column stays text, even
    when it looks like a date.
    """
    decoded = {}
    for name, value in row.items():
        column = table.columns.get(name)
        if column is None:
            raise ArchiveError(f"{table.name}: unknown column {name}")
        try:
            decoded[name] = None if value is None else _decode(column.type, value)
        # AttributeError: uuid.UUID given something other than text.
        except (ValueError, TypeError, AttributeError) as error:
            raise ArchiveError(f"{table.name}.{name}: {error}") from error
    return decoded


def _decode(kind: Any, value: Any) -> Any:
    # bool is an int in Python; neither belongs in an integer column.
    if isinstance(kind, Integer) and (not isinstance(value, int) or isinstance(value, bool)):
        raise TypeError(f"expected an integer, got {value!r}")
    if isinstance(kind, DateTime):
        return datetime.fromisoformat(value)
    if isinstance(kind, Date):
        return date.fromisoformat(value)
    if isinstance(kind, Uuid):
        return uuid.UUID(value)
    if isinstance(kind, Enum) and kind.enum_class is not None:
        return kind.enum_class(value)
    return value


def header(version: str, revision: str, exported_at: datetime) -> dict[str, Any]:
    """The first line of an archive."""
    return {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "brzask": version,
        "revision": revision,
        "exported_at": exported_at.isoformat(),
    }


def check_header(line: Mapping[str, Any]) -> str:
    """The schema revision an archive was written at; `ArchiveError` for anything else."""
    if line.get("format") != FORMAT:
        raise ArchiveError("not a brzask archive")
    if line.get("format_version") != FORMAT_VERSION:
        raise ArchiveError(
            f"archive format version {line.get('format_version')} is not supported;"
            f" this brzask reads version {FORMAT_VERSION}"
        )
    revision = line.get("revision")
    if not isinstance(revision, str) or not revision:
        raise ArchiveError("the archive does not name its schema revision")
    return revision


def export_archive(session: Session, out: IO[bytes], *, version: str) -> Counts:
    """Write every exported table to `out`; the number of rows per table.

    The caller owns the transaction: a repeatable-read one gives a consistent
    snapshot while the worker and the API keep writing.
    """
    connection = session.connection()
    if not migrations.is_current(connection):
        raise ArchiveError("the database is not at the latest migration; run brzask migrate first")
    revision = migrations.head_revision()
    if revision is None:
        raise ArchiveError("brzask has no migrations")
    counts: Counts = {}
    # mtime=0: two exports of the same data differ only in the header line.
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0) as archive:
        _write(archive, header(version, revision, datetime.now(UTC)))
        for table in TABLES:
            counts[table.name] = 0
            rows = session.execute(
                select(table).order_by(*table.primary_key.columns),
                execution_options={"yield_per": BATCH},
            ).mappings()
            for row in rows:
                _write(archive, {"table": table.name, "row": encode_row(table, row)})
                counts[table.name] += 1
        _write(archive, {"end": {"counts": counts}})
    return counts


def _write(archive: gzip.GzipFile, line: Mapping[str, Any]) -> None:
    archive.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")).encode())
    archive.write(b"\n")


def import_archive(sessions: sessionmaker[Session], source: IO[bytes]) -> Counts:
    """Load an archive into an empty database at the latest migration, all or nothing.

    Rows keep their IDs; the ID sequences continue after the highest one. The
    digest lock is held throughout, so a worker that is still running cannot
    start a digest halfway.
    """
    with pipeline_lock(session_bind(sessions), RunKind.DIGEST) as acquired:
        if not acquired:
            raise ArchiveError("a pipeline is running; stop the worker first")
        with sessions.begin() as session:
            return _load(session, _lines(source))


def _load(session: Session, lines: Iterator[tuple[int, Any]]) -> Counts:
    if not migrations.is_current(session.connection()):
        raise ArchiveError("the database is not at the latest migration; run brzask migrate first")
    number, first = next(lines, (1, None))
    if not isinstance(first, dict):
        raise ArchiveError("the archive is empty or has no header")
    revision = check_header(first)
    if revision not in migrations.known_revisions():
        raise ArchiveError(
            f"the archive comes from a newer brzask (schema revision {revision}); upgrade first"
        )
    # A new install has its first admin and their profile already; the
    # archive's users replace them.
    filled = [
        t.name
        for t in TABLES
        if t.name not in ("users", "profiles") and session.scalar(select(exists().select_from(t)))
    ]
    if filled:
        raise ArchiveError(f"the database is not empty: {', '.join(filled)}")

    by_name = {t.name: t for t in TABLES}
    legacy = (
        _Legacy(session) if not migrations.is_at_or_after(revision, PROFILES_REVISION) else None
    )
    order = [by_name[name] for name in _LEGACY_ORDER] if legacy else list(TABLES)
    before_subscriptions = not migrations.is_at_or_after(revision, SUBSCRIPTIONS_REVISION)
    subscriptions = _Subscriptions(session) if before_subscriptions else None
    position = 0
    counts: Counts = dict.fromkeys(by_name, 0)
    batch: list[dict[str, Any]] = []
    batch_table: Table | None = None

    def flush() -> None:
        if batch_table is not None and batch:
            session.execute(insert(batch_table), batch)
        if legacy is not None and batch_table is not None and batch_table.name == "articles":
            legacy.flush()  # after their articles
        if subscriptions is not None and batch_table is not None and batch_table.name == "sources":
            subscriptions.flush()  # after their sources
        batch.clear()

    try:
        for number, line in lines:
            if not isinstance(line, dict):
                raise ArchiveError(f"line {number}: not a JSON object")
            if "end" in line:
                flush()
                _check_trailer(line, counts)
                break
            name = line.get("table")
            table = by_name.get(name) if isinstance(name, str) else None
            if table is None or table not in order or not isinstance(line.get("row"), dict):
                raise ArchiveError(f"line {number}: unknown table {name!r}")
            if order.index(table) < position:
                raise ArchiveError(f"line {number}: rows of {table.name} out of order")
            position = order.index(table)
            raw = dict(line["row"])
            subscription = (
                {key: raw.pop(key) for key in _SUBSCRIPTION_COLUMNS if key in raw}
                if subscriptions is not None and table.name == "sources"
                else None
            )
            if subscriptions is not None and table.name == "article_briefs":
                raw.setdefault("language", _digest_language())
            reader = (
                {key: raw.pop(key) for key in _READER_COLUMNS if key in raw}
                if legacy is not None and table.name == "articles"
                else None
            )
            try:
                row = decode_row(table, raw)
                if reader is not None:
                    reader = decode_row(by_name["profile_articles"], reader)
            except ArchiveError as error:
                raise ArchiveError(f"line {number}: {error}") from error
            if legacy is not None:
                if table.name == "api_tokens" and not legacy.adopted:
                    flush()
                legacy.fill(table.name, row, reader)
            elif table.name == "users" and not counts["users"]:
                session.execute(delete(table))
            if subscription is not None and subscriptions is not None:
                subscription = subscriptions.split(row, subscription)
            # One INSERT takes rows with the same columns; an older archive
            # may leave columns out.
            if table is not batch_table or (batch and batch[0].keys() != row.keys()):
                flush()
                batch_table = table
            batch.append(row)
            counts[table.name] += 1
            if subscription is not None and subscriptions is not None:
                # After its source joined the batch: the subscriptions follow its insert.
                profile_id = legacy.profile_id if legacy is not None else None
                subscriptions.fill(row, subscription, profile_id)
            if len(batch) >= BATCH:
                flush()
        else:
            raise ArchiveError("the archive ends without its trailer: the file is incomplete")
        for number, _ in lines:
            raise ArchiveError(f"line {number}: data after the trailer")
        if legacy is not None:
            legacy.adopt()
            counts["profiles"] += legacy.profiles
            counts["profile_articles"] += legacy.readers
        if subscriptions is not None:
            counts["subscriptions"] += subscriptions.count
        session.flush()
    except DBAPIError as error:
        # The database's own reason, without the statement and its parameters.
        raise ArchiveError(f"the archive does not fit the database: {error.orig}") from error
    _continue_ids(session, counts)
    return counts


def _digest_language() -> str:
    """The language briefs of an archive without languages were written in."""
    try:
        from brzask.config import get_settings

        return get_settings().digest.language
    except Exception:  # settings that do not load leave the default
        return "en"


class _Subscriptions:
    """Turns the reader's side of source rows from before subscriptions into
    subscriptions of the first admin's first profile."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.table = Base.metadata.tables["subscriptions"]
        self.pending: list[dict[str, Any]] = []
        self.count = 0

    @staticmethod
    def split(row: dict[str, Any], subscription: dict[str, Any]) -> dict[str, Any]:
        """Give the source row its health, the same columns for every source so they
        go into one INSERT; returns the reader's side of the row."""
        status = subscription.get("status") or "active"
        note = subscription.get("note")
        if status == "dead":
            row["status"], row["health_note"] = "dead", note
            return {**subscription, "status": "active", "note": None}
        row["status"], row["health_note"] = "active", None
        return {**subscription, "status": status}

    def fill(
        self, row: dict[str, Any], subscription: dict[str, Any], profile_id: int | None
    ) -> None:
        self.pending.append(
            {
                "profile_id": profile_id,
                "source_id": row["id"],
                "status": subscription["status"],
                "origin": subscription.get("origin") or "manual",
                "origin_detail": subscription.get("origin_detail"),
                "note": subscription.get("note"),
                **{key: row[key] for key in ("created_at", "updated_at") if key in row},
            }
        )

    def flush(self) -> None:
        """Insert the subscriptions of the sources inserted so far."""
        if not self.pending:
            return
        default = self._default_profile()
        for subscription in self.pending:
            if subscription["profile_id"] is None:
                subscription["profile_id"] = default
        self.session.execute(insert(self.table), self.pending)
        self.count += len(self.pending)
        self.pending.clear()

    def _default_profile(self) -> int:
        users = Base.metadata.tables["users"]
        profiles = Base.metadata.tables["profiles"]
        found = self.session.scalar(
            select(profiles.c.id)
            .join(users, users.c.id == profiles.c.user_id)
            .where(users.c.role == UserRole.ADMIN.value)
            .order_by(users.c.id, profiles.c.position, profiles.c.id)
            .limit(1)
        )
        if found is None:
            raise ArchiveError("the archive has sources but no admin with a profile")
        return int(found)


class _Legacy:
    """Fits the rows of an archive from before profiles into the current schema.

    Everything a reader did goes into one profile `main`, owned at first by a
    placeholder admin; once the archive's users are in, the archive's first
    admin takes it over (or a new `owner`, when the archive has no users), and
    every other user gets a `main` of their own.
    """

    def __init__(self, session: Session) -> None:
        self.session = session
        self.users = Base.metadata.tables["users"]
        self.profiles_table = Base.metadata.tables["profiles"]
        self.readers_table = Base.metadata.tables["profile_articles"]
        session.execute(delete(self.users))
        session.execute(
            insert(self.users).values(id=_PLACEHOLDER_USER, username="", role=UserRole.ADMIN.value)
        )
        self.profile_id = int(
            session.execute(
                insert(self.profiles_table)
                .values(user_id=_PLACEHOLDER_USER, slug="main", name="Main")
                .returning(self.profiles_table.c.id)
            ).scalar_one()
        )
        self.adopted = False
        self.first_admin = _PLACEHOLDER_USER
        self.pending: list[dict[str, Any]] = []
        self.profiles = 1
        self.readers = 0

    def fill(self, table: str, row: dict[str, Any], reader: dict[str, Any] | None) -> None:
        if table == "articles":
            self.pending.append(
                {"state": "seen"}
                | (reader or {})
                | {"profile_id": self.profile_id, "article_id": row["id"]}
            )
        elif table in _OWNED_BY_PROFILE:
            row.setdefault("profile_id", self.profile_id)
        elif table == "api_tokens":
            self.adopt()
            user_id = row.setdefault("user_id", self.first_admin)
            row.setdefault("profile_id", self._first_profile(user_id))

    def flush(self) -> None:
        """Insert the reader rows of the articles inserted so far."""
        if self.pending:
            self.session.execute(insert(self.readers_table), self.pending)
            self.readers += len(self.pending)
            self.pending.clear()

    def adopt(self) -> None:
        """Hand the profile to the archive's first admin; give every user a `main`."""
        if self.adopted:
            return
        self.adopted = True
        users = self.users
        found = self.session.scalar(
            select(users.c.id)
            .where(users.c.role == UserRole.ADMIN.value, users.c.id != _PLACEHOLDER_USER)
            .order_by(users.c.id)
            .limit(1)
        )
        if found is None:
            found = self.session.execute(
                insert(users)
                .values(username=OWNER, role=UserRole.ADMIN.value)
                .returning(users.c.id)
            ).scalar_one()
        self.first_admin = int(found)
        profiles = self.profiles_table
        self.session.execute(
            profiles.update()
            .where(profiles.c.id == self.profile_id)
            .values(user_id=self.first_admin)
        )
        self.session.execute(delete(users).where(users.c.id == _PLACEHOLDER_USER))
        others = self.session.scalars(
            select(users.c.id).where(~exists().where(profiles.c.user_id == users.c.id))
        ).all()
        if others:
            self.session.execute(
                insert(profiles),
                [{"user_id": user_id, "slug": "main", "name": "Main"} for user_id in others],
            )
            self.profiles += len(others)

    def _first_profile(self, user_id: int) -> int | None:
        profiles = self.profiles_table
        profile_id: int | None = self.session.scalar(
            select(profiles.c.id)
            .where(profiles.c.user_id == user_id)
            .order_by(profiles.c.position, profiles.c.id)
            .limit(1)
        )
        return profile_id


def _lines(source: IO[bytes]) -> Iterator[tuple[int, Any]]:
    """(line number, parsed JSON) for each line; `ArchiveError` for a damaged file."""
    number = 0
    try:
        with gzip.GzipFile(fileobj=source, mode="rb") as archive:
            for number, raw in enumerate(archive, start=1):
                yield number, json.loads(raw)
    except (OSError, EOFError, zlib.error, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ArchiveError(f"line {number + 1}: the archive is damaged ({error})") from error


def _check_trailer(line: Mapping[str, Any], counts: Counts) -> None:
    expected = line["end"].get("counts") if isinstance(line["end"], dict) else None
    if not isinstance(expected, dict):
        raise ArchiveError("the trailer has no row counts")
    # An archive from an older schema may not know every table; its rows must
    # still all be there.
    read = {name: n for name, n in counts.items() if n or name in expected}
    if read != expected:
        wrong = ", ".join(
            f"{name} {read.get(name, 0)} of {expected.get(name, 0)}"
            for name in sorted(read.keys() | expected.keys(), key=str)
            if read.get(name, 0) != expected.get(name, 0)
        )
        raise ArchiveError(f"the archive is incomplete: rows read {wrong}")


def _continue_ids(session: Session, counts: Counts) -> None:
    """Move each ID sequence past the highest restored ID."""
    for table in TABLES:
        column = table.columns.get("id")
        if column is None or column.identity is None or not counts[table.name]:
            continue
        session.execute(
            select(
                func.setval(
                    func.pg_get_serial_sequence(table.name, "id"),
                    select(func.max(column)).scalar_subquery(),
                )
            )
        )
