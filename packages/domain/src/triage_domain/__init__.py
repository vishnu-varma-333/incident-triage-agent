"""Shared domain contracts. No I/O lives in this package."""

from triage_domain.alerts import AlertEvent, Severity, fingerprint, time_bucket, workflow_id
from triage_domain.budget import Budget, BudgetUsage, StopReason
from triage_domain.hypothesis import Hypothesis, HypothesisStatus
from triage_domain.incident import Incident
from triage_domain.proposal import ActionType, ApprovalStatus, PolicyDecision, RemediationProposal
from triage_domain.snapshot import SnapshotRef
from triage_domain.states import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    IllegalTransitionError,
    IncidentStatus,
    ensure_transition,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "TERMINAL_STATUSES",
    "ActionType",
    "AlertEvent",
    "ApprovalStatus",
    "Budget",
    "BudgetUsage",
    "Hypothesis",
    "HypothesisStatus",
    "IllegalTransitionError",
    "Incident",
    "IncidentStatus",
    "PolicyDecision",
    "RemediationProposal",
    "Severity",
    "SnapshotRef",
    "StopReason",
    "ensure_transition",
    "fingerprint",
    "time_bucket",
    "workflow_id",
]
