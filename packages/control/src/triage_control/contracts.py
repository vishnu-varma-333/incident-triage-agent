"""Names and payloads shared by the API, the workflow and the activities."""

from pydantic import AwareDatetime, Field, JsonValue
from triage_domain import AlertEvent, IncidentStatus, PolicyDecision, SnapshotRef
from triage_domain.base import DomainModel
from triage_reasoning.graph import InvestigationResult, ProposalDraft

TASK_QUEUE = "incident-triage"
WORKFLOW_NAME = "IncidentTriageWorkflow"

SIGNAL_ADD_ALERT = "add_alert"
SIGNAL_APPROVE = "approve_remediation"
SIGNAL_REJECT = "reject_remediation"
QUERY_STATE = "get_state"

# Activity names. The workflow calls activities by name so it never imports their I/O code.
COLLECT_EVIDENCE = "collect_initial_evidence"
RUN_REASONING = "run_reasoning_graph"
EVALUATE_POLICY = "evaluate_opa_policy"
RECORD_STATUS = "record_status"
RECORD_INVESTIGATION = "record_investigation"
RECORD_PROPOSAL = "record_proposal"


class WorkflowInput(DomainModel):
    incident_id: str
    first_alert: AlertEvent
    coalesce_seconds: int = Field(default=10, ge=0)
    approval_ttl_seconds: int = Field(default=1800, gt=0)


class Decision(DomainModel):
    """Payload of the approve and reject signals. approver_id comes from authentication."""

    proposal_id: str
    approver_id: str = Field(min_length=1)
    rationale: str = Field(default="", max_length=2000)


class WorkflowState(DomainModel):
    status: IncidentStatus
    alert_count: int
    proposal_id: str | None = None
    expires_at: AwareDatetime | None = None


class CollectInput(DomainModel):
    incident_id: str
    alert: AlertEvent


class ReasoningInput(DomainModel):
    incident_id: str
    alert: AlertEvent
    manifest: tuple[SnapshotRef, ...]


class PolicyInput(DomainModel):
    draft: ProposalDraft


class StatusRecord(DomainModel):
    incident_id: str
    status: IncidentStatus
    detail: dict[str, JsonValue] = Field(default_factory=dict)


class InvestigationRecord(DomainModel):
    incident_id: str
    result: InvestigationResult


class ProposalRecord(DomainModel):
    """Written when drafted, after the policy verdict, and again after the human decision."""

    incident_id: str
    proposal_id: str
    draft: ProposalDraft
    opa_decision: PolicyDecision
    approval_status: str  # an ApprovalStatus value
    approver_id: str | None = None
    rationale: str = ""
    expires_at: AwareDatetime
