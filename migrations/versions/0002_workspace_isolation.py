"""workspace isolation

The application connects as adbandit_app, which can only touch rows of the workspace named in
app.workspace_id. Any new table with a workspace_id needs the same policy; a test checks this.
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = [
    "connections",
    "ad_accounts",
    "campaign_plans",
    "network_campaigns",
    "network_objects",
    "changes",
    "daily_metrics",
    "brands",
    "brand_memories",
    "experiments",
    "audit_events",
]
WORKSPACE = "NULLIF(current_setting('app.workspace_id', true), '')::uuid"
USER = "NULLIF(current_setting('app.user_id', true), '')::uuid"


def upgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'adbandit_app') THEN
                CREATE ROLE adbandit_app NOLOGIN;
            END IF;
        END $$
    """)
    op.execute("GRANT adbandit_app TO CURRENT_USER")
    op.execute("GRANT USAGE ON SCHEMA public TO adbandit_app")

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY own_workspace ON {table} TO adbandit_app "
            f"USING (workspace_id = {WORKSPACE}) WITH CHECK (workspace_id = {WORKSPACE})"
        )
        allowed = "SELECT, INSERT" if table == "audit_events" else "SELECT, INSERT, UPDATE, DELETE"
        op.execute(f"GRANT {allowed} ON {table} TO adbandit_app")

    # People can also see which workspaces they belong to before choosing one.
    op.execute("ALTER TABLE memberships ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY own_workspace ON memberships TO adbandit_app "
        f"USING (workspace_id = {WORKSPACE}) WITH CHECK (workspace_id = {WORKSPACE})"
    )
    op.execute(
        f"CREATE POLICY own_memberships ON memberships FOR SELECT TO adbandit_app "
        f"USING (user_id = {USER})"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON memberships TO adbandit_app")

    op.execute("ALTER TABLE workspaces ENABLE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY own_workspace ON workspaces TO adbandit_app "
        f"USING (id = {WORKSPACE}) WITH CHECK (id = {WORKSPACE})"
    )
    op.execute(
        "CREATE POLICY member_of ON workspaces FOR SELECT TO adbandit_app "
        f"USING (id IN (SELECT workspace_id FROM memberships WHERE user_id = {USER}))"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON workspaces TO adbandit_app")

    # Not tied to one workspace. The job queue is never exposed through the API.
    op.execute("GRANT SELECT, INSERT, UPDATE ON users, jobs, simulated_objects TO adbandit_app")
    op.execute("GRANT USAGE ON SEQUENCE jobs_id_seq TO adbandit_app")


def downgrade() -> None:
    # The role stays, because other databases on the same server may use it.
    for table in [*TABLES, "memberships", "workspaces"]:
        op.execute(f"DROP POLICY own_workspace ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute("DROP POLICY own_memberships ON memberships")
    op.execute("DROP POLICY member_of ON workspaces")
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM adbandit_app")
    op.execute("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM adbandit_app")
    op.execute("REVOKE USAGE ON SCHEMA public FROM adbandit_app")
