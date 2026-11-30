"""add profiles and split articles

Every user gets a profile `main`. What one reader did with an article (its place
in the pool, the digest it was in, the opens) moves from `articles` to
`profile_articles`, all of it into the first admin's `main`. Interests, deep
dives, conversations and API tokens belong to a profile from now on.

Revision ID: ef8ab28d56f3
Revises: 33d0668fdb03
Create Date: 2026-11-30 09:27:32.143769
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "ef8ab28d56f3"
down_revision: str | None = "33d0668fdb03"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Per-reader columns that move between `articles` and `profile_articles`.
_MOVED = (
    "state, rank, shown_at, opened_at, brief_opened_at, digest_date, digest_position, "
    "digest_title, summary, why_it_matters, topic"
)

# The first admin's `main`: the only reader before profiles existed.
_DEFAULT_PROFILE = (
    "(SELECT p.id FROM profiles p JOIN users u ON u.id = p.user_id "
    "WHERE u.role = 'admin' ORDER BY u.id, p.position, p.id LIMIT 1)"
)


def upgrade() -> None:
    op.create_table(
        "profiles",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "slug",
            sa.Text(),
            nullable=False,
            comment="Unique per user; the profile's part of URLs.",
        ),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "language",
            sa.Text(),
            nullable=True,
            comment="Digest language ('en', 'pl'); null follows DIGEST_LANGUAGE.",
        ),
        sa.Column(
            "position",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
            comment="Order among the user's profiles.",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_profiles_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_profiles")),
        sa.UniqueConstraint("user_id", "slug", name=op.f("uq_profiles_user_id_slug")),
    )
    op.create_index(op.f("ix_profiles_user_id"), "profiles", ["user_id"], unique=False)
    op.execute("INSERT INTO profiles (user_id, slug, name) SELECT id, 'main', 'Main' FROM users")

    op.create_table(
        "profile_articles",
        sa.Column("profile_id", sa.BigInteger(), nullable=False),
        sa.Column("article_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "state",
            sa.Enum("seen", "shown", "repeat", name="article_state", native_enum=False),
            server_default="seen",
            nullable=False,
        ),
        sa.Column(
            "rank",
            sa.Integer(),
            nullable=True,
            comment="Position in the LLM ranking; set only for the top candidates.",
        ),
        sa.Column("shown_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "opened_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="First open; the preference signal.",
        ),
        sa.Column(
            "brief_opened_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="First view of the brief; a preference signal with opened_at.",
        ),
        sa.Column("digest_date", sa.Date(), nullable=True),
        sa.Column("digest_position", sa.Integer(), nullable=True),
        sa.Column(
            "digest_title", sa.Text(), nullable=True, comment="Title in the digest language."
        ),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("why_it_matters", sa.Text(), nullable=True),
        sa.Column("topic", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "state = 'shown' OR digest_date IS NULL",
            name=op.f("ck_profile_articles_only_shown_articles_in_digest"),
        ),
        sa.CheckConstraint(
            "state IN ('seen', 'shown', 'repeat')", name=op.f("ck_profile_articles_article_state")
        ),
        sa.CheckConstraint(
            "(digest_date IS NULL) = (digest_position IS NULL)",
            name=op.f("ck_profile_articles_digest_date_and_position"),
        ),
        sa.ForeignKeyConstraint(
            ["article_id"],
            ["articles.id"],
            name=op.f("fk_profile_articles_article_id_articles"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["profiles.id"],
            name=op.f("fk_profile_articles_profile_id_profiles"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("profile_id", "article_id", name=op.f("pk_profile_articles")),
        sa.UniqueConstraint(
            "profile_id",
            "digest_date",
            "digest_position",
            name=op.f("uq_profile_articles_profile_id_digest_date_digest_position"),
        ),
    )
    op.execute(
        f"INSERT INTO profile_articles (profile_id, article_id, {_MOVED}) "  # noqa: S608 (constants)
        f"SELECT {_DEFAULT_PROFILE}, id, {_MOVED} FROM articles "
        f"WHERE {_DEFAULT_PROFILE} IS NOT NULL"
    )
    op.create_index(
        op.f("ix_profile_articles_article_id"), "profile_articles", ["article_id"], unique=False
    )
    for column in ("brief_opened_at", "opened_at", "shown_at"):
        op.create_index(
            op.f(f"ix_profile_articles_profile_id_{column}"),
            "profile_articles",
            ["profile_id", column],
            unique=False,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )
    op.create_index(
        op.f("ix_profile_articles_profile_id_state"),
        "profile_articles",
        ["profile_id", "state"],
        unique=False,
    )

    # The columns' checks, unique constraint and indexes go with them.
    for column in _MOVED.split(", "):
        op.drop_column("articles", column)

    _own_by_profile(
        "api_tokens",
        "(SELECT p.id FROM profiles p WHERE p.user_id = api_tokens.user_id "
        "ORDER BY p.position, p.id LIMIT 1)",
        comment="The profile the token reads and changes; one of its user's.",
        index=True,
    )
    _own_by_profile("deep_dives", _DEFAULT_PROFILE, index=True)
    _own_by_profile("conversations", _DEFAULT_PROFILE)
    op.drop_constraint(op.f("uq_conversations_article_id"), "conversations", type_="unique")
    op.create_index(
        op.f("ix_conversations_article_id"), "conversations", ["article_id"], unique=False
    )
    op.create_unique_constraint(
        op.f("uq_conversations_profile_id_article_id"),
        "conversations",
        ["profile_id", "article_id"],
    )
    _own_by_profile("interests", _DEFAULT_PROFILE)
    op.alter_column(
        "interests",
        "topic",
        existing_type=sa.Text(),
        comment="Unique per profile ignoring case, as people type topics.",
        existing_comment="Unique ignoring case, as people type topics.",
        existing_nullable=False,
    )
    op.drop_index("uq_interests_lower_topic", table_name="interests")
    op.create_index(
        "uq_interests_profile_id_lower_topic",
        "interests",
        ["profile_id", sa.literal_column("lower(topic)")],
        unique=True,
    )

    op.add_column(
        "change_log",
        sa.Column(
            "profile_id",
            sa.BigInteger(),
            nullable=True,
            comment="The profile changed; null for shared sources and settings.",
        ),
    )
    op.create_foreign_key(
        op.f("fk_change_log_profile_id_profiles"),
        "change_log",
        "profiles",
        ["profile_id"],
        ["id"],
        ondelete="SET NULL",
    )


def _own_by_profile(
    table: str, profile: str, *, comment: str | None = None, index: bool = False
) -> None:
    """Add a non-null `profile_id` to `table`, filled with `profile` (an SQL expression)."""
    op.add_column(table, sa.Column("profile_id", sa.BigInteger(), nullable=True, comment=comment))
    op.execute(f"UPDATE {table} SET profile_id = {profile}")  # noqa: S608 (constants)
    op.alter_column(table, "profile_id", nullable=False, existing_comment=comment)
    if index:
        op.create_index(op.f(f"ix_{table}_profile_id"), table, ["profile_id"], unique=False)
    op.create_foreign_key(
        op.f(f"fk_{table}_profile_id_profiles"),
        table,
        "profiles",
        ["profile_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    profiles = op.get_bind().execute(sa.text("SELECT count(*) FROM profiles")).scalar_one()
    if profiles > 1:
        raise RuntimeError(
            "cannot downgrade: more than one profile exists; delete the others first"
        )

    op.drop_constraint(op.f("fk_change_log_profile_id_profiles"), "change_log", type_="foreignkey")
    op.drop_column("change_log", "profile_id")

    op.drop_index("uq_interests_profile_id_lower_topic", table_name="interests")
    op.create_index(
        "uq_interests_lower_topic", "interests", [sa.literal_column("lower(topic)")], unique=True
    )
    op.alter_column(
        "interests",
        "topic",
        existing_type=sa.Text(),
        comment="Unique ignoring case, as people type topics.",
        existing_comment="Unique per profile ignoring case, as people type topics.",
        existing_nullable=False,
    )
    op.drop_constraint(
        op.f("uq_conversations_profile_id_article_id"), "conversations", type_="unique"
    )
    op.drop_index(op.f("ix_conversations_article_id"), table_name="conversations")
    op.create_unique_constraint(
        op.f("uq_conversations_article_id"), "conversations", ["article_id"]
    )
    for table, indexed in (
        ("interests", False),
        ("conversations", False),
        ("deep_dives", True),
        ("api_tokens", True),
    ):
        op.drop_constraint(op.f(f"fk_{table}_profile_id_profiles"), table, type_="foreignkey")
        if indexed:
            op.drop_index(op.f(f"ix_{table}_profile_id"), table_name=table)
        op.drop_column(table, "profile_id")

    op.add_column(
        "articles",
        sa.Column(
            "state",
            sa.Enum("seen", "shown", "repeat", name="article_state", native_enum=False),
            server_default="seen",
            nullable=False,
        ),
    )
    op.add_column(
        "articles",
        sa.Column(
            "rank",
            sa.Integer(),
            nullable=True,
            comment="Position in the LLM ranking; set only for the top candidates.",
        ),
    )
    op.add_column("articles", sa.Column("shown_at", postgresql.TIMESTAMP(timezone=True)))
    op.add_column(
        "articles",
        sa.Column(
            "opened_at",
            postgresql.TIMESTAMP(timezone=True),
            comment="First open; the preference signal.",
        ),
    )
    op.add_column(
        "articles",
        sa.Column(
            "brief_opened_at",
            postgresql.TIMESTAMP(timezone=True),
            comment="First view of the brief; a preference signal with opened_at.",
        ),
    )
    op.add_column("articles", sa.Column("digest_date", sa.Date()))
    op.add_column("articles", sa.Column("digest_position", sa.Integer()))
    op.add_column(
        "articles", sa.Column("digest_title", sa.Text(), comment="Title in the digest language.")
    )
    op.add_column("articles", sa.Column("summary", sa.Text()))
    op.add_column("articles", sa.Column("why_it_matters", sa.Text()))
    op.add_column("articles", sa.Column("topic", sa.Text()))
    op.execute(
        f"UPDATE articles a SET ({_MOVED}) = (SELECT {_MOVED} FROM profile_articles pa "  # noqa: S608
        "WHERE pa.article_id = a.id) "
        "WHERE EXISTS (SELECT 1 FROM profile_articles pa WHERE pa.article_id = a.id)"
    )
    op.create_check_constraint(
        op.f("ck_articles_article_state"), "articles", "state IN ('seen', 'shown', 'repeat')"
    )
    op.create_check_constraint(
        op.f("ck_articles_digest_date_and_position"),
        "articles",
        "(digest_date IS NULL) = (digest_position IS NULL)",
    )
    op.create_check_constraint(
        op.f("ck_articles_only_shown_articles_in_digest"),
        "articles",
        "state = 'shown' OR digest_date IS NULL",
    )
    op.create_unique_constraint(
        op.f("uq_articles_digest_date_digest_position"),
        "articles",
        ["digest_date", "digest_position"],
    )
    for column in ("shown_at", "opened_at", "brief_opened_at"):
        op.create_index(
            op.f(f"ix_articles_{column}"),
            "articles",
            [column],
            unique=False,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )

    op.drop_table("profile_articles")
    op.drop_index(op.f("ix_profiles_user_id"), table_name="profiles")
    op.drop_table("profiles")
