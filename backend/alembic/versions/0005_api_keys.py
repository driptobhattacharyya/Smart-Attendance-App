"""API keys: machine callers with a closed permission set; ``api_key`` audit actors.

Revision ID: 0005
Revises: 0004
"""

from sqlalchemy import text

from alembic import op
from app.core.rls import tenant_table_statements

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

# A frozen copy of app.rbac.permissions.API_KEY_PERMISSIONS: widening it takes a migration.
KEY_PERMISSIONS = (
    "ARRAY['people.manage', 'attendance.view.org', 'reports.export', 'integrations.read']::text[]"
)


def _owner_roles(sql: str) -> list[str]:
    # roles has FORCED row level security, which binds the table owner running this migration
    # too; lift it for this one statement, inside the migration's transaction.
    return [
        "ALTER TABLE roles NO FORCE ROW LEVEL SECURITY",
        sql,
        "ALTER TABLE roles FORCE ROW LEVEL SECURITY",
    ]


def upgrade() -> None:
    statements = [
        f"""CREATE TABLE api_keys (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id uuid NOT NULL REFERENCES organizations (id),
            name text NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
            prefix text NOT NULL,
            token_hash text NOT NULL,
            permissions text[] NOT NULL
                CHECK (cardinality(permissions) > 0 AND permissions <@ {KEY_PERMISSIONS}),
            created_by uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            last_used_at timestamptz,
            expires_at timestamptz,
            revoked_at timestamptz,
            FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, id)
        )""",
        "CREATE UNIQUE INDEX api_keys_token_hash_key ON api_keys (token_hash)",
        "CREATE INDEX api_keys_org_created_idx ON api_keys (org_id, created_at DESC, id DESC)",
        # Keys are revoked, never deleted.
        *tenant_table_statements("api_keys", app_privileges="SELECT, INSERT, UPDATE"),
        "ALTER TABLE audit_log DROP CONSTRAINT audit_log_actor_kind_check",
        "ALTER TABLE audit_log ADD CONSTRAINT audit_log_actor_kind_check "
        "CHECK (actor_kind IN ('user', 'system', 'device', 'api_key'))",
        # Existing organizations: the owner role gains integrations.read, as new signups do.
        # Admin and custom roles are left alone.
        *_owner_roles(
            "UPDATE roles SET permissions = array_append(permissions, 'integrations.read') "
            "WHERE key = 'owner' AND builtin AND NOT 'integrations.read' = ANY (permissions)"
        ),
    ]
    for statement in statements:
        op.execute(text(statement))


def downgrade() -> None:
    statements = [
        *_owner_roles(
            "UPDATE roles SET permissions = array_remove(permissions, 'integrations.read')"
        ),
        # audit_log is append-only, so rows written by keys stay; the old rule binds new rows.
        "ALTER TABLE audit_log DROP CONSTRAINT audit_log_actor_kind_check",
        "ALTER TABLE audit_log ADD CONSTRAINT audit_log_actor_kind_check "
        "CHECK (actor_kind IN ('user', 'system', 'device')) NOT VALID",
        "DROP TABLE IF EXISTS api_keys",
    ]
    for statement in statements:
        op.execute(text(statement))
