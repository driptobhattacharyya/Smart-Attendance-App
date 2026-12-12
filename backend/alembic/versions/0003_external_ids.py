"""External IDs: the join key between a user and the customer's HRMS record.

Revision ID: 0003
Revises: 0002
"""

from sqlalchemy import text

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(text("ALTER TABLE users ADD COLUMN external_id text"))
    op.execute(
        text(
            "ALTER TABLE users ADD CONSTRAINT users_external_id_check "
            "CHECK (external_id IS NULL OR (external_id = btrim(external_id) "
            "AND length(external_id) BETWEEN 1 AND 120))"
        )
    )
    op.execute(
        text(
            "CREATE UNIQUE INDEX users_org_external_id_key ON users (org_id, external_id) "
            "WHERE external_id IS NOT NULL"
        )
    )


def downgrade() -> None:
    op.execute(text("DROP INDEX IF EXISTS users_org_external_id_key"))
    op.execute(text("ALTER TABLE users DROP COLUMN IF EXISTS external_id"))
