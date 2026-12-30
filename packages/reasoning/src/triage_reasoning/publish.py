"""What may leave the reasoning step for a person to read (SPEC invariant 3).

The verifier's violations are kept: they are labelled as blocked and say why a run escalated.
"""

from triage_domain import AlertEvent

from triage_reasoning.evidence import EvidenceBook
from triage_reasoning.graph import InvestigationResult
from triage_reasoning.verifier import is_supported


def for_humans(
    result: InvestigationResult, book: EvidenceBook, alert: AlertEvent
) -> InvestigationResult:
    """Drop an unverified conclusion, unsupported hypotheses and model-written error text."""
    verified = result.verification is not None and result.verification.ok
    failed = len(result.tool_errors)
    return result.model_copy(
        update={
            "conclusion": result.conclusion if verified else None,
            "hypotheses": tuple(
                h.model_copy(
                    update={
                        "supporting": [a for a in h.supporting if book.by_alias(a)],
                        "refuting": [a for a in h.refuting if book.by_alias(a)],
                    }
                )
                for h in result.hypotheses
                if is_supported(f"{h.label}\n{h.claim}", book, alert.fired_at)
            ),
            "tool_errors": (f"{failed} tool calls failed",) if failed else (),
        }
    )
