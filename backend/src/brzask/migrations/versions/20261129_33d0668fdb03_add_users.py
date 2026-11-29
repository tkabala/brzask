"""add users

Logins belong to users. The first one, the admin `owner`, takes every existing
session and token; its password comes from AUTH_PASSWORD_HASH at the next start.

Revision ID: 33d0668fdb03
Revises: b74fbe791275
Create Date: 2026-11-29 21:15:24.166318
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "33d0668fdb03"
down_revision: str | None = "b74fbe791275"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column(
            "username",
            sa.Text(),
            nullable=False,
            comment="Unique ignoring case, as people type names.",
        ),
        sa.Column(
            "password_hash",
            sa.Text(),
            nullable=True,
            comment="Argon2 hash; null when a proxy authenticates or no password is set yet.",
        ),
        sa.Column(
            "role", sa.Enum("admin", "member", name="user_role", native_enum=False), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "disabled_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Set while the user may not log in.",
        ),
        sa.CheckConstraint("role IN ('admin', 'member')", name=op.f("ck_users_user_role")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
    )
    op.create_index(
        "uq_users_lower_username", "users", [sa.literal_column("lower(username)")], unique=True
    )
    op.execute("INSERT INTO users (username, role) VALUES ('owner', 'admin')")
    owner = "(SELECT id FROM users WHERE username = 'owner')"

    op.add_column(
        "api_tokens",
        sa.Column("user_id", sa.BigInteger(), nullable=True, comment="Who the token acts as."),
    )
    op.execute(f"UPDATE api_tokens SET user_id = {owner}")  # noqa: S608 (a constant)
    op.alter_column("api_tokens", "user_id", nullable=False)
    op.alter_column(
        "api_tokens",
        "name",
        existing_type=sa.Text(),
        comment="Unique per user.",
        existing_nullable=False,
    )
    op.drop_constraint(op.f("uq_api_tokens_name"), "api_tokens", type_="unique")
    op.create_unique_constraint(
        op.f("uq_api_tokens_user_id_name"), "api_tokens", ["user_id", "name"]
    )
    op.create_foreign_key(
        op.f("fk_api_tokens_user_id_users"),
        "api_tokens",
        "users",
        ["user_id"],
        ["id"],
        ondelete="CASCADE",
    )

    op.add_column("login_sessions", sa.Column("user_id", sa.BigInteger(), nullable=True))
    op.execute(f"UPDATE login_sessions SET user_id = {owner}")  # noqa: S608 (a constant)
    op.alter_column("login_sessions", "user_id", nullable=False)
    op.create_index(op.f("ix_login_sessions_user_id"), "login_sessions", ["user_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_login_sessions_user_id_users"),
        "login_sessions",
        "users",
        ["user_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    users = op.get_bind().execute(sa.text("SELECT count(*) FROM users")).scalar_one()
    if users > 1:
        raise RuntimeError("cannot downgrade: more than one user exists; remove the others first")
    op.drop_constraint(
        op.f("fk_login_sessions_user_id_users"), "login_sessions", type_="foreignkey"
    )
    op.drop_index(op.f("ix_login_sessions_user_id"), table_name="login_sessions")
    op.drop_column("login_sessions", "user_id")
    op.drop_constraint(op.f("fk_api_tokens_user_id_users"), "api_tokens", type_="foreignkey")
    op.drop_constraint(op.f("uq_api_tokens_user_id_name"), "api_tokens", type_="unique")
    op.create_unique_constraint(op.f("uq_api_tokens_name"), "api_tokens", ["name"])
    op.alter_column(
        "api_tokens",
        "name",
        existing_type=sa.Text(),
        comment=None,
        existing_comment="Unique per user.",
        existing_nullable=False,
    )
    op.drop_column("api_tokens", "user_id")
    op.drop_index("uq_users_lower_username", table_name="users")
    op.drop_table("users")
