"""add subscriptions and brief language

`sources` becomes the catalogue of feeds, shared by every profile: its status
says only whether the feed still works (`active` or `dead`). What a reader
decided about a feed (active, pending, rejected, muted), where it came from and
why moves to `subscriptions`, all of it into the first admin's `main`. Briefs
are kept per language, and a run can be started for a single profile.

Revision ID: 6df20a8d8469
Revises: ef8ab28d56f3
Create Date: 2026-11-30 13:57:30.533124
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6df20a8d8469"
down_revision: str | None = "ef8ab28d56f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The first admin's `main`: the only reader before profiles existed.
_DEFAULT_PROFILE = (
    "(SELECT p.id FROM profiles p JOIN users u ON u.id = p.user_id "
    "WHERE u.role = 'admin' ORDER BY u.id, p.position, p.id LIMIT 1)"
)


def _digest_language() -> str:
    """The instance's digest language, which every existing brief was written in."""
    try:
        from brzask.config import get_settings

        return get_settings().digest.language
    except Exception:  # settings that do not load must not block the migration
        return "en"


def upgrade() -> None:
    op.create_table(
        "subscriptions",
        sa.Column("profile_id", sa.BigInteger(), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("origin", sa.String(), nullable=False),
        sa.Column(
            "origin_detail",
            sa.Text(),
            nullable=True,
            comment="Which discovery adapter or interest proposed the source.",
        ),
        sa.Column("note", sa.Text(), nullable=True, comment="Reason for the current status."),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "origin IN ('manual', 'discovery', 'visited', 'opml')",
            name=op.f("ck_subscriptions_subscription_origin"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'pending', 'rejected', 'muted')",
            name=op.f("ck_subscriptions_subscription_status"),
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["profiles.id"],
            name=op.f("fk_subscriptions_profile_id_profiles"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["sources.id"],
            name=op.f("fk_subscriptions_source_id_sources"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("profile_id", "source_id", name=op.f("pk_subscriptions")),
    )
    op.create_index(
        op.f("ix_subscriptions_source_id_status"), "subscriptions", ["source_id", "status"]
    )
    op.execute(
        f"INSERT INTO subscriptions SELECT {_DEFAULT_PROFILE}, id, "  # noqa: S608 (fixed text)
        "CASE WHEN status IN ('muted', 'pending', 'rejected') THEN status ELSE 'active' END, "
        "origin, origin_detail, CASE WHEN status = 'dead' THEN NULL ELSE note END, "
        "created_at, updated_at FROM sources "
        f"WHERE {_DEFAULT_PROFILE} IS NOT NULL"
    )

    op.add_column(
        "sources",
        sa.Column("health_note", sa.Text(), nullable=True, comment="Why the feed was marked dead."),
    )
    op.add_column(
        "sources",
        sa.Column(
            "added_by", sa.BigInteger(), nullable=True, comment="The user who put the feed in."
        ),
    )
    op.create_foreign_key(
        op.f("fk_sources_added_by_users"),
        "sources",
        "users",
        ["added_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_constraint(op.f("ck_sources_source_status"), "sources", type_="check")
    op.execute("UPDATE sources SET health_note = note WHERE status = 'dead'")
    op.execute("UPDATE sources SET status = 'active' WHERE status <> 'dead'")
    op.alter_column("sources", "status", server_default="active")
    op.create_check_constraint(
        op.f("ck_sources_source_health"), "sources", "status IN ('active', 'dead')"
    )
    op.drop_column("sources", "note")
    op.drop_column("sources", "origin_detail")
    op.drop_column("sources", "origin")

    op.add_column(
        "article_briefs",
        sa.Column(
            "language",
            sa.Text(),
            nullable=True,
            comment="Language of the brief ('en', 'pl').",
        ),
    )
    op.execute(
        sa.text("UPDATE article_briefs SET language = :language").bindparams(
            language=_digest_language()
        )
    )
    op.alter_column("article_briefs", "language", nullable=False)
    op.drop_constraint(op.f("pk_article_briefs"), "article_briefs", type_="primary")
    op.create_primary_key(op.f("pk_article_briefs"), "article_briefs", ["article_id", "language"])

    op.add_column(
        "runs",
        sa.Column(
            "profile_id",
            sa.BigInteger(),
            nullable=True,
            comment="The only profile of a run started for one; "
            "null when it ran for every profile.",
        ),
    )
    op.create_foreign_key(
        op.f("fk_runs_profile_id_profiles"),
        "runs",
        "profiles",
        ["profile_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    bind = op.get_bind()
    shared = bind.execute(
        sa.text(
            "SELECT count(*) FROM (SELECT source_id FROM subscriptions GROUP BY source_id "
            "HAVING count(*) > 1) s"
        )
    ).scalar_one()
    if shared:
        raise RuntimeError(
            f"{shared} sources are subscribed in more than one profile; a database before "
            "subscriptions keeps one status per source. Remove the other profiles' "
            "subscriptions first."
        )
    languages = bind.execute(
        sa.text(
            "SELECT count(*) FROM (SELECT article_id FROM article_briefs GROUP BY article_id "
            "HAVING count(*) > 1) b"
        )
    ).scalar_one()
    if languages:
        raise RuntimeError(
            f"{languages} articles have briefs in more than one language; a database before "
            "brief languages keeps one brief per article. Delete the extra briefs first."
        )

    op.drop_constraint(op.f("fk_runs_profile_id_profiles"), "runs", type_="foreignkey")
    op.drop_column("runs", "profile_id")

    op.drop_constraint(op.f("pk_article_briefs"), "article_briefs", type_="primary")
    op.drop_column("article_briefs", "language")
    op.create_primary_key(op.f("pk_article_briefs"), "article_briefs", ["article_id"])

    op.add_column("sources", sa.Column("origin", sa.String(), nullable=True))
    op.add_column(
        "sources",
        sa.Column(
            "origin_detail",
            sa.Text(),
            nullable=True,
            comment="Which discovery adapter or interest proposed the source.",
        ),
    )
    op.add_column(
        "sources",
        sa.Column("note", sa.Text(), nullable=True, comment="Reason for the current status."),
    )
    op.drop_constraint(op.f("ck_sources_source_health"), "sources", type_="check")
    op.alter_column("sources", "status", server_default=None)
    # A dead feed stays dead; otherwise the subscription's status comes back.
    op.execute(
        "UPDATE sources s SET origin = coalesce(sub.origin, 'manual'), "
        "origin_detail = sub.origin_detail, "
        "status = CASE WHEN s.status = 'dead' THEN 'dead' ELSE coalesce(sub.status, 'active') END, "
        "note = CASE WHEN s.status = 'dead' THEN s.health_note ELSE sub.note END "
        "FROM sources s2 LEFT JOIN subscriptions sub ON sub.source_id = s2.id "
        "WHERE s2.id = s.id"
    )
    op.alter_column("sources", "origin", nullable=False)
    op.create_check_constraint(
        op.f("ck_sources_source_origin"),
        "sources",
        "origin IN ('manual', 'discovery', 'visited', 'opml')",
    )
    op.create_check_constraint(
        op.f("ck_sources_source_status"),
        "sources",
        "status IN ('active', 'pending', 'rejected', 'muted', 'dead')",
    )
    op.drop_constraint(op.f("fk_sources_added_by_users"), "sources", type_="foreignkey")
    op.drop_column("sources", "added_by")
    op.drop_column("sources", "health_note")

    op.drop_index(op.f("ix_subscriptions_source_id_status"), table_name="subscriptions")
    op.drop_table("subscriptions")
