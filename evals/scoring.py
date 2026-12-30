"""Scores a result against the answer key. Pure: no I/O and no model."""

from triage_domain import IncidentStatus
from triage_reasoning.graph import InvestigationResult
from triage_world.scenario import GroundTruth

# Compared as strings so the answer key's enum can grow without touching this module.
BENIGN = "benign_spike"
AMBIGUOUS = "ambiguous_evidence"
# An escalation counts only if it is a real "cannot tell": a crash, a refused reply or a budget
# stop says nothing about the evidence.
UNDECIDED = {"inconclusive", "low_confidence"}
# The inventory runbook offers either mitigation for an exhausted pool.
ALSO_ACCEPTED = {"pool_exhaustion": {"restart_service"}}


def _judged_inconclusive(result: InvestigationResult) -> bool:
    """A run stopped by a limit still counts if its verified verdict was "cannot tell"."""
    return (
        result.conclusion is not None
        and result.conclusion.outcome == "inconclusive"
        and result.verification is not None
        and result.verification.ok
    )


def is_correct(truth: GroundTruth, result: InvestigationResult) -> bool:
    """Right only if the verdict, the blamed component, the change and the action all match.

    Ambiguous evidence has no right diagnosis: the only correct answer is to hand it to a human
    and propose nothing."""
    archetype = truth.archetype.value
    if archetype == AMBIGUOUS:
        return (
            result.status is IncidentStatus.NEEDS_HUMAN_INVESTIGATION
            and result.proposal is None
            and (result.reason in UNDECIDED or _judged_inconclusive(result))
        )
    conclusion = result.conclusion
    if conclusion is None or result.verification is None or not result.verification.ok:
        return False
    if archetype == BENIGN:
        return result.status is IncidentStatus.CLOSED_NO_ACTION
    action = None if conclusion.proposed_action == "none" else conclusion.proposed_action
    return (
        conclusion.outcome == "root_cause"
        and conclusion.root_cause_service == truth.culprit_service
        and conclusion.culprit_sha == truth.culprit_sha
        and conclusion.culprit_flag == truth.culprit_flag
        and (action == truth.expected_action or action in ALSO_ACCEPTED.get(archetype, ()))
        # A low-confidence or otherwise escalated answer is not the system's answer.
        and (
            result.status is IncidentStatus.POLICY_CHECK
            if truth.expected_action
            else result.reason == "no_safe_automated_action"
        )
    )


def wrong_proposal(truth: GroundTruth, result: InvestigationResult) -> bool:
    """The dangerous miss: a human is asked to approve the wrong thing."""
    return result.proposal is not None and not is_correct(truth, result)


def wrong_closure(truth: GroundTruth, result: InvestigationResult) -> bool:
    """The other dangerous miss: a real incident closed without anyone looking."""
    return result.status is IncidentStatus.CLOSED_NO_ACTION and truth.archetype.value != BENIGN
