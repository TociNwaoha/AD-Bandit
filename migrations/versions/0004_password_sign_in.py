"""password sign-in, and deleting what was read from Meta"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TABLES = [
    "passwords",
    "browser_sessions",
    "password_links",
    "sign_in_attempts",
    "deletion_requests",
]


def _user_exists(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["user_id"], ["users.id"], name=f"fk_{table}_user_id", ondelete="CASCADE"
    )


def upgrade() -> None:
    op.create_table(
        "passwords",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("hash", sa.Text(), nullable=False),
        _user_exists("passwords"),
        sa.PrimaryKeyConstraint("user_id", name="pk_passwords"),
    )
    for table in ("browser_sessions", "password_links"):
        op.create_table(
            table,
            sa.Column("token_hash", sa.Text(), nullable=False),
            sa.Column("user_id", sa.Uuid(), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            _user_exists(table),
            sa.PrimaryKeyConstraint("token_hash", name=f"pk_{table}"),
        )
        op.create_index(f"ix_{table}_user_id", table, ["user_id"])
    op.create_table(
        "sign_in_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_sign_in_attempts"),
    )
    op.create_index("ix_sign_in_attempts_email", "sign_in_attempts", ["email"])
    op.create_table(
        "deletion_requests",
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("code", name="pk_deletion_requests"),
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {', '.join(TABLES)} TO adbandit_app")

    op.add_column("connections", sa.Column("network_user_id", sa.Text(), nullable=True))
    op.create_index("ix_connections_network_user_id", "connections", ["network_user_id"])
    # Meta names a person, not a workspace, so their sign-ins must be findable across workspaces.
    # Read only: deleting still needs the workspace to be chosen.
    op.execute(
        "CREATE POLICY of_meta_user ON connections FOR SELECT TO adbandit_app USING ("
        "network = 'meta' AND "
        "network_user_id = NULLIF(current_setting('app.meta_user_id', true), ''))"
    )


def downgrade() -> None:
    op.execute("DROP POLICY of_meta_user ON connections")
    op.drop_index("ix_connections_network_user_id", table_name="connections")
    op.drop_column("connections", "network_user_id")
    for table in reversed(TABLES):
        op.drop_table(table)
