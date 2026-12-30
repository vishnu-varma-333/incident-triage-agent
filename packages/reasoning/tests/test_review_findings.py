"""Regressions for defects found by the Phase 4 review."""

from typing import Any

import pytest
from pydantic import ValidationError
from test_graph import ALERT, SHA, conclusion
from test_verifier import book, kinds
from triage_domain import AlertEvent, BudgetUsage, IncidentStatus
from triage_reasoning.graph import InvestigationResult
from triage_reasoning.publish import for_humans
from triage_reasoning.schemas import Conclusion, HypothesisDraft
from triage_reasoning.verifier import VerificationReport, Violation


def test_uppercase_fabricated_sha_is_caught() -> None:
    assert "unverified_hex_id" in kinds(Conclusion(**conclusion(summary="Commit DEADBEEF12345.")))


@pytest.mark.parametrize("value", [float("nan"), 1.5, -0.1])
def test_confidence_must_be_a_probability(value: float) -> None:
    with pytest.raises(ValidationError):
        Conclusion(**conclusion(confidence=value))


def test_nul_is_refused_at_the_door() -> None:
    with pytest.raises(ValidationError):
        AlertEvent.model_validate(ALERT.model_dump() | {"alert_id": "a\x00"})


def result(ok: bool) -> InvestigationResult:
    def hypothesis(claim: str) -> HypothesisDraft:
        values: dict[str, Any] = {"label": "h", "claim": claim, "status": "PROPOSED"}
        return HypothesisDraft(supporting=[], refuting=[], confidence=0.5, **values)

    violations = () if ok else (Violation(kind="k", detail="d"),)
    return InvestigationResult(
        status=IncidentStatus.NEEDS_HUMAN_INVESTIGATION,
        reason="verification_failed",
        hypotheses=(hypothesis("A deploy caused it."), hypothesis("Commit abc1234def did it.")),
        conclusion=Conclusion(**conclusion(culprit_sha=SHA)),
        verification=VerificationReport(violations=violations, references_checked=1),
        proposal=None,
        usage=BudgetUsage(),
        cost_usd=0.0,
        revisions=0,
        tool_errors=("no commit abc1234def",),
        agent_calls={},
        manifest=(),
    )


def test_unverified_text_never_reaches_a_human() -> None:
    shown = for_humans(result(ok=False), book(), ALERT)
    assert shown.conclusion is None
    assert [h.claim for h in shown.hypotheses] == ["A deploy caused it."]
    assert "abc1234def" not in shown.model_dump_json()
    assert for_humans(result(ok=True), book(), ALERT).conclusion is not None
