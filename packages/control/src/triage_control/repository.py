"""The incident ledger: what the API reads and the activities write.

Every write is idempotent, because Temporal retries activities and alert sources redeliver."""

from typing import Protocol

from pydantic import AwareDatetime, JsonValue
from triage_domain import AlertEvent, Incident
from triage_domain.base import DomainModel

from triage_control.contracts import InvestigationRecord, ProposalRecord, StatusRecord


class Claim(DomainModel):
    incident_id: str
    workflow_id: str
    created: bool
    """True only for the call that created the incident."""


class AuditEntry(DomainModel):
    event_type: str
    detail: dict[str, JsonValue]
    recorded_at: AwareDatetime


class IncidentDetail(DomainModel):
    incident: Incident
    alert_count: int
    investigation: InvestigationRecord | None
    proposal: ProposalRecord | None
    audit: tuple[AuditEntry, ...]


class IncidentSummary(DomainModel):
    incident: Incident
    alert_count: int


class UnknownIncidentError(LookupError):
    pass


class IncidentRepository(Protocol):
    def claim_incident(self, alert: AlertEvent) -> Claim:
        """Atomically attach the alert to the active incident with the same fingerprint, or
        create one (workflow ID from triage_domain.workflow_id, counting earlier closed
        incidents in the bucket as recurrences). A redelivered alert_id returns its original
        incident and is not counted twice, even if that incident has since closed."""
        ...

    def record_status(self, record: StatusRecord) -> None:
        """Apply a legal state transition and append one audit entry, atomically. Repeating the
        current status does nothing. An illegal one raises IllegalTransitionError."""
        ...

    def record_investigation(self, record: InvestigationRecord) -> None:
        """Store snapshots and hypotheses, and the full result for the API. Upsert."""
        ...

    def record_proposal(self, record: ProposalRecord) -> None:
        """Upsert by proposal_id, with an audit entry when the approval status changes."""
        ...

    def get_incident(self, incident_id: str) -> IncidentDetail:
        """Raises UnknownIncidentError, also for text that is not a UUID."""
        ...

    def list_incidents(self, limit: int = 50) -> tuple[IncidentSummary, ...]:
        """Newest first."""
        ...
