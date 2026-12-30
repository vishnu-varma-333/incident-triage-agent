"""Control-plane tables."""

from alembic import op
from triage_domain import TERMINAL_STATUSES, ApprovalStatus, HypothesisStatus, IncidentStatus

revision = "0001"
down_revision = None


def _in(values: object) -> str:
    return ", ".join(f"'{value}'" for value in sorted(values))  # type: ignore[call-overload]


def upgrade() -> None:
    op.execute(f"""
    CREATE TABLE incidents (
        incident_id          UUID PRIMARY KEY,
        fingerprint          TEXT NOT NULL,
        service_name         TEXT NOT NULL,
        status               TEXT NOT NULL CHECK (status IN ({_in(IncidentStatus)})),
        temporal_workflow_id TEXT NOT NULL UNIQUE,
        created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at           TIMESTAMPTZ NOT NULL DEFAULT now()
    )""")
    # One ACTIVE incident per fingerprint; the same problem may recur after the last one closed.
    op.execute(f"""
    CREATE UNIQUE INDEX incidents_one_active_per_fingerprint ON incidents (fingerprint)
    WHERE status NOT IN ({_in(TERMINAL_STATUSES)})""")

    op.execute("""
    CREATE TABLE alert_events (
        alert_id    TEXT PRIMARY KEY,
        incident_id UUID NOT NULL REFERENCES incidents,
        payload     JSONB NOT NULL,
        received_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""")

    # Composite key: two incidents may legitimately record byte-identical responses.
    op.execute("""
    CREATE TABLE evidence_snapshots (
        incident_id UUID NOT NULL REFERENCES incidents,
        snapshot_id TEXT NOT NULL,
        tool_name   TEXT NOT NULL,
        args_hash   TEXT NOT NULL,
        s3_uri      TEXT NOT NULL,
        sha256      TEXT NOT NULL CHECK (sha256 = snapshot_id),
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (incident_id, snapshot_id)
    )""")

    op.execute(f"""
    CREATE TABLE hypotheses (
        hypothesis_id           UUID PRIMARY KEY,
        incident_id             UUID NOT NULL REFERENCES incidents,
        claim                   TEXT NOT NULL,
        status                  TEXT NOT NULL CHECK (status IN ({_in(HypothesisStatus)})),
        supporting_snapshot_ids TEXT[] NOT NULL DEFAULT '{{}}',
        refuting_snapshot_ids   TEXT[] NOT NULL DEFAULT '{{}}',
        confidence              DOUBLE PRECISION NOT NULL CHECK (confidence BETWEEN 0 AND 1)
    )""")

    op.execute(f"""
    CREATE TABLE remediation_proposals (
        proposal_id     UUID PRIMARY KEY,
        incident_id     UUID NOT NULL REFERENCES incidents,
        action_type     TEXT NOT NULL,
        target_service  TEXT NOT NULL,
        environment     TEXT NOT NULL,
        rollback_plan   TEXT NOT NULL CHECK (rollback_plan <> ''),
        diff_payload    JSONB NOT NULL,
        opa_decision    JSONB,
        approval_status TEXT NOT NULL CHECK (approval_status IN ({_in(ApprovalStatus)})),
        approver_id     TEXT,
        expires_at      TIMESTAMPTZ NOT NULL,
        CHECK (approval_status <> 'APPROVED' OR (
            approver_id IS NOT NULL
            AND COALESCE((opa_decision ->> 'allowed')::boolean, false)))
    )""")

    op.execute("""
    CREATE TABLE audit_log (
        audit_id    BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        incident_id UUID NOT NULL REFERENCES incidents,
        event_type  TEXT NOT NULL,
        detail      JSONB NOT NULL,
        recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""")
    op.execute("""
    CREATE FUNCTION audit_log_is_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN RAISE EXCEPTION 'audit_log is append-only'; END $$""")
    op.execute("""
    CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_is_append_only()""")
    op.execute("""
    CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_log_is_append_only()""")


def downgrade() -> None:
    for table in (
        "audit_log",
        "remediation_proposals",
        "hypotheses",
        "evidence_snapshots",
        "alert_events",
        "incidents",
    ):
        op.execute(f"DROP TABLE {table}")
    op.execute("DROP FUNCTION audit_log_is_append_only")
