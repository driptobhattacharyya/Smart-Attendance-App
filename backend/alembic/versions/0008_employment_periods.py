"""Employment periods: every stretch a person was enabled, so each disabled gap keeps no attendance
rows, not only the latest one. ``users.reenabled_at`` (0007) is no longer read; a later migration
drops it.

Revision ID: 0008
Revises: 0007
"""

from sqlalchemy import text

from alembic import op
from app.core.rls import tenant_table_statements

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        """CREATE TABLE employment_periods (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id uuid NOT NULL REFERENCES organizations (id),
            user_id uuid NOT NULL,
            started_at timestamptz NOT NULL DEFAULT now(),
            ended_at timestamptz,
            FOREIGN KEY (org_id, user_id) REFERENCES users (org_id, id)
        )""",
        "CREATE INDEX employment_periods_user_idx ON employment_periods (user_id, started_at)",
        # users has FORCED row level security, which binds the table owner running this
        # migration too; lift it for the backfill, inside the migration's transaction. The new
        # table gets its own policy after the backfill.
        "ALTER TABLE users NO FORCE ROW LEVEL SECURITY",
        # The same answers as 0007's rule: from creation through the disable of a disabled person;
        # someone re-enabled (both dates set) has one period up to the disable and one from the
        # re-enable. disabled_at without reenabled_at on an enabled person was a re-enable before
        # 0007, which kept no gap.
        """INSERT INTO employment_periods (org_id, user_id, started_at, ended_at)
           SELECT org_id, id, created_at,
                  CASE WHEN status = 'disabled' OR reenabled_at IS NOT NULL THEN disabled_at END
             FROM users""",
        """INSERT INTO employment_periods (org_id, user_id, started_at)
           SELECT org_id, id, reenabled_at FROM users
            WHERE status <> 'disabled' AND disabled_at IS NOT NULL AND reenabled_at IS NOT NULL""",
        "ALTER TABLE users FORCE ROW LEVEL SECURITY",
        # Requests open (create, re-enable) and close (disable) periods; nothing deletes one.
        *tenant_table_statements("employment_periods", app_privileges="SELECT, INSERT, UPDATE"),
    ]
    for statement in statements:
        op.execute(text(statement))


def downgrade() -> None:
    op.execute(text("DROP TABLE IF EXISTS employment_periods"))
