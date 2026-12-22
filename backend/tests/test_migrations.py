from collections.abc import Iterator

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, inspect, make_url, text
from sqlalchemy.pool import NullPool
from typer.testing import CliRunner

import brzask.db.models  # noqa: F401  (registers the tables)
from brzask.cli import app
from brzask.db.base import Base
from brzask.db.migrations import (
    alembic_config,
    current_revision,
    known_revisions,
    migrate,
    update_vector_extension,
)


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_engine(empty_database_url, poolclass=NullPool)
    yield engine
    engine.dispose()


def head() -> str | None:
    return ScriptDirectory.from_config(alembic_config("postgresql://")).get_current_head()


def test_migrate_twice_creates_the_schema_once(empty_database_url: str, engine: Engine) -> None:
    migrate(empty_database_url)
    migrate(empty_database_url)

    assert current_revision(empty_database_url) == head()
    tables = set(inspect(engine).get_table_names())
    assert tables == set(Base.metadata.tables) | {"alembic_version"}
    with engine.connect() as connection:
        extensions = connection.execute(text("SELECT extname FROM pg_extension")).scalars()
        assert "vector" in set(extensions)


def test_migrate_leaves_the_vector_extension_at_the_shipped_version(
    empty_database_url: str, engine: Engine
) -> None:
    migrate(empty_database_url)

    assert update_vector_extension(empty_database_url) is None
    with engine.connect() as connection:
        installed, default = connection.execute(
            text(
                "SELECT installed_version, default_version"
                " FROM pg_available_extensions WHERE name = 'vector'"
            )
        ).one()
    assert installed == default


def test_migrations_match_the_models(empty_database_url: str, engine: Engine) -> None:
    migrate(empty_database_url)

    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        differences = compare_metadata(context, Base.metadata)

    assert differences == [], "models changed: run `alembic revision --autogenerate`"


def test_constraints_from_the_models_exist(empty_database_url: str, engine: Engine) -> None:
    migrate(empty_database_url)

    checks = {check["name"] for check in inspect(engine).get_check_constraints("profile_articles")}
    assert {
        "ck_profile_articles_article_state",
        "ck_profile_articles_digest_date_and_position",
        "ck_profile_articles_only_shown_articles_in_digest",
    } <= checks
    with engine.connect() as connection:
        column_type = connection.execute(
            text(
                "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid = 'article_embeddings'::regclass AND attname = 'embedding'"
            )
        ).scalar_one()
    assert column_type == "vector(768)"
    indexes = {index["name"] for index in inspect(engine).get_indexes("users")}
    assert "uq_users_lower_username" in indexes
    unique = {c["name"] for c in inspect(engine).get_unique_constraints("api_tokens")}
    assert "uq_api_tokens_user_id_name" in unique
    checks = {check["name"] for check in inspect(engine).get_check_constraints("subscriptions")}
    assert {
        "ck_subscriptions_subscription_status",
        "ck_subscriptions_subscription_origin",
    } <= checks


def test_downgrade_and_upgrade_again(empty_database_url: str, engine: Engine) -> None:
    config = alembic_config(empty_database_url)
    command.upgrade(config, "head")
    command.downgrade(config, "base")

    assert set(inspect(engine).get_table_names()) == {"alembic_version"}

    command.upgrade(config, "head")
    assert current_revision(empty_database_url) == head()


def test_vectors_move_to_their_own_table_and_back(empty_database_url: str, engine: Engine) -> None:
    config = alembic_config(empty_database_url)
    command.upgrade(config, "87fe06d6643f")  # vectors on articles
    vector = "[" + ",".join(["0.5"] * 4 + ["0"] * 764) + "]"
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO articles (link, title, embedding, embedding_model) VALUES "
                "('https://a.example/1', 'With', :vector, 'google/gemini-embedding-001'), "
                "('https://a.example/2', 'Without', NULL, NULL)"
            ),
            {"vector": vector},
        )

    command.upgrade(config, "9fb9574849ff")
    with engine.connect() as connection:
        moved = connection.execute(
            text(
                "SELECT a.title, e.model FROM article_embeddings e "
                "JOIN articles a ON a.id = e.article_id"
            )
        ).all()
    assert [tuple(row) for row in moved] == [("With", "google/gemini-embedding-001")]

    command.downgrade(config, "87fe06d6643f")
    with engine.connect() as connection:
        back = connection.execute(
            text("SELECT title, embedding_model, embedding IS NOT NULL FROM articles ORDER BY id")
        ).all()
    assert [tuple(row) for row in back] == [
        ("With", "google/gemini-embedding-001", True),
        ("Without", None, False),
    ]


def test_manual_rejections_take_discoverys_action_name(
    empty_database_url: str, engine: Engine
) -> None:
    config = alembic_config(empty_database_url)
    command.upgrade(config, "01745d57d6ab")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO change_log (actor, action, entity_type, status) VALUES "
                "('user', 'source.rejected', 'source', 'applied'), "
                "('pipeline:discovery', 'source.reject', 'source', 'applied'), "
                "('user', 'source.mute', 'source', 'applied')"
            )
        )

    command.upgrade(config, "91bf7f43d22e")

    with engine.connect() as connection:
        actions = connection.execute(text("SELECT action FROM change_log ORDER BY id")).all()
    assert [row[0] for row in actions] == ["source.reject", "source.reject", "source.mute"]


def test_users_take_over_existing_sessions_and_tokens(
    empty_database_url: str, engine: Engine
) -> None:
    config = alembic_config(empty_database_url)
    command.upgrade(config, "b74fbe791275")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO login_sessions (token_hash, expires_at) "
                "VALUES ('h1', now() + interval '1 day')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO api_tokens (name, prefix, token_hash, scope) VALUES "
                "('a', 'brz_a', 'ta', 'read'), ('b', 'brz_b', 'tb', 'write')"
            )
        )

    command.upgrade(config, "head")

    with engine.connect() as connection:
        users = connection.execute(
            text("SELECT id, username, role, password_hash FROM users")
        ).all()
        assert [tuple(row)[1:] for row in users] == [("owner", "admin", None)]
        owner_id = users[0][0]
        owners = connection.execute(
            text("SELECT user_id FROM login_sessions UNION ALL SELECT user_id FROM api_tokens")
        ).scalars()
        assert list(owners) == [owner_id] * 3


def test_users_downgrade_refuses_a_second_user(empty_database_url: str, engine: Engine) -> None:
    config = alembic_config(empty_database_url)
    command.upgrade(config, "head")
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO users (username, role) VALUES ('alice', 'member')"))

    with pytest.raises(RuntimeError, match="more than one user"):
        command.downgrade(config, "b74fbe791275")

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM users WHERE username = 'alice'"))
    command.downgrade(config, "b74fbe791275")
    unique = {c["name"] for c in inspect(engine).get_unique_constraints("api_tokens")}
    assert "uq_api_tokens_name" in unique


def test_reader_state_moves_to_the_owners_main_profile(
    empty_database_url: str, engine: Engine
) -> None:
    config = alembic_config(empty_database_url)
    command.upgrade(config, "33d0668fdb03")
    with engine.begin() as connection:
        owner_id = connection.execute(text("SELECT id FROM users")).scalar_one()
        connection.execute(
            text(
                "INSERT INTO articles (link, title, state, shown_at, opened_at, digest_date, "
                "digest_position, digest_title, summary, why_it_matters, topic, rank) VALUES "
                "('https://a.example/1', 'Shown', 'shown', '2026-11-20 06:00+00', "
                "'2026-11-20 09:00+00', '2026-11-20', 1, 'Tytuł', 'Sum', 'Why', 'AI', 3), "
                "('https://a.example/2', 'Seen', 'seen', NULL, NULL, NULL, NULL, NULL, NULL, "
                "NULL, NULL, NULL)"
            )
        )
        connection.execute(text("INSERT INTO interests (topic) VALUES ('AI')"))
        connection.execute(
            text(
                "INSERT INTO api_tokens (user_id, name, prefix, token_hash, scope) "
                "VALUES (:owner, 'a', 'brz_a', 'ta', 'read')"
            ),
            {"owner": owner_id},
        )
        connection.execute(
            text("INSERT INTO deep_dives (article_id) SELECT id FROM articles WHERE state='shown'")
        )
        connection.execute(
            text(
                "INSERT INTO conversations (article_id) SELECT id FROM articles "
                "WHERE state = 'shown'"
            )
        )

    command.upgrade(config, "head")

    with engine.connect() as connection:
        profiles = connection.execute(text("SELECT id, user_id, slug FROM profiles")).all()
        assert [tuple(row)[1:] for row in profiles] == [(owner_id, "main")]
        main = profiles[0][0]
        rows = connection.execute(
            text(
                "SELECT pa.profile_id, a.title, pa.state, pa.shown_at IS NOT NULL, "
                "pa.opened_at IS NOT NULL, pa.digest_date::text, pa.digest_position, "
                "pa.digest_title, pa.summary, pa.why_it_matters, pa.topic, pa.rank "
                "FROM profile_articles pa JOIN articles a ON a.id = pa.article_id ORDER BY a.id"
            )
        ).all()
        assert [tuple(row) for row in rows] == [
            (main, "Shown", "shown", True, True, "2026-11-20", 1, "Tytuł", "Sum", "Why", "AI", 3),
            (main, "Seen", "seen", False, False, None, None, None, None, None, None, None),
        ]
        owned = connection.execute(
            text(
                "SELECT profile_id FROM interests UNION ALL SELECT profile_id FROM api_tokens "
                "UNION ALL SELECT profile_id FROM deep_dives "
                "UNION ALL SELECT profile_id FROM conversations"
            )
        ).scalars()
        assert list(owned) == [main] * 4
        columns = {column["name"] for column in inspect(engine).get_columns("articles")}
        assert "opened_at" not in columns


def test_profiles_downgrade_refuses_a_second_profile(
    empty_database_url: str, engine: Engine
) -> None:
    config = alembic_config(empty_database_url)
    command.upgrade(config, "head")
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO profiles (user_id, slug, name) SELECT id, 'fun', 'Fun' FROM users")
        )
        connection.execute(
            text("INSERT INTO articles (link, title) VALUES ('https://a.example/1', 'A')")
        )
        connection.execute(
            text(
                "INSERT INTO profile_articles (profile_id, article_id, opened_at) "
                "SELECT p.id, a.id, '2026-11-20 09:00+00' FROM profiles p, articles a "
                "WHERE p.slug = 'main'"
            )
        )

    with pytest.raises(RuntimeError, match="more than one profile"):
        command.downgrade(config, "33d0668fdb03")

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM profiles WHERE slug = 'fun'"))
    command.downgrade(config, "33d0668fdb03")
    with engine.connect() as connection:
        opened = connection.execute(text("SELECT opened_at IS NOT NULL FROM articles")).scalar()
    assert opened is True


def test_source_status_moves_to_the_owners_subscription(
    empty_database_url: str, engine: Engine
) -> None:
    config = alembic_config(empty_database_url)
    command.upgrade(config, "ef8ab28d56f3")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO sources (name, url, status, origin, origin_detail, note) VALUES "
                "('A', 'https://a.example/feed', 'active', 'manual', NULL, NULL), "
                "('M', 'https://m.example/feed', 'muted', 'manual', NULL, 'too loud'), "
                "('P', 'https://p.example/feed', 'pending', 'discovery', 'llm-online: AI', "
                "'fits'), "
                "('R', 'https://r.example/feed', 'rejected', 'visited', NULL, 'off topic'), "
                "('D', 'https://d.example/feed', 'dead', 'opml', NULL, 'marked dead: 404')"
            )
        )
        connection.execute(
            text("INSERT INTO articles (link, title) VALUES ('https://a.example/1', 'A')")
        )
        connection.execute(
            text(
                "INSERT INTO article_briefs (article_id, gist, points, caveats, chapters, "
                "basis, model) SELECT id, 'g', '[]', '[]', '[]', 'full_text', 'm' FROM articles"
            )
        )

    command.upgrade(config, "head")

    with engine.connect() as connection:
        main = connection.execute(text("SELECT id FROM profiles")).scalar_one()
        rows = connection.execute(
            text(
                "SELECT s.name, s.status, s.health_note, sub.profile_id, sub.status, "
                "sub.origin, sub.origin_detail, sub.note FROM sources s "
                "JOIN subscriptions sub ON sub.source_id = s.id ORDER BY s.name"
            )
        ).all()
        assert [tuple(row) for row in rows] == [
            ("A", "active", None, main, "active", "manual", None, None),
            ("D", "dead", "marked dead: 404", main, "active", "opml", None, None),
            ("M", "active", None, main, "muted", "manual", None, "too loud"),
            ("P", "active", None, main, "pending", "discovery", "llm-online: AI", "fits"),
            ("R", "active", None, main, "rejected", "visited", None, "off topic"),
        ]
        language = connection.execute(text("SELECT language FROM article_briefs")).scalar_one()
        assert language == "en"
    columns = {column["name"] for column in inspect(engine).get_columns("sources")}
    assert {"origin", "origin_detail", "note"}.isdisjoint(columns)


def test_subscriptions_downgrade_refuses_a_second_profiles_subscription(
    empty_database_url: str, engine: Engine
) -> None:
    config = alembic_config(empty_database_url)
    command.upgrade(config, "head")
    with engine.begin() as connection:
        connection.execute(
            text("INSERT INTO profiles (user_id, slug, name) SELECT id, 'fun', 'Fun' FROM users")
        )
        connection.execute(
            text(
                "INSERT INTO sources (name, url, status) "
                "VALUES ('M', 'https://m.example/f', 'active')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO subscriptions (profile_id, source_id, status, origin, note) "
                "SELECT p.id, s.id, 'muted', 'manual', 'quiet' FROM profiles p, sources s"
            )
        )

    with pytest.raises(RuntimeError, match="subscribed in more than one profile"):
        command.downgrade(config, "ef8ab28d56f3")

    with engine.begin() as connection:
        connection.execute(
            text(
                "DELETE FROM subscriptions WHERE profile_id = "
                "(SELECT id FROM profiles WHERE slug = 'fun')"
            )
        )
        connection.execute(text("DELETE FROM profiles WHERE slug = 'fun'"))
    command.downgrade(config, "ef8ab28d56f3")
    with engine.connect() as connection:
        row = connection.execute(text("SELECT status, origin, note FROM sources")).one()
    assert tuple(row) == ("muted", "manual", "quiet")


def test_cli_migrate_uses_the_database_settings(
    empty_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = make_url(empty_database_url)
    for key, value in {
        "DB_HOST": url.host,
        "DB_PORT": url.port,
        "DB_NAME": url.database,
        "DB_USER": url.username,
        "DB_PASSWORD": url.password,
    }.items():
        monkeypatch.setenv(key, str(value))

    result = CliRunner().invoke(app, ["migrate"])

    assert result.exit_code == 0, result.output
    assert current_revision(empty_database_url) == head()


def test_migrate_logs_only_meaningful_lines(
    empty_database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO"):
        migrate(empty_database_url)

    messages = [record.getMessage() for record in caplog.records]
    assert any(message.startswith("Running upgrade") for message in messages)
    assert not any(message.startswith(("Context impl", "Will assume")) for message in messages)


def test_known_revisions_are_the_head_and_everything_before_it() -> None:
    known = known_revisions()
    assert head() in known
    first = [
        r
        for r in ScriptDirectory.from_config(alembic_config("postgresql://")).walk_revisions()
        if r.down_revision is None
    ]
    assert first[0].revision in known
    assert "ffffffffffff" not in known
