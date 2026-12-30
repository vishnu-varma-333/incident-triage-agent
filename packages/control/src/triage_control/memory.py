"""In-memory ledger: the reference behaviour, used by tests that need no database."""

import threading
from datetime import UTC, datetime
from uuid import uuid4

from triage_domain import (
    TERMINAL_STATUSES,
    AlertEvent,
    Incident,
    IncidentStatus,
    fingerprint,
    workflow_id,
)

from triage_control.contracts import InvestigationRecord, ProposalRecord, StatusRecord
from triage_control.repository import (
    AuditEntry,
    Claim,
    IncidentDetail,
    IncidentSummary,
    UnknownIncidentError,
)


class InMemoryIncidentRepository:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._incidents: dict[str, Incident] = {}
        self._alerts: dict[str, str] = {}
        self._investigations: dict[str, InvestigationRecord] = {}
        self._proposals: dict[str, ProposalRecord] = {}
        self._audit: dict[str, list[AuditEntry]] = {}

    def claim_incident(self, alert: AlertEvent) -> Claim:
        with self._lock:
            if known := self._alerts.get(alert.alert_id):
                return self._claim(known, created=False)
            key = fingerprint(alert)
            active = next(
                (
                    i
                    for i, incident in self._incidents.items()
                    if incident.fingerprint == key and incident.status not in TERMINAL_STATUSES
                ),
                None,
            )
            if active:
                self._alerts[alert.alert_id] = active
                return self._claim(active, created=False)
            base = workflow_id(alert)
            used = {i.temporal_workflow_id for i in self._incidents.values()}
            recurrence = 0
            while (chosen := workflow_id(alert, recurrence=recurrence)) in used:
                recurrence += 1
            assert chosen.startswith(base)  # noqa: S101
            identifier, now = str(uuid4()), datetime.now(UTC)
            self._incidents[identifier] = Incident.model_validate(
                {
                    "incident_id": identifier,
                    "fingerprint": key,
                    "service_name": alert.service_name,
                    "status": IncidentStatus.COALESCING,
                    "temporal_workflow_id": chosen,
                    "created_at": now,
                    "updated_at": now,
                }
            )
            self._alerts[alert.alert_id] = identifier
            return self._claim(identifier, created=True)

    def _claim(self, identifier: str, *, created: bool) -> Claim:
        chosen = self._incidents[identifier].temporal_workflow_id
        return Claim(incident_id=identifier, workflow_id=chosen, created=created)

    def _find(self, identifier: str) -> Incident:
        if identifier not in self._incidents:
            raise UnknownIncidentError(identifier)
        return self._incidents[identifier]

    def _log(self, identifier: str, event_type: str, detail: dict[str, object]) -> None:
        entry = AuditEntry.model_validate(
            {"event_type": event_type, "detail": detail, "recorded_at": datetime.now(UTC)}
        )
        self._audit.setdefault(identifier, []).append(entry)

    def record_status(self, record: StatusRecord) -> None:
        with self._lock:
            incident = self._find(record.incident_id)
            if incident.status == record.status:
                return
            self._incidents[record.incident_id] = incident.transition(
                record.status, datetime.now(UTC)
            )
            self._log(
                record.incident_id, "status", {"status": record.status.value, **record.detail}
            )

    def record_investigation(self, record: InvestigationRecord) -> None:
        with self._lock:
            self._find(record.incident_id)
            self._investigations[record.incident_id] = record

    def record_proposal(self, record: ProposalRecord) -> None:
        with self._lock:
            self._find(record.incident_id)
            before = self._proposals.get(record.incident_id)
            if (
                before is not None
                and before.proposal_id == record.proposal_id
                and before.approval_status not in ("PENDING", record.approval_status)
            ):
                return  # a stale retry arriving after the decision: keep the decision
            self._proposals[record.incident_id] = record
            if before is None or before.approval_status != record.approval_status:
                self._log(
                    record.incident_id,
                    "proposal",
                    {
                        "proposal_id": record.proposal_id,
                        "approval_status": record.approval_status,
                        "approver_id": record.approver_id,
                        "rationale": record.rationale,
                    },
                )

    def get_incident(self, incident_id: str) -> IncidentDetail:
        with self._lock:
            return IncidentDetail(
                incident=self._find(incident_id),
                alert_count=list(self._alerts.values()).count(incident_id),
                investigation=self._investigations.get(incident_id),
                proposal=self._proposals.get(incident_id),
                audit=tuple(self._audit.get(incident_id, ())),
            )

    def list_incidents(self, limit: int = 50) -> tuple[IncidentSummary, ...]:
        with self._lock:
            newest = list(self._incidents.items())[::-1][:limit]
            return tuple(
                IncidentSummary(
                    incident=incident, alert_count=list(self._alerts.values()).count(identifier)
                )
                for identifier, incident in newest
            )
