"""Incident lifecycle: the one vocabulary shared by Postgres, Temporal, the API and the UI."""

from enum import StrEnum


class IncidentStatus(StrEnum):
    COALESCING = "COALESCING"
    COLLECTING_EVIDENCE = "COLLECTING_EVIDENCE"
    INVESTIGATING = "INVESTIGATING"
    NEEDS_HUMAN_INVESTIGATION = "NEEDS_HUMAN_INVESTIGATION"
    POLICY_CHECK = "POLICY_CHECK"
    POLICY_BLOCKED = "POLICY_BLOCKED"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CLOSED_NO_ACTION = "CLOSED_NO_ACTION"


_S = IncidentStatus

# Any non-terminal state may escalate to a human: failing closed must always be possible.
ALLOWED_TRANSITIONS: dict[IncidentStatus, frozenset[IncidentStatus]] = {
    _S.COALESCING: frozenset({_S.COLLECTING_EVIDENCE, _S.NEEDS_HUMAN_INVESTIGATION}),
    _S.COLLECTING_EVIDENCE: frozenset({_S.INVESTIGATING, _S.NEEDS_HUMAN_INVESTIGATION}),
    _S.INVESTIGATING: frozenset(
        {_S.POLICY_CHECK, _S.CLOSED_NO_ACTION, _S.NEEDS_HUMAN_INVESTIGATION}
    ),
    _S.POLICY_CHECK: frozenset(
        {_S.AWAITING_APPROVAL, _S.POLICY_BLOCKED, _S.NEEDS_HUMAN_INVESTIGATION}
    ),
    _S.AWAITING_APPROVAL: frozenset(
        {_S.APPROVED, _S.REJECTED, _S.EXPIRED, _S.NEEDS_HUMAN_INVESTIGATION}
    ),
    _S.NEEDS_HUMAN_INVESTIGATION: frozenset(),
    _S.POLICY_BLOCKED: frozenset(),
    _S.APPROVED: frozenset(),
    _S.REJECTED: frozenset(),
    _S.EXPIRED: frozenset(),
    _S.CLOSED_NO_ACTION: frozenset(),
}

TERMINAL_STATUSES: frozenset[IncidentStatus] = frozenset(
    status for status, targets in ALLOWED_TRANSITIONS.items() if not targets
)


class IllegalTransitionError(ValueError):
    pass


def ensure_transition(current: IncidentStatus, target: IncidentStatus) -> IncidentStatus:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise IllegalTransitionError(f"{current} -> {target} is not allowed")
    return target
