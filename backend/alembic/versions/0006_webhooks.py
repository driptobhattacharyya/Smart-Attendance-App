"""Outgoing webhooks: endpoints (secret encrypted with the data key) and a delivery outbox.

Revision ID: 0006
Revises: 0005
"""

from sqlalchemy import text

from alembic import op
from app.core.rls import APP_ROLE, tenant_table_statements

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

# A frozen copy of app.integrations.webhooks.EVENT_TYPES: adding an event type takes a migration.
EVENT_TYPES = (
    "ARRAY['person.created', 'person.updated', 'person.disabled', 'attendance.checked_in', "
    "'attendance.checked_out', 'attendance.day_corrected', 'request.decided', "
    "'attendance.period_locked']::text[]"
)


def upgrade() -> None:
    statements = [
        f"""CREATE TABLE webhook_endpoints (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id uuid NOT NULL REFERENCES organizations (id),
            url text NOT NULL CHECK (length(url) BETWEEN 1 AND 2048),
            secret_enc bytea NOT NULL,
            events text[] NOT NULL
                CHECK (cardinality(events) > 0 AND events <@ {EVENT_TYPES}),
            active boolean NOT NULL DEFAULT true,
            created_by uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            disabled_reason text,
            consecutive_failures integer NOT NULL DEFAULT 0,
            failing_since timestamptz,
            UNIQUE (org_id, id),
            FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, id)
        )""",
        "CREATE INDEX webhook_endpoints_org_created_idx "
        "ON webhook_endpoints (org_id, created_at DESC, id DESC)",
        """CREATE TABLE webhook_deliveries (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id uuid NOT NULL REFERENCES organizations (id),
            endpoint_id uuid NOT NULL,
            event_id uuid NOT NULL,
            event_type text NOT NULL,
            payload jsonb NOT NULL,
            status text NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'delivered', 'failed')),
            attempts integer NOT NULL DEFAULT 0,
            next_attempt_at timestamptz NOT NULL DEFAULT now(),
            last_status integer,
            last_error text,
            created_at timestamptz NOT NULL DEFAULT now(),
            delivered_at timestamptz,
            FOREIGN KEY (org_id, endpoint_id) REFERENCES webhook_endpoints (org_id, id)
                ON DELETE CASCADE
        )""",
        # The delivery job's claim (each active endpoint's oldest due rows), the deliveries
        # list, and the retention job.
        "CREATE INDEX webhook_deliveries_endpoint_due_idx "
        "ON webhook_deliveries (endpoint_id, next_attempt_at) WHERE status = 'pending'",
        "CREATE INDEX webhook_deliveries_endpoint_idx "
        "ON webhook_deliveries (endpoint_id, created_at DESC, id DESC)",
        "CREATE INDEX webhook_deliveries_delivered_idx ON webhook_deliveries (org_id, delivered_at) "
        "WHERE status = 'delivered'",
        "CREATE INDEX webhook_deliveries_undelivered_idx ON webhook_deliveries (org_id, created_at) "
        "WHERE status <> 'delivered'",
        # Requests manage endpoints (never rewrite a secret) and only ever add deliveries; the
        # delivery and retention jobs write the rest with the system role.
        *tenant_table_statements("webhook_endpoints", app_privileges="SELECT, INSERT, DELETE"),
        "GRANT UPDATE (url, events, active, disabled_reason, consecutive_failures, "
        f"failing_since) ON webhook_endpoints TO {APP_ROLE}",
        *tenant_table_statements("webhook_deliveries", app_privileges="SELECT, INSERT"),
    ]
    for statement in statements:
        op.execute(text(statement))


def downgrade() -> None:
    for statement in (
        "DROP TABLE IF EXISTS webhook_deliveries",
        "DROP TABLE IF EXISTS webhook_endpoints",
    ):
        op.execute(text(statement))
