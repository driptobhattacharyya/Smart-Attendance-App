"""Day rows that stay put: the re-enable date of a person (so the disabled gap keeps no rows) and
the office name and timezone a day row was computed for (so a locked CSV never changes).

Revision ID: 0007
Revises: 0006
"""

from sqlalchemy import text

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(text("ALTER TABLE users ADD COLUMN reenabled_at timestamptz"))
    op.execute(text("ALTER TABLE attendance_days ADD COLUMN office_name text, ADD COLUMN tz text"))


def downgrade() -> None:
    op.execute(
        text(
            "ALTER TABLE attendance_days DROP COLUMN IF EXISTS tz, "
            "DROP COLUMN IF EXISTS office_name"
        )
    )
    op.execute(text("ALTER TABLE users DROP COLUMN IF EXISTS reenabled_at"))
