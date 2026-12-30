"""The scoring rules, including the two dangerous misses."""

import asyncio
from pathlib import Path

from harness import replay_fixture
from scoring import is_correct, wrong_closure, wrong_proposal
from triage_domain import IncidentStatus
from triage_world.archetypes import Archetype
from triage_world.scenario import GroundTruth


class _Ambiguous:
    """Stands in for the answer key, so the rule is tested whatever the enum holds."""

    class archetype:
        value = "ambiguous_evidence"


def test_scoring_rules(scripted_fixture: Path, block_network: None) -> None:
    replayed = asyncio.run(replay_fixture(scripted_fixture))
    truth, result = replayed.truth, replayed.result
    assert is_correct(truth, result) and not wrong_proposal(truth, result)

    other = truth.model_copy(update={"culprit_sha": "0" * 40})
    assert not is_correct(other, result) and wrong_proposal(other, result)

    closed = result.model_copy(update={"status": IncidentStatus.CLOSED_NO_ACTION, "proposal": None})
    assert wrong_closure(truth, closed)
    benign = truth.model_copy(update={"archetype": Archetype.BENIGN_SPIKE})
    assert is_correct(benign, closed) and not wrong_closure(benign, closed)
    assert not is_correct(benign, result)

    ambiguous: GroundTruth = _Ambiguous()  # type: ignore[assignment]
    escalated = result.model_copy(
        update={
            "status": IncidentStatus.NEEDS_HUMAN_INVESTIGATION,
            "reason": "inconclusive",
            "proposal": None,
        }
    )
    assert is_correct(ambiguous, escalated)
    broken = escalated.model_copy(update={"reason": "model_output_invalid"})
    assert not is_correct(ambiguous, broken)  # giving up is not judging the evidence
    assert not is_correct(ambiguous, result) and wrong_proposal(ambiguous, result)
    assert not is_correct(ambiguous, closed) and wrong_closure(ambiguous, closed)
