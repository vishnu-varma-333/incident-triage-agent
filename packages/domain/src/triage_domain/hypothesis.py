"""Hypothesis & Contradiction Ledger entries."""

from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import Field, model_validator

from triage_domain.base import DomainModel


class HypothesisStatus(StrEnum):
    PROPOSED = "PROPOSED"
    SUPPORTED = "SUPPORTED"
    REFUTED = "REFUTED"
    INCONCLUSIVE = "INCONCLUSIVE"


class Hypothesis(DomainModel):
    hypothesis_id: UUID
    incident_id: UUID
    claim: str = Field(min_length=1)
    status: HypothesisStatus = HypothesisStatus.PROPOSED
    supporting_snapshot_ids: tuple[str, ...] = ()
    refuting_snapshot_ids: tuple[str, ...] = ()
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _verdict_needs_evidence(self) -> Self:
        if self.status is HypothesisStatus.SUPPORTED and not self.supporting_snapshot_ids:
            raise ValueError("SUPPORTED requires supporting evidence")
        if self.status is HypothesisStatus.REFUTED and not self.refuting_snapshot_ids:
            raise ValueError("REFUTED requires refuting evidence")
        return self
