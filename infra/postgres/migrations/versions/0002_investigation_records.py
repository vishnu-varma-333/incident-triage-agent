"""Full investigation and proposal records for the API, and the indexes its reads need."""

from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    # JSON, not JSONB: it is only ever read back whole, and JSONB rejects the \u0000 that
    # model output or telemetry can contain.
    op.execute("""
    CREATE TABLE investigations (
        incident_id UUID PRIMARY KEY REFERENCES incidents,
        record      JSON NOT NULL,
        recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""")
    op.execute("""
    ALTER TABLE remediation_proposals
        ADD COLUMN record JSON,
        ADD COLUMN recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()""")
    op.execute("CREATE INDEX alert_events_incident ON alert_events (incident_id)")
    op.execute("CREATE INDEX audit_log_incident ON audit_log (incident_id, audit_id)")
    op.execute("CREATE INDEX hypotheses_incident ON hypotheses (incident_id)")
    op.execute("CREATE INDEX proposals_incident ON remediation_proposals (incident_id)")
    op.execute("CREATE INDEX incidents_newest ON incidents (created_at DESC, incident_id DESC)")


def downgrade() -> None:
    for index in (
        "incidents_newest",
        "proposals_incident",
        "hypotheses_incident",
        "audit_log_incident",
        "alert_events_incident",
    ):
        op.execute(f"DROP INDEX {index}")
    op.execute("ALTER TABLE remediation_proposals DROP COLUMN record, DROP COLUMN recorded_at")
    op.execute("DROP TABLE investigations")
