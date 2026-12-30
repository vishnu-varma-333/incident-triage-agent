from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError
from triage_domain import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    ActionType,
    AlertEvent,
    ApprovalStatus,
    Budget,
    BudgetUsage,
    Hypothesis,
    HypothesisStatus,
    IllegalTransitionError,
    Incident,
    IncidentStatus,
    PolicyDecision,
    RemediationProposal,
    Severity,
    StopReason,
    ensure_transition,
    fingerprint,
    time_bucket,
    workflow_id,
)

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def alert(**overrides: object) -> AlertEvent:
    fields: dict[str, object] = {
        "alert_id": "a-1",
        "service_name": "checkout-api",
        "alert_type": "p99_latency",
        "environment": "prod",
        "severity": Severity.CRITICAL,
        "fired_at": NOW,
    }
    return AlertEvent.model_validate(fields | overrides)


def test_fingerprint_ignores_alert_id_time_and_text() -> None:
    other = alert(alert_id="a-2", fired_at=NOW + timedelta(hours=1), summary="different")
    assert fingerprint(alert()) == fingerprint(other)


@pytest.mark.parametrize(
    "change",
    [{"service_name": "payments-svc"}, {"alert_type": "error_rate"}, {"environment": "staging"}],
)
def test_fingerprint_separates_different_problems(change: dict[str, str]) -> None:
    assert fingerprint(alert()) != fingerprint(alert(**change))


def test_workflow_id_is_stable_within_a_bucket() -> None:
    assert workflow_id(alert()) == workflow_id(alert(fired_at=NOW + timedelta(seconds=899)))
    assert workflow_id(alert()) != workflow_id(alert(fired_at=NOW + timedelta(seconds=900)))


def test_recurrence_in_the_same_bucket_gets_a_new_id() -> None:
    assert workflow_id(alert(), recurrence=1) == f"{workflow_id(alert())}-r1"
    with pytest.raises(ValueError, match="recurrence"):
        workflow_id(alert(), recurrence=-1)


def test_naive_time_is_rejected() -> None:
    naive = NOW.replace(tzinfo=None)
    with pytest.raises(ValidationError):
        alert(fired_at=naive)
    with pytest.raises(ValueError, match="timezone"):
        time_bucket(naive)


def test_unknown_alert_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        alert(is_admin=True)


@given(st.sampled_from(IncidentStatus), st.sampled_from(IncidentStatus))
def test_only_listed_transitions_succeed(source: IncidentStatus, target: IncidentStatus) -> None:
    if target in ALLOWED_TRANSITIONS[source]:
        assert ensure_transition(source, target) is target
    else:
        with pytest.raises(IllegalTransitionError):
            ensure_transition(source, target)


def test_every_active_state_can_escalate_to_a_human() -> None:
    for status in set(IncidentStatus) - TERMINAL_STATUSES:
        assert IncidentStatus.NEEDS_HUMAN_INVESTIGATION in ALLOWED_TRANSITIONS[status]


def test_approval_is_only_reachable_through_the_policy_check() -> None:
    sources = {s for s, t in ALLOWED_TRANSITIONS.items() if IncidentStatus.AWAITING_APPROVAL in t}
    assert sources == {IncidentStatus.POLICY_CHECK}


def test_incident_transition_returns_a_new_copy() -> None:
    incident = Incident(
        incident_id=uuid4(),
        fingerprint="f",
        service_name="checkout-api",
        status=IncidentStatus.COALESCING,
        temporal_workflow_id="incident-f-1",
        created_at=NOW,
        updated_at=NOW,
    )
    later = NOW + timedelta(seconds=5)
    moved = incident.transition(IncidentStatus.COLLECTING_EVIDENCE, later)
    assert (moved.status, moved.updated_at) == (IncidentStatus.COLLECTING_EVIDENCE, later)
    assert incident.status is IncidentStatus.COALESCING


@pytest.mark.parametrize("status", [HypothesisStatus.SUPPORTED, HypothesisStatus.REFUTED])
def test_verdict_without_evidence_is_rejected(status: HypothesisStatus) -> None:
    with pytest.raises(ValidationError):
        Hypothesis(hypothesis_id=uuid4(), incident_id=uuid4(), claim="bad deploy", status=status)


def proposal(**overrides: object) -> RemediationProposal:
    fields: dict[str, object] = {
        "proposal_id": uuid4(),
        "incident_id": uuid4(),
        "action_type": ActionType.REVERT_COMMIT,
        "target_service": "checkout-api",
        "environment": "prod",
        "rollback_plan": "re-apply the commit",
        "diff_payload": {},
        "expires_at": NOW,
    }
    return RemediationProposal.model_validate(fields | overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"approver_id": "sre"},
        {"approver_id": "sre", "opa_decision": PolicyDecision(allowed=False, violations=("x",))},
        {"opa_decision": PolicyDecision(allowed=True)},
    ],
)
def test_approval_fails_closed(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        proposal(approval_status=ApprovalStatus.APPROVED, **overrides)


def test_approval_with_policy_pass_and_approver() -> None:
    approved = proposal(
        approval_status=ApprovalStatus.APPROVED,
        approver_id="sre",
        opa_decision=PolicyDecision(allowed=True),
    )
    assert approved.approval_status is ApprovalStatus.APPROVED


def test_allowed_policy_decision_cannot_carry_violations() -> None:
    with pytest.raises(ValidationError):
        PolicyDecision(allowed=True, violations=("blast_radius",))


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (BudgetUsage(), None),
        (BudgetUsage(steps=12), StopReason.MAX_STEPS),
        (BudgetUsage(tool_calls=20), StopReason.MAX_TOOL_CALLS),
        (BudgetUsage(tokens=60_000), StopReason.TOKEN_BUDGET),
        (BudgetUsage(stale_rounds=2), StopReason.NO_NEW_EVIDENCE),
    ],
)
def test_budget_stop_reasons(usage: BudgetUsage, expected: StopReason | None) -> None:
    assert usage.stop_reason(Budget()) is expected
