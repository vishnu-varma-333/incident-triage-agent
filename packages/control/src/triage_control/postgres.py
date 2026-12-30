"""Postgres ledger with the behaviour of InMemoryIncidentRepository.

No application locks: the unique constraints decide who creates an incident, and row locks order
writes to one incident. Every operation opens its own connection, so an instance holds only the
DSN and can be shared between threads."""

import math
import re
from typing import Any
from uuid import UUID, uuid4, uuid5

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from triage_domain import (
    TERMINAL_STATUSES,
    AlertEvent,
    Hypothesis,
    HypothesisStatus,
    Incident,
    IncidentStatus,
    SnapshotRef,
    ensure_transition,
    fingerprint,
    workflow_id,
)
from triage_reasoning.schemas import HypothesisDraft

from triage_control.contracts import InvestigationRecord, ProposalRecord, StatusRecord
from triage_control.repository import (
    AuditEntry,
    Claim,
    IncidentDetail,
    IncidentSummary,
    UnknownIncidentError,
)

_HYPOTHESIS_NAMESPACE = UUID("6f1c3a52-9d0e-4b7a-a1f4-2c8e5d9b7e13")
_ALIAS = re.compile(r"E([1-9][0-9]{0,5})")
_TERMINAL = sorted(status.value for status in TERMINAL_STATUSES)
# A lost race is followed by a committed winner, so a retry normally succeeds at once.
_CLAIM_ATTEMPTS = 50

_Connection = psycopg.Connection[dict[str, Any]]


def _clean(value: Any) -> Any:
    """Postgres TEXT and JSONB cannot hold NUL. Alert text and model output are untrusted."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_clean(key): _clean(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_clean(item) for item in value]
    return value


def _jsonb(value: Any) -> Jsonb:
    return Jsonb(_clean(value))


def _incident_uuid(text: str) -> UUID:
    try:
        return UUID(text)
    except ValueError:
        raise UnknownIncidentError(text) from None


def _lock_incident(connection: _Connection, identifier: UUID) -> IncidentStatus:
    """Held until commit. Does not block inserts that only reference the incident."""
    row = connection.execute(
        "SELECT status FROM incidents WHERE incident_id = %s FOR NO KEY UPDATE", (identifier,)
    ).fetchone()
    if row is None:
        raise UnknownIncidentError(str(identifier))
    return IncidentStatus(row["status"])


def _audit(
    connection: _Connection, identifier: UUID, event_type: str, detail: dict[str, Any]
) -> None:
    connection.execute(
        "INSERT INTO audit_log (incident_id, event_type, detail) VALUES (%s, %s, %s)",
        (identifier, event_type, _jsonb(detail)),
    )


def _claim_of(row: dict[str, Any], *, created: bool) -> Claim:
    return Claim(
        incident_id=str(row["incident_id"]),
        workflow_id=row["temporal_workflow_id"],
        created=created,
    )


def _known_alert(connection: _Connection, alert_id: str) -> Claim | None:
    row = connection.execute(
        "SELECT i.incident_id, i.temporal_workflow_id FROM alert_events a "
        "JOIN incidents i USING (incident_id) WHERE a.alert_id = %s",
        (alert_id,),
    ).fetchone()
    return None if row is None else _claim_of(row, created=False)


def _add_alert(connection: _Connection, alert: AlertEvent, identifier: UUID) -> bool:
    """False if the alert_id is already recorded."""
    cursor = connection.execute(
        "INSERT INTO alert_events (alert_id, incident_id, payload) VALUES (%s, %s, %s) "
        "ON CONFLICT (alert_id) DO NOTHING",
        (alert.alert_id, identifier, _jsonb(alert.model_dump(mode="json"))),
    )
    return cursor.rowcount == 1


def _try_claim(connection: _Connection, alert: AlertEvent) -> Claim | None:
    """One attempt inside one transaction. None means a concurrent writer won: try again."""
    if known := _known_alert(connection, alert.alert_id):
        return known
    key = fingerprint(alert)
    # FOR SHARE stops the incident closing before this alert is committed to it. If it is
    # closing right now, Postgres waits, rechecks the status and returns no row.
    active = connection.execute(
        "SELECT incident_id, temporal_workflow_id FROM incidents "
        "WHERE fingerprint = %s AND status <> ALL(%s) FOR SHARE",
        (key, _TERMINAL),
    ).fetchone()
    if active is not None:
        if _add_alert(connection, alert, active["incident_id"]):
            return _claim_of(active, created=False)
        return None

    recurrence = 0
    while True:
        chosen = workflow_id(alert, recurrence=recurrence)
        taken = connection.execute(
            "SELECT 1 FROM incidents WHERE temporal_workflow_id = %s", (chosen,)
        ).fetchone()
        if taken is None:
            break
        recurrence += 1
    # No conflict target: either the one-active-per-fingerprint index or the workflow ID.
    created = connection.execute(
        "INSERT INTO incidents "
        "(incident_id, fingerprint, service_name, status, temporal_workflow_id) "
        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING "
        "RETURNING incident_id, temporal_workflow_id",
        (uuid4(), key, alert.service_name, IncidentStatus.COALESCING.value, chosen),
    ).fetchone()
    if created is None:
        return None
    if not _add_alert(connection, alert, created["incident_id"]):
        # The same alert_id landed elsewhere meanwhile; do not leave an empty incident behind.
        raise psycopg.Rollback()
    return _claim_of(created, created=True)


def _snapshot_ids(aliases: list[str], manifest: tuple[SnapshotRef, ...]) -> tuple[str, ...]:
    """Alias E<n> is the n-th manifest entry. Citations of anything else are dropped."""
    found: dict[str, None] = {}
    for alias in aliases:
        match = _ALIAS.fullmatch(alias)
        if match and (position := int(match[1])) <= len(manifest):
            found[manifest[position - 1].snapshot_id] = None
    return tuple(found)


def _hypothesis(
    identifier: UUID, position: int, draft: HypothesisDraft, manifest: tuple[SnapshotRef, ...]
) -> Hypothesis:
    supporting = _snapshot_ids(draft.supporting, manifest)
    refuting = _snapshot_ids(draft.refuting, manifest)
    status = HypothesisStatus(draft.status)
    unproven = (status is HypothesisStatus.SUPPORTED and not supporting) or (
        status is HypothesisStatus.REFUTED and not refuting
    )
    confidence = 0.0 if math.isnan(draft.confidence) else min(max(draft.confidence, 0.0), 1.0)
    return Hypothesis(
        hypothesis_id=uuid5(_HYPOTHESIS_NAMESPACE, f"{identifier}:{position}"),
        incident_id=identifier,
        claim=_clean(draft.claim) or "(no claim stated)",
        status=HypothesisStatus.INCONCLUSIVE if unproven else status,
        supporting_snapshot_ids=supporting,
        refuting_snapshot_ids=refuting,
        confidence=confidence,
    )


class PostgresIncidentRepository:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def _connect(self, *, autocommit: bool = False) -> _Connection:
        """As a context manager: commits on success, rolls back on error, then closes."""
        return psycopg.connect(self.dsn, autocommit=autocommit, row_factory=dict_row)

    def claim_incident(self, alert: AlertEvent) -> Claim:
        with self._connect(autocommit=True) as connection:
            for _ in range(_CLAIM_ATTEMPTS):
                claim = None
                with connection.transaction():
                    claim = _try_claim(connection, alert)
                    if claim is None:
                        raise psycopg.Rollback()
                if claim is not None:
                    return claim
        raise RuntimeError(f"could not claim an incident for alert {alert.alert_id!r}")

    def record_status(self, record: StatusRecord) -> None:
        identifier = _incident_uuid(record.incident_id)
        with self._connect() as connection:
            current = _lock_incident(connection, identifier)
            if current == record.status:
                return
            ensure_transition(current, record.status)
            connection.execute(
                "UPDATE incidents SET status = %s, updated_at = clock_timestamp() "
                "WHERE incident_id = %s",
                (record.status.value, identifier),
            )
            _audit(
                connection,
                identifier,
                "status",
                {"status": record.status.value, **record.detail},
            )

    def record_investigation(self, record: InvestigationRecord) -> None:
        identifier = _incident_uuid(record.incident_id)
        manifest = record.result.manifest
        hypotheses = [
            _hypothesis(identifier, position, draft, manifest)
            for position, draft in enumerate(record.result.hypotheses, 1)
        ]
        with self._connect() as connection:
            _lock_incident(connection, identifier)
            connection.execute(
                "INSERT INTO investigations (incident_id, record) VALUES (%s, %s::json) "
                "ON CONFLICT (incident_id) DO UPDATE "
                "SET record = excluded.record, recorded_at = now()",
                (identifier, record.model_dump_json()),
            )
            # Evidence is only ever added: a snapshot once recorded stays on the ledger.
            for ref in manifest:
                connection.execute(
                    "INSERT INTO evidence_snapshots "
                    "(incident_id, snapshot_id, tool_name, args_hash, s3_uri, sha256) "
                    "VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (incident_id, snapshot_id) DO NOTHING",
                    (
                        identifier,
                        ref.snapshot_id,
                        ref.tool_name,
                        ref.args_hash,
                        ref.uri,
                        ref.snapshot_id,
                    ),
                )
            connection.execute("DELETE FROM hypotheses WHERE incident_id = %s", (identifier,))
            for item in hypotheses:
                connection.execute(
                    "INSERT INTO hypotheses (hypothesis_id, incident_id, claim, status, "
                    "supporting_snapshot_ids, refuting_snapshot_ids, confidence) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (
                        item.hypothesis_id,
                        identifier,
                        item.claim,
                        item.status.value,
                        list(item.supporting_snapshot_ids),
                        list(item.refuting_snapshot_ids),
                        item.confidence,
                    ),
                )

    def record_proposal(self, record: ProposalRecord) -> None:
        identifier = _incident_uuid(record.incident_id)
        proposal_id = UUID(record.proposal_id)
        with self._connect() as connection:
            _lock_incident(connection, identifier)
            before = connection.execute(
                "SELECT approval_status FROM remediation_proposals WHERE proposal_id = %s",
                (proposal_id,),
            ).fetchone()
            if before is not None and before["approval_status"] not in (
                "PENDING",
                record.approval_status,
            ):
                return  # a stale retry arriving after the decision: keep the decision
            draft = record.draft
            written = connection.execute(
                "INSERT INTO remediation_proposals AS p (proposal_id, incident_id, action_type, "
                "target_service, environment, rollback_plan, diff_payload, opa_decision, "
                "approval_status, approver_id, expires_at, record, recorded_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::json, "
                "clock_timestamp()) "
                "ON CONFLICT (proposal_id) DO UPDATE SET "
                "action_type = excluded.action_type, "
                "target_service = excluded.target_service, "
                "environment = excluded.environment, "
                "rollback_plan = excluded.rollback_plan, "
                "diff_payload = excluded.diff_payload, "
                "opa_decision = excluded.opa_decision, "
                "approval_status = excluded.approval_status, "
                "approver_id = excluded.approver_id, "
                "expires_at = excluded.expires_at, "
                "record = excluded.record, "
                "recorded_at = excluded.recorded_at "
                "WHERE p.incident_id = excluded.incident_id",
                (
                    proposal_id,
                    identifier,
                    _clean(draft.action_type),
                    _clean(draft.target_service),
                    _clean(draft.environment),
                    _clean(draft.rollback_plan),
                    _jsonb(draft.diff_payload),
                    _jsonb(record.opa_decision.model_dump(mode="json")),
                    record.approval_status,
                    _clean(record.approver_id),
                    record.expires_at,
                    record.model_dump_json(),
                ),
            )
            if written.rowcount != 1:
                raise ValueError(f"proposal {record.proposal_id} belongs to another incident")
            if before is None or before["approval_status"] != record.approval_status:
                _audit(
                    connection,
                    identifier,
                    "proposal",
                    {
                        "proposal_id": record.proposal_id,
                        "approval_status": record.approval_status,
                        "approver_id": record.approver_id,
                        "rationale": record.rationale,
                    },
                )

    def get_incident(self, incident_id: str) -> IncidentDetail:
        identifier = _incident_uuid(incident_id)
        with self._connect() as connection:
            # One snapshot for all reads, so the status and its audit trail always agree.
            connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            row = connection.execute(
                "SELECT incident_id, fingerprint, service_name, status, temporal_workflow_id, "
                "created_at, updated_at, "
                "(SELECT count(*) FROM alert_events a WHERE a.incident_id = i.incident_id) "
                "AS alert_count FROM incidents i WHERE incident_id = %s",
                (identifier,),
            ).fetchone()
            if row is None:
                raise UnknownIncidentError(incident_id)
            alert_count = row.pop("alert_count")
            investigation = connection.execute(
                "SELECT record FROM investigations WHERE incident_id = %s", (identifier,)
            ).fetchone()
            proposal = connection.execute(
                "SELECT record FROM remediation_proposals "
                "WHERE incident_id = %s AND record IS NOT NULL "
                "ORDER BY recorded_at DESC LIMIT 1",
                (identifier,),
            ).fetchone()
            audit = connection.execute(
                "SELECT event_type, detail, recorded_at FROM audit_log "
                "WHERE incident_id = %s ORDER BY audit_id",
                (identifier,),
            ).fetchall()
        return IncidentDetail(
            incident=Incident.model_validate(row),
            alert_count=alert_count,
            investigation=None
            if investigation is None
            else InvestigationRecord.model_validate(investigation["record"]),
            proposal=None
            if proposal is None
            else ProposalRecord.model_validate(proposal["record"]),
            audit=tuple(AuditEntry.model_validate(entry) for entry in audit),
        )

    def list_incidents(self, limit: int = 50) -> tuple[IncidentSummary, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT incident_id, fingerprint, service_name, status, temporal_workflow_id, "
                "created_at, updated_at, "
                "(SELECT count(*) FROM alert_events a WHERE a.incident_id = i.incident_id) "
                "AS alert_count FROM incidents i "
                "ORDER BY created_at DESC, incident_id DESC LIMIT %s",
                (max(limit, 0),),
            ).fetchall()
        summaries = []
        for row in rows:
            alert_count = row.pop("alert_count")
            summaries.append(
                IncidentSummary(incident=Incident.model_validate(row), alert_count=alert_count)
            )
        return tuple(summaries)
