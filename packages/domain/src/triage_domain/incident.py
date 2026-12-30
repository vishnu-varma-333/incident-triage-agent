from uuid import UUID

from pydantic import AwareDatetime

from triage_domain.base import DomainModel
from triage_domain.states import IncidentStatus, ensure_transition


class Incident(DomainModel):
    incident_id: UUID
    fingerprint: str
    service_name: str
    status: IncidentStatus
    temporal_workflow_id: str
    created_at: AwareDatetime
    updated_at: AwareDatetime

    def transition(self, target: IncidentStatus, at: AwareDatetime) -> "Incident":
        """Return a copy in the new state. The caller supplies time (workflow determinism)."""
        ensure_transition(self.status, target)
        return self.model_copy(update={"status": target, "updated_at": at})
