import gzip
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import click
import pytest
import typer
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner, Result

from brzask import __version__
from brzask.cli import app, common, run_cli
from brzask.clients.feed_finder import FoundFeed
from brzask.config import get_settings
from brzask.config.settings import LLMSettings, Settings
from brzask.db.models import (
    ApiToken,
    Change,
    ChangeStatus,
    Interest,
    RunKind,
    RunStatus,
    Source,
    SourceOrigin,
    SourceStatus,
    SubscriptionStatus,
    TokenScope,
    User,
    UserRole,
)
from brzask.repositories import ChangeRepository, RunRepository
from brzask.services import auth, pipelines, proposals
from brzask.services import replay as replay_service
from brzask.services.archive import TABLES
from brzask.services.auth import verify_password
from brzask.services.notify import TEST_MESSAGE, Message
from brzask.services.opml import NO_FEED
from brzask.services.pause import paused_until
from brzask.services.profiles import default_profile
from brzask.services.runs import RunContext, SkipRunError
from brzask.services.sources import add_source, change_status, set_note
from tests.factories import Factories, subscription_of
from tests.services.digest.fakes import FakeEmbedder
from tests.services.test_replay import FakeModel

runner = CliRunner()

Invoke = Callable[..., Result]


class FakeFinder:
    """Finds `feeds[url]`; any other http(s) URL is taken to be a feed without a title."""

    def __init__(self) -> None:
        self.feeds: dict[str, FoundFeed | None] = {}
        self.asked: list[str] = []

    def find(self, url: str) -> FoundFeed | None:
        self.asked.append(url)
        if url in self.feeds:
            return self.feeds[url]
        return FoundFeed(url, None, url) if url.startswith(("http://", "https://")) else None

    def close(self) -> None:
        pass


@pytest.fixture
def finder() -> FakeFinder:
    return FakeFinder()


@pytest.fixture
def cli(
    sessions: sessionmaker[Session], finder: FakeFinder, monkeypatch: pytest.MonkeyPatch
) -> Invoke:
    """Run a command against the test database, in UTC."""
    monkeypatch.setattr(common, "get_sessions", lambda: sessions)
    monkeypatch.setattr(common, "get_snapshot_sessions", lambda: sessions)
    monkeypatch.setattr(common, "get_feed_finder", lambda: finder)
    monkeypatch.setenv("TZ", "UTC")

    def invoke(*args: str) -> Result:
        return runner.invoke(app, list(args))

    return invoke


def test_version_flag_prints_version() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == f"brzask {__version__}"


def test_an_invalid_setting_is_reported_by_its_variable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LOG_FORMAT", "xml")
    monkeypatch.setattr("sys.argv", ["brzask", "status"])

    with pytest.raises(SystemExit) as exit_info:
        run_cli()

    assert exit_info.value.code == 1
    error = capsys.readouterr().err
    assert "Error: invalid configuration" in error
    assert "  LOG_FORMAT: Input should be 'auto', 'json' or 'console'" in error
    assert "Traceback" not in error


def test_worker_refuses_a_bad_notify_setting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("NOTIFY_URLS", "nope://secret-y")
    monkeypatch.setattr("sys.argv", ["brzask", "worker"])

    def must_not_start(*_args: object) -> None:
        raise AssertionError("the worker started")

    monkeypatch.setattr("brzask.cli.run_worker", must_not_start)

    with pytest.raises(SystemExit) as exit_info:
        run_cli()

    assert exit_info.value.code == 1
    error = capsys.readouterr().err
    assert "  NOTIFY_URLS: Value error, NOTIFY_URLS entry 1 is not a URL Apprise knows" in error
    assert "secret-y" not in error


def test_help_lists_the_commands() -> None:
    result = runner.invoke(app, ["--help"])

    top_level = (
        "migrate", "run", "status", "sources", "interests", "pause", "resume", "replay",
        "extract-bench", "reembed", "tokens", "users", "hash-password", "seed-demo", "setup",
        "export", "import", "notify", "config",
    )  # fmt: skip
    for command in top_level:
        assert command in result.stdout
    for group, commands in {
        "sources": ("list", "add", "mute", "enable", "import", "export", "stats"),
        "interests": ("list", "add", "edit"),
        "tokens": ("create", "list", "revoke"),
        "profiles": ("list", "create", "rename", "delete"),
        "users": ("create", "passwd", "rename", "role", "disable", "enable", "list"),
        "notify": ("test",),
        "config": ("history", "rollback"),
    }.items():
        output = runner.invoke(app, [group, "--help"]).stdout
        assert all(command in output for command in commands)


def _commands(
    command: typer.core.TyperCommand | typer.core.TyperGroup, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], typer.core.TyperCommand | typer.core.TyperGroup]]:
    yield path, command
    if isinstance(command, typer.core.TyperGroup):
        for name, sub in command.commands.items():
            assert isinstance(sub, typer.core.TyperCommand | typer.core.TyperGroup)
            yield from _commands(sub, (*path, name))


def test_help_keeps_bracketed_names() -> None:
    # Rich reads `[pool]` as a style tag and drops it unless it is escaped.
    checked = 0
    root = typer.main.get_command(app)
    assert isinstance(root, typer.core.TyperGroup)
    for path, command in _commands(root):
        names = {
            name
            for param in command.params
            for name in re.findall(r"\[[\w.]+\]", getattr(param, "help", None) or "")
        }
        if not names:
            continue
        output = runner.invoke(app, [*path, "--help"], env={"COLUMNS": "200"}).stdout
        assert all(name in output for name in names), (path, names)
        checked += 1
    assert checked  # the replay command has some


# --- notify --------------------------------------------------------------------


class RecordingNotifier:
    def __init__(self, result: bool) -> None:
        self.result = result
        self.sent: list[Message] = []

    def send(self, message: Message) -> bool:
        self.sent.append(message)
        return self.result


def test_notify_test_without_urls() -> None:
    result = runner.invoke(app, ["notify", "test"])

    assert result.exit_code == 1
    assert "NOTIFY_URLS is not set" in result.stderr


@pytest.mark.parametrize(
    ("sent", "code", "stdout", "stderr"),
    [
        (True, 0, "Test notification sent.", ""),
        (False, 1, "", "notification not sent (see the log)"),
    ],
)
def test_notify_test_sends_the_test_message(
    monkeypatch: pytest.MonkeyPatch, sent: bool, code: int, stdout: str, stderr: str
) -> None:
    notifier = RecordingNotifier(sent)
    monkeypatch.setattr("brzask.cli.notify.notifier_from_settings", lambda _settings: notifier)

    result = runner.invoke(app, ["notify", "test"])

    assert result.exit_code == code
    assert stdout in result.stdout
    assert stderr in result.stderr
    assert notifier.sent == [TEST_MESSAGE]


# --- sources -------------------------------------------------------------------


def test_sources_add_list_mute_enable(cli: Invoke) -> None:
    added = cli("sources", "add", "https://lobste.rs/rss", "--name", "Lobsters")
    assert added.exit_code == 0, added.output
    assert added.stdout.startswith("Added Lobsters (#")

    listed = cli("sources", "list")
    assert "Lobsters" in listed.stdout
    assert "https://lobste.rs/rss" in listed.stdout

    assert cli("sources", "mute", "lobsters", "--reason", "noisy").stdout == "Muted lobsters.\n"
    assert "already muted" in cli("sources", "mute", "Lobsters").stdout
    assert "No sources." in cli("sources", "list", "--status", "active").stdout
    assert "Lobsters" in cli("sources", "list", "-s", "muted").stdout

    assert cli("sources", "enable", "https://lobste.rs/rss").stdout.startswith("Enabled")


def test_sources_import_checks_each_feed_and_leaves_them_pending(
    cli: Invoke, finder: FakeFinder, make: Factories, tmp_path: Path
) -> None:
    make.source("Known", url="https://known.example/feed")
    finder.feeds["https://gone.example/feed"] = None
    file = tmp_path / "feeds.opml"
    file.write_text(
        '<opml version="2.0"><body>'
        '<outline text="New" xmlUrl="https://new.example/feed"/>'
        '<outline text="K" xmlUrl="https://known.example/feed"/>'
        '<outline text="Gone" xmlUrl="https://gone.example/feed"/>'
        "</body></opml>"
    )

    result = cli("sources", "import", str(file))

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == "Checking 3 feeds..."
    assert lines[1].startswith("Added New (#")
    assert lines[1].endswith(", pending): https://new.example/feed")
    assert "Known https://known.example/feed: Known (active)" in lines
    assert f"Failed https://gone.example/feed: {NO_FEED}" in lines
    assert "1 added, 1 already sources, 1 without a feed." in lines
    assert "New" in cli("sources", "list", "-s", "pending").stdout


def test_sources_import_active_and_a_file_that_is_not_opml(cli: Invoke, tmp_path: Path) -> None:
    file = tmp_path / "feeds.opml"
    file.write_text('<opml><body><outline xmlUrl="https://new.example/feed"/></body></opml>')
    broken = tmp_path / "broken.opml"
    broken.write_text("<html></html>")

    assert (
        "active): https://new.example/feed"
        in cli("sources", "import", str(file), "--active").stdout
    )
    failed = cli("sources", "import", str(broken))
    assert failed.exit_code == 1
    assert "not an OPML file" in failed.stderr


def test_sources_export(cli: Invoke, make: Factories, tmp_path: Path) -> None:
    make.source("Followed", url="https://a.example/feed", site_url="https://a.example/")
    make.source("Off", url="https://b.example/feed", status=SourceStatus.MUTED)

    printed = cli("sources", "export").stdout
    output = tmp_path / "out.opml"
    cli("sources", "export", "-s", "active", "-s", "muted", "-o", str(output))

    assert 'xmlUrl="https://a.example/feed"' in printed
    assert 'htmlUrl="https://a.example/"' in printed
    assert "b.example" not in printed
    assert 'text="Off"' in output.read_text()


def test_sources_add_finds_the_feed_of_a_page(cli: Invoke, finder: FakeFinder) -> None:
    finder.feeds["https://blog.example.com/"] = FoundFeed(
        "https://blog.example.com/feed/", "Example Blog", "https://blog.example.com/"
    )

    added = cli("sources", "add", "https://blog.example.com/")

    assert added.exit_code == 0, added.output
    assert added.stdout.startswith("Added Example Blog (#")
    assert added.stdout.rstrip().endswith(": https://blog.example.com/feed/")


def test_sources_add_without_a_feed(cli: Invoke, finder: FakeFinder) -> None:
    finder.feeds["https://nofeed.example/"] = None

    result = cli("sources", "add", "https://nofeed.example/")

    assert result.exit_code == 1
    assert "no RSS or Atom feed found for https://nofeed.example/" in result.stderr


def test_sources_add_says_why_reddit_cannot_be_followed(cli: Invoke) -> None:
    result = cli("sources", "add", "https://www.reddit.com/r/LocalLLaMA/")

    assert result.exit_code == 1
    assert "Reddit no longer serves feeds: https://www.reddit.com/r/LocalLLaMA/" in result.stderr


def test_a_known_url_is_reported_without_a_lookup(
    cli: Invoke, finder: FakeFinder, make: Factories
) -> None:
    make.source(url="https://known.example/feed", status=SourceStatus.MUTED)

    result = cli("sources", "add", "https://known.example/feed")

    assert result.exit_code == 1
    assert "already a source (muted)" in result.stderr
    assert finder.asked == []


def test_a_known_url_typed_without_a_scheme_is_reported_without_a_lookup(
    cli: Invoke, finder: FakeFinder, make: Factories
) -> None:
    make.source(url="https://known.example/feed")

    result = cli("sources", "add", " known.example/feed ")

    assert result.exit_code == 1
    assert "already a source (active)" in result.stderr
    assert finder.asked == []


def test_sources_errors_exit_with_a_message(cli: Invoke, make: Factories) -> None:
    make.source("Known", url="https://known.example/feed")

    duplicate = cli("sources", "add", "https://known.example/feed", "--name", "Other")
    missing = cli("sources", "mute", "Nope")

    assert duplicate.exit_code == 1
    assert "already a source (active)" in duplicate.stderr
    assert missing.exit_code == 1
    assert "Error: no source 'Nope'" in missing.stderr


def test_a_failed_command_writes_nothing(cli: Invoke, session: Session) -> None:
    result = cli("sources", "add", "not-a-url")

    assert result.exit_code == 1
    assert cli("sources", "list").stdout == "No sources.\n"


def test_sources_stats_by_origin(cli: Invoke, make: Factories) -> None:
    old = datetime.now(UTC) - timedelta(days=40)
    source = make.source(
        origin=SourceOrigin.DISCOVERY, origin_detail="llm-online: Rust", created_at=old
    )
    make.article(source, opened_at=datetime.now(UTC))

    result = cli("sources", "stats")

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split()[:4] == ["ORIGIN", "ADAPTER", "ADDED", "ENABLED"]
    assert lines[1].split() == [
        "discovery", "llm-online", "1", "1", "1", "1", "(100%)", "0", "(0%)", "1", "(100%)", "1",
    ]  # fmt: skip


def test_sources_list_rejects_unknown_statuses(cli: Invoke) -> None:
    assert cli("sources", "list", "--status", "asleep").exit_code == 2


# --- interests -----------------------------------------------------------------


def test_interests_add_edit_list(cli: Invoke) -> None:
    added = cli("interests", "add", "Rust", "-k", "cargo, rustc", "-n", "skip: crate releases")
    assert added.exit_code == 0, added.output

    edited = cli("interests", "edit", "Rust", "--keywords", "cargo", "--inactive")
    assert edited.exit_code == 0, edited.output
    assert edited.stdout.startswith("Saved Rust (#")

    listed = cli("interests", "list").stdout.splitlines()
    assert listed[0].split() == ["ID", "TOPIC", "ACTIVE", "KEYWORDS", "NOTES"]
    assert listed[1].split()[1:] == ["Rust", "no", "cargo", "skip:", "crate", "releases"]
    assert cli("interests", "list", "--active").stdout == "No interests.\n"


def test_interests_edit_unknown(cli: Invoke) -> None:
    result = cli("interests", "edit", "Nope", "--notes", "x")

    assert result.exit_code == 1
    assert "no interest 'Nope'" in result.stderr


# --- config ---------------------------------------------------------------------


def _record_move(session: Session) -> Change:
    return ChangeRepository(session).record(
        actor="user",
        action="source.move",
        entity_type="source",
        entity_id="1",
        status=ChangeStatus.APPLIED,
        before={"url": "a"},
        after={"url": "b"},
    )


def test_config_rollback(cli: Invoke, make: Factories, session: Session) -> None:
    source = make.source("Keep")
    cli("sources", "mute", "Keep")
    change = ChangeRepository(session).find(limit=1)[0]

    result = cli("config", "rollback", str(change.id), "--reason", "oops")

    assert result.exit_code == 0, result.output
    newest = ChangeRepository(session).find(limit=1)[0]
    assert newest.reason == f"rollback of change {change.id}: oops"
    assert result.stdout == (
        f"Rolled back change {change.id} (source.mute on source {source.id}); "
        f"this is change {newest.id}.\n"
    )


def test_config_approve_and_reject(cli: Invoke, make: Factories, session: Session) -> None:
    source = make.source("Blog")
    muted = proposals.propose(
        session,
        lambda: change_status(
            session, subscription_of(session, source), SubscriptionStatus.MUTED, actor="agent:x"
        ),
    )
    noted = proposals.propose(
        session, lambda: set_note(session, subscription_of(session, source), "x", actor="agent:x")
    )
    assert muted is not None and noted is not None
    session.commit()

    approved = cli("config", "approve", str(muted.id))
    rejected = cli("config", "reject", str(noted.id))
    again = cli("config", "approve", str(muted.id))

    assert approved.exit_code == 0, approved.output
    assert approved.stdout == f"Approved change {muted.id} (source.mute on source {source.id}).\n"
    assert rejected.stdout == f"Rejected change {noted.id} (source.note on source {source.id}).\n"
    assert again.exit_code == 1
    assert f"change {muted.id} is applied" in again.stderr
    session.expire_all()
    assert subscription_of(session, source).view_status is SourceStatus.MUTED


def test_config_reject_an_addition(cli: Invoke, session: Session) -> None:
    added = proposals.propose(
        session,
        lambda: add_source(
            session, default_profile(session).id, "https://blog.example/feed", actor="agent:x"
        ),
    )
    assert added is not None
    session.commit()

    rejected = cli("config", "reject", str(added.id))

    assert rejected.stdout == f"Rejected change {added.id} (source.add on source).\n"


def test_config_history_lists_newest_first_with_filters(
    cli: Invoke, make: Factories, session: Session
) -> None:
    first, second = make.source("First"), make.source("Second")
    cli("sources", "mute", "First", "--reason", "noisy")
    change = ChangeRepository(session).find(limit=1)[0]
    cli("sources", "mute", "Second")
    cli("config", "rollback", str(change.id))

    lines = cli("config", "history").stdout.splitlines()
    assert lines[0].split() == [
        "ID", "WHEN", "ACTOR", "ACTION", "ENTITY", "STATUS", "CHANGE", "REASON",
    ]  # fmt: skip
    assert [line.split()[4] for line in lines[1:]] == [
        "source.mute.rollback",
        "source.mute",
        "source.mute",
    ]
    assert f"source:{first.id}" in lines[3]
    assert "status: active → muted" in lines[3]
    assert "noisy" in lines[3]

    only_second = cli("config", "history", "--entity", f"source:{second.id}")
    assert len(only_second.stdout.splitlines()) == 2
    reverted = cli("config", "history", "--status", "reverted")
    assert len(reverted.stdout.splitlines()) == 2
    assert len(cli("config", "history", "--limit", "1").stdout.splitlines()) == 2


def test_config_history_shortens_a_long_reason(cli: Invoke, make: Factories) -> None:
    make.source("Long")
    cli("sources", "mute", "Long", "--reason", "first\nline " + "x" * 200)

    [_, row] = cli("config", "history").stdout.splitlines()

    assert row.endswith("…")
    assert len(row.split("first line ")[1]) < 60


def test_config_history_empty(cli: Invoke) -> None:
    assert cli("config", "history").stdout == "No changes.\n"


@pytest.mark.parametrize("entity", ["source", "source:", ":12"])
def test_config_history_bad_entity(cli: Invoke, entity: str) -> None:
    result = cli("config", "history", "--entity", entity)

    assert result.exit_code == 2
    assert "expected <type>:<id>" in click.unstyle(result.output)  # colored in CI


def test_config_history_limit_must_be_positive(cli: Invoke) -> None:
    assert cli("config", "history", "--limit", "0").exit_code == 2


def test_config_rollback_refused(cli: Invoke, session: Session) -> None:
    change = _record_move(session)

    result = cli("config", "rollback", str(change.id))

    assert result.exit_code == 1
    assert result.stderr.startswith("Error:")
    assert "redirect" in result.stderr
    assert change.status is ChangeStatus.APPLIED


def test_config_rollback_id_beyond_bigint(cli: Invoke) -> None:
    result = cli("config", "rollback", "99999999999999999999")

    assert result.exit_code == 1
    assert "no change" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)


# --- pause / resume / status ---------------------------------------------------


def test_pause_and_resume(cli: Invoke, session: Session) -> None:
    paused = cli("pause", "--until", "2999-01-02")
    assert paused.exit_code == 0, paused.output
    assert paused.stdout == "Paused until 2999-01-02 00:00.\n"
    assert paused_until(session, datetime.now(UTC)) == datetime(2999, 1, 2, tzinfo=UTC)

    assert "Paused until 2999-01-02 00:00" in cli("status").stdout

    assert cli("resume").stdout == "Resumed.\n"
    assert cli("resume").stdout == "The digest was not paused.\n"


def test_pause_until_a_time_in_the_configured_zone(
    cli: Invoke, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "Europe/Warsaw")

    result = cli("pause", "--until", "2999-07-01T08:30")

    assert result.stdout == "Paused until 2999-07-01 08:30.\n"
    assert paused_until(session, datetime.now(UTC)) == datetime(2999, 7, 1, 6, 30, tzinfo=UTC)


@pytest.mark.parametrize(("value", "code"), [("tomorrow", 2), ("2000-01-01", 1)])
def test_pause_rejects_bad_or_past_dates(cli: Invoke, value: str, code: int) -> None:
    assert cli("pause", "--until", value).exit_code == code


def test_status_shows_counts_and_runs(cli: Invoke, make: Factories) -> None:
    source = make.source()
    make.source(status=SourceStatus.PENDING)
    make.article(source, opened_at=datetime.now(UTC), embedding=[1.0] + [0.0] * 767)

    result = cli("status")

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == "Articles: 1 stored, 0 shown, 1 opened, 0 briefs entered"
    assert lines[1].startswith("Sources: 1 active, 1 pending, 0 rejected")
    assert lines[2] == "Embedding model: google/gemini-embedding-001"
    assert lines[3] == "Vectors: 1 test/embedding"
    assert lines[4] == "Last digest: -"
    assert any(line.split() == ["digest", "never"] for line in lines)


# --- run -----------------------------------------------------------------------


def test_run_passes_options_and_reports_the_outcome(
    cli: Invoke, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    received: list[tuple[bool, bool]] = []

    def pipeline(context: RunContext) -> None:
        received.append((context.dry_run, context.force))
        raise SkipRunError("today's digest already exists")

    monkeypatch.setitem(pipelines.PIPELINES, RunKind.DIGEST, pipeline)

    result = cli("run", "digest", "--dry-run", "--force")

    assert result.exit_code == 0, result.output
    assert received == [(True, True)]
    assert result.stdout.startswith("digest skipped: today's digest already exists (run ")
    run = RunRepository(session).latest(RunKind.DIGEST)
    assert run is not None
    assert (run.status, run.dry_run) == (RunStatus.SKIPPED, True)


def test_run_of_a_pipeline_that_is_not_available(
    cli: Invoke, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(pipelines.PIPELINES, RunKind.DISCOVERY)

    result = cli("run", "discovery")

    assert result.exit_code == 1
    assert "discovery pipeline is not available" in result.stderr


def test_run_rejects_unknown_pipelines(cli: Invoke) -> None:
    assert cli("run", "everything").exit_code == 2


def test_run_points_a_replay_to_its_own_command(cli: Invoke) -> None:
    result = cli("run", "replay")

    assert result.exit_code == 2
    assert "brzask replay" in result.stderr


# --- replay --------------------------------------------------------------------


@pytest.fixture
def models(
    cli: Invoke, sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """Replays read the test database and ask a fake model; collects the models asked for."""
    asked: list[str] = []

    @contextmanager
    def llm_client(settings: LLMSettings) -> Iterator[FakeModel]:
        asked.append(settings.model)
        yield FakeModel()

    monkeypatch.setattr(common, "get_read_only_sessions", lambda: sessions)
    monkeypatch.setattr(replay_service, "llm_client", llm_client)
    return asked


def test_replay_prints_days_and_totals(
    cli: Invoke, models: list[str], make: Factories, tmp_path: Path
) -> None:
    source = make.source()
    run_at = datetime.now(UTC) - timedelta(days=1)
    make.article(
        source,
        first_seen_at=run_at - timedelta(hours=1),
        digest_date=run_at.date(),
        shown_at=run_at,
        opened_at=run_at + timedelta(hours=1),
    )
    make.article(source, first_seen_at=run_at - timedelta(hours=1))
    config = tmp_path / "candidate.toml"
    config.write_text('llm_model = "other/model"\n')
    output = tmp_path / "replay.json"

    result = cli("replay", "--days", "3", "--config", str(config), "--json", str(output))

    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == [
        "DATE", "POOL", "OPENED", "IN", "POOL", "SHOWN:", "OPENED", "REPLAY:", "OPENED", "SAME",
        "ERROR",
    ]  # fmt: skip
    assert lines[1].split() == [run_at.date().isoformat(), "2", "1", "1/1", "1/2", "1"]
    assert "Replay: opened 1 of 2 picks (50%); shown: opened 1 of 1 (100%)" in result.stdout
    assert models == ["other/model"]
    assert json.loads(output.read_text())["summary"]["picked"] == 2


def test_replay_without_digests(cli: Invoke, models: list[str]) -> None:
    result = cli("replay", "--days", "1")

    assert result.exit_code == 0
    assert "No digests in that period." in result.stdout


def test_replay_rejects_a_bad_config_or_prompt_dir(
    cli: Invoke, models: list[str], tmp_path: Path
) -> None:
    config = tmp_path / "candidate.toml"
    config.write_text("[ranking]\ntop_m = 3\n")
    (tmp_path / "rankng.md").write_text("typo")

    bad_config = cli("replay", "--config", str(config))
    bad_prompts = cli("replay", "--prompt-dir", str(tmp_path))

    assert bad_config.exit_code == 2
    assert "top_m" in bad_config.stderr
    assert bad_prompts.exit_code == 2
    assert "rankng.md" in bad_prompts.stderr


# --- extract-bench ---------------------------------------------------------------


def test_extract_bench_checks_the_extractors(cli: Invoke) -> None:
    unknown = cli("extract-bench", "--extractors", "trafilatura,readability")
    unconfigured = cli("extract-bench", "--extractors", "crawl4ai")

    assert unknown.exit_code == 2
    assert "unknown extractor readability" in unknown.stderr
    assert unconfigured.exit_code == 2
    assert "CRAWL4AI_BASE_URL is not set" in unconfigured.stderr


def test_extract_bench_without_stored_links(
    cli: Invoke, sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(common, "get_read_only_sessions", lambda: sessions)

    result = cli("extract-bench", "--extractors", "trafilatura")

    assert result.exit_code == 0
    assert "No stored links in that period." in result.stdout


# --- reembed -----------------------------------------------------------------------


def test_reembed_moves_vectors_and_switches(
    cli: Invoke, make: Factories, monkeypatch: pytest.MonkeyPatch
) -> None:
    make.article(extracted_text="Text", embedding=[1.0] + [0.0] * 767)
    make.article(extracted_text=None, embedding=[1.0] + [0.0] * 767)
    models: list[str] = []

    @contextmanager
    def embedder(settings: Settings, model: str) -> Iterator[FakeEmbedder]:
        models.append(model)
        fake = FakeEmbedder()
        fake.model = model
        yield fake

    monkeypatch.setattr(common, "embedder", embedder)

    computed = cli("reembed", "--model", "new/embedding", "--no-switch")
    switched = cli("reembed", "--model", "new/embedding")
    status = cli("status")

    assert computed.exit_code == 0, computed.output
    assert computed.stdout.splitlines() == [
        "1 articles embedded with new/embedding.",
        "1 embedded articles have no stored text and were skipped.",
        "Active model is still google/gemini-embedding-001.",
    ]
    assert "1 embedded, 0 to go" in computed.stderr
    assert switched.stdout.splitlines()[0] == "0 articles embedded with new/embedding."
    assert switched.stdout.splitlines()[-2:] == [
        "Active model is now new/embedding.",
        "Set EMBEDDING_MODEL=new/embedding so the configuration matches; "
        "until then every digest logs a warning.",
    ]
    assert "Embedding model: new/embedding" in status.stdout
    assert models == ["new/embedding", "new/embedding"]


# --- users ---------------------------------------------------------------------


def test_users_create_prompts_for_the_password_and_lists_the_user(cli: Invoke) -> None:
    created = runner.invoke(app, ["users", "create", "alice", "--admin"], input="pw\npw\n")
    assert created.exit_code == 0, created.output
    assert "Created alice (admin)." in created.stdout

    listed = cli("users", "list")
    lines = {line.split()[0]: line.split() for line in listed.stdout.splitlines()[1:]}
    assert lines["owner"][1:3] == ["admin", "no"]
    assert lines["alice"][1:3] == ["admin", "yes"]


def test_users_create_a_member(cli: Invoke) -> None:
    created = cli("users", "create", "bob", "--no-password")

    assert created.exit_code == 0, created.output
    assert created.stdout.strip() == "Created bob (member)."
    assert created.stderr == ""


def test_users_passwd_rename_role_disable_enable(cli: Invoke, session: Session) -> None:
    assert runner.invoke(app, ["users", "passwd", "owner"], input="pw\npw\n").exit_code == 0
    assert cli("users", "rename", "owner", "tomek").stdout.strip() == "Renamed owner to tomek."
    cli("users", "create", "alice", "--admin", "--no-password")
    assert cli("users", "role", "alice", "member").exit_code == 0
    assert cli("users", "disable", "alice").stdout.strip() == "Disabled alice."
    assert cli("users", "enable", "alice").stdout.strip() == "Enabled alice."

    session.expire_all()
    tomek = session.scalars(select(User).where(User.username == "tomek")).one()
    assert tomek.password_hash is not None and verify_password(tomek.password_hash, "pw")
    alice = session.scalars(select(User).where(User.username == "alice")).one()
    assert (alice.role, alice.disabled_at) == (UserRole.MEMBER, None)


def test_users_disable_last_admin_prints_the_reason_and_exits_1(cli: Invoke) -> None:
    refused = cli("users", "disable", "owner")

    assert refused.exit_code == 1
    assert "owner is the last enabled admin" in refused.stderr


# --- profiles ------------------------------------------------------------------


def test_profiles_create_list_rename_delete(cli: Invoke) -> None:
    cli("users", "create", "alice", "--no-password")
    created = cli("profiles", "create", "fun", "--name", "Just for fun")
    assert created.exit_code == 0, created.output
    assert cli("profiles", "create", "work", "--user", "alice").exit_code == 0

    listed = cli("profiles", "list").stdout.splitlines()
    assert listed[0].split()[:2] == ["SLUG", "NAME"]
    assert [line.split()[0] for line in listed[1:]] == ["main", "fun"]
    assert "work" in cli("profiles", "list", "--user", "alice").stdout

    renamed = cli("profiles", "rename", "fun", "--slug", "play", "--name", "Play")
    assert renamed.stdout.strip() == "Renamed fun to play (Play)."
    assert cli("profiles", "delete", "play").stdout.strip() == "Deleted play."
    assert cli("profiles", "delete", "work", "--user", "alice").exit_code == 0
    last = cli("profiles", "delete", "main", "--user", "alice")
    assert last.exit_code == 1
    assert "last profile" in last.stderr


# --- tokens --------------------------------------------------------------------


def test_tokens_list_shows_the_profile(cli: Invoke) -> None:
    cli("profiles", "create", "fun")
    cli("tokens", "create", "agent")
    cli("tokens", "create", "player", "--profile", "fun")

    listed = cli("tokens", "list").stdout.splitlines()
    assert listed[0].split()[:3] == ["USER", "PROFILE", "NAME"]
    assert sorted(line.split()[:3] for line in listed[1:]) == [
        ["owner", "fun", "player"],
        ["owner", "main", "agent"],
    ]
    missing = cli("tokens", "create", "other", "--profile", "nope")
    assert missing.exit_code == 1
    assert "no profile 'nope'" in missing.stderr


def test_tokens_create_defaults_to_the_first_admin(cli: Invoke) -> None:
    cli("users", "create", "alice", "--no-password")
    cli("tokens", "create", "agent")
    cli("tokens", "create", "agent", "--user", "alice")

    listed = cli("tokens", "list").stdout.splitlines()
    assert listed[0].split()[:3] == ["USER", "PROFILE", "NAME"]
    assert [line.split()[:3:2] for line in listed[1:]] == [["alice", "agent"], ["owner", "agent"]]
    assert cli("tokens", "revoke", "agent", "--user", "alice").stdout.strip() == "Revoked agent."


def test_tokens_create_list_revoke(cli: Invoke) -> None:
    created = cli("tokens", "create", "agent", "--scope", "write")
    assert created.exit_code == 0, created.output
    value = created.stdout.strip()
    assert value.startswith("brz_")
    assert "cannot be shown again" in created.stderr

    listed = cli("tokens", "list")
    assert "agent" in listed.stdout and "write" in listed.stdout and "never" in listed.stdout
    assert value not in listed.stdout
    assert f"{value[:12]}…" in listed.stdout

    assert cli("tokens", "revoke", "agent").stdout.strip() == "Revoked agent."
    assert cli("tokens", "revoke", "agent").stdout.strip() == "agent was already revoked."
    missing = cli("tokens", "revoke", "nope")
    assert missing.exit_code == 1
    assert "no token 'nope'" in missing.stderr


def test_tokens_create_propose(cli: Invoke, session: Session) -> None:
    created = cli("tokens", "create", "agent", "--scope", "propose")

    assert created.exit_code == 0, created.output
    token = session.scalars(select(ApiToken).where(ApiToken.name == "agent")).one()
    assert token.scope is TokenScope.PROPOSE


def test_tokens_default_to_read(cli: Invoke) -> None:
    cli("tokens", "create", "reader")

    assert "read" in cli("tokens", "list").stdout
    assert cli("tokens", "create", "reader").exit_code == 1


def test_token_scope_help_names_what_a_read_token_records() -> None:
    output = runner.invoke(app, ["tokens", "create", "--help"], env={"COLUMNS": "200"}).stdout

    assert "brief views" in output


def test_feed_token_says_where_to_subscribe(cli: Invoke) -> None:
    created = cli("tokens", "create", "reader", "--scope", "feed")

    assert created.exit_code == 0, created.output
    assert created.stdout.strip().startswith("brz_")
    assert "/feed?token=" in created.stderr


def test_feed_token_hint_uses_base_url(cli: Invoke, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASE_URL", "https://h.example/brzask")
    get_settings.cache_clear()

    created = cli("tokens", "create", "reader", "--scope", "feed")

    assert "Subscribe to https://h.example/brzask/feed?token=<token>" in created.stderr


def test_seed_demo(cli: Invoke) -> None:
    result = cli("seed-demo")

    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "Added demo data: 16 sources, 280 articles, 28 digests."
    again = cli("seed-demo")
    assert again.exit_code == 1
    assert "empty database" in again.stderr


# --- setup ---------------------------------------------------------------------


def test_setup_writes_the_secret_files(tmp_path: Path) -> None:
    directory = tmp_path / "secrets"

    result = runner.invoke(app, ["setup", str(directory)], input="pw\npw\nsk-key\n")

    assert result.exit_code == 0, result.output
    files = {path.name: path.read_text().strip() for path in directory.iterdir()}
    assert set(files) == {
        "db_password", "auth_session_secret", "auth_password_hash", "llm_api_key",
        "crawl4ai_api_token", "searxng_secret", "grafana_admin_password",
    }  # fmt: skip
    for generated in (
        "db_password", "auth_session_secret", "crawl4ai_api_token", "searxng_secret",
        "grafana_admin_password",
    ):  # fmt: skip
        assert len(files[generated]) >= 32
    assert auth.verify_password(files["auth_password_hash"], "pw")
    assert files["llm_api_key"] == "sk-key"
    assert directory.stat().st_mode & 0o777 == 0o700


def test_setup_settings_read_the_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner.invoke(app, ["setup", str(tmp_path)], input="pw\npw\n\n")
    for name in (
        "db_password", "auth_session_secret", "auth_password_hash", "llm_api_key",
        "crawl4ai_api_token",
    ):  # fmt: skip
        monkeypatch.setenv(f"{name.upper()}_FILE", str(tmp_path / name))

    settings = Settings()

    assert settings.auth.mode == "password"
    assert settings.database.password.get_secret_value()
    assert settings.extractors.crawl4ai_api_token is not None
    # An empty key, for a local server, counts as none.
    assert settings.llm.api_key is None


def test_setup_keeps_existing_files(tmp_path: Path) -> None:
    # As Docker creates a missing bind-mounted directory.
    tmp_path.chmod(0o755)
    (tmp_path / "db_password").write_text("in use\n")
    (tmp_path / "auth_password_hash").write_text("$argon2id$kept\n")

    result = runner.invoke(app, ["setup", str(tmp_path)], input="key\n")

    assert result.exit_code == 0, result.output
    assert (tmp_path / "db_password").read_text() == "in use\n"
    assert (tmp_path / "auth_password_hash").read_text() == "$argon2id$kept\n"
    assert "Login password" not in result.output
    assert (tmp_path / "llm_api_key").read_text() == "key\n"
    assert tmp_path.stat().st_mode & 0o777 == 0o700


def test_setup_asks_again_for_an_empty_password(tmp_path: Path) -> None:
    result = runner.invoke(app, ["setup", str(tmp_path)], input="\n\n")

    assert result.exit_code != 0
    assert not (tmp_path / "auth_password_hash").exists()


def test_setup_as_root_hands_the_files_back_even_when_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owned: list[Path] = []
    monkeypatch.setattr("os.geteuid", lambda: 0)
    monkeypatch.setattr("os.chown", lambda path, uid, gid: owned.append(Path(path)))
    directory = tmp_path / "secrets"

    # No input: the login password prompt is aborted, as by Ctrl-C.
    result = runner.invoke(app, ["setup", str(directory)], input="")

    assert result.exit_code != 0
    assert directory in owned
    assert directory / "db_password" in owned


# --- export and import -----------------------------------------------------------


def clear_all(session: Session) -> None:
    for archived in reversed(TABLES):
        session.execute(delete(archived))
    session.flush()


def test_export_and_import_through_a_file(
    cli: Invoke, session: Session, make: Factories, tmp_path: Path
) -> None:
    make.source("Followed")
    make.interest(topic="AI")
    path = tmp_path / "brzask.jsonl.gz"

    exported = cli("export", str(path))
    clear_all(session)
    imported = cli("import", str(path))

    assert exported.exit_code == 0, exported.output
    assert f"Wrote {path}" in exported.stderr
    assert imported.exit_code == 0, imported.output
    assert "sources" in imported.stdout
    assert session.scalars(select(Source.name)).all() == ["Followed"]
    assert not list(tmp_path.glob("*.partial"))


def test_export_names_the_file_by_date(
    cli: Invoke, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = cli("export")

    assert result.exit_code == 0, result.output
    assert [p.name for p in tmp_path.iterdir()] == [
        f"brzask-{datetime.now(UTC).date().isoformat()}.jsonl.gz"
    ]


def test_export_refuses_to_overwrite(cli: Invoke, tmp_path: Path) -> None:
    path = tmp_path / "kept.jsonl.gz"
    path.write_bytes(b"precious")

    result = cli("export", str(path))

    assert result.exit_code == 1
    assert "already exists" in result.stderr
    assert path.read_bytes() == b"precious"


def test_export_to_stdout_is_only_the_archive(cli: Invoke, make: Factories) -> None:
    make.source("Followed")

    result = cli("export", "-")

    assert result.exit_code == 0, result.stderr
    first = json.loads(gzip.decompress(result.stdout_bytes).splitlines()[0])
    assert first["format"] == "brzask-export"
    assert "sources" in result.stderr


def test_import_from_stdin(cli: Invoke, session: Session, make: Factories) -> None:
    make.interest(topic="AI")
    data = cli("export", "-").stdout_bytes
    clear_all(session)

    result = runner.invoke(app, ["import", "-"], input=data)

    assert result.exit_code == 0, result.output
    assert session.scalars(select(Interest.topic)).all() == ["AI"]
    assert "sign in again" in result.stdout


def test_import_error_exits_1_with_the_message(
    cli: Invoke, make: Factories, tmp_path: Path
) -> None:
    make.interest(topic="AI")
    path = tmp_path / "a.jsonl.gz"
    cli("export", str(path))

    result = cli("import", str(path))

    assert result.exit_code == 1
    assert "Error: the database is not empty: interests" in result.stderr
    assert "Traceback" not in result.output


def test_import_of_a_missing_file(cli: Invoke, tmp_path: Path) -> None:
    result = cli("import", str(tmp_path / "nope.jsonl.gz"))

    assert result.exit_code == 1
    assert "Error: cannot read" in result.stderr


def test_export_to_a_place_it_cannot_write(cli: Invoke, tmp_path: Path) -> None:
    result = cli("export", str(tmp_path / "missing-directory" / "a.jsonl.gz"))

    assert result.exit_code == 1
    assert "Error: cannot write" in result.stderr
    assert "Traceback" not in result.output


def test_export_after_a_killed_one(cli: Invoke, tmp_path: Path) -> None:
    path = tmp_path / "a.jsonl.gz"
    leftover = tmp_path / "a.jsonl.gz.partial"
    leftover.write_bytes(b"half")

    result = cli("export", str(path))

    assert result.exit_code == 0, result.output
    assert gzip.decompress(path.read_bytes()).startswith(b'{"format":"brzask-export"')
    assert leftover.read_bytes() == b"half"  # not this run's file to delete
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.jsonl.gz", "a.jsonl.gz.partial"]


def test_subscriptions_copy(cli: Invoke, session: Session, make: Factories) -> None:
    make.source("A")
    make.default_profile_of(make.user("anna"))
    session.commit()

    result = cli("subscriptions", "copy", "--from", "owner/main", "--to", "anna/main")

    assert result.exit_code == 0, result.output
    assert result.stdout == "Copied 1 sources from owner/main to anna/main.\n"


def test_sources_list_by_profile(cli: Invoke, session: Session, make: Factories) -> None:
    make.source("Mine")
    anna = make.default_profile_of(make.user("anna"))
    make.source("Hers", profile=anna)
    session.commit()

    mine = cli("sources", "list").stdout
    hers = cli("sources", "list", "--profile", "anna/main").stdout

    assert "Mine" in mine and "Hers" not in mine
    assert "Hers" in hers and "Mine" not in hers
