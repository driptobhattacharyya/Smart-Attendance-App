"""Payroll period lock: attendance days on or before ``attendance_locked_through`` are frozen.

Revision ID: 0004
Revises: 0003
"""

from sqlalchemy import text

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(text("ALTER TABLE organizations ADD COLUMN attendance_locked_through date"))


def downgrade() -> None:
    op.execute(text("ALTER TABLE organizations DROP COLUMN IF EXISTS attendance_locked_through"))
