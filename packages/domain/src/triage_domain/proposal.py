"""Remediation proposals are data only. Nothing in this system executes them."""

from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import AwareDatetime, Field, JsonValue, model_validator

from triage_domain.base import DomainModel


class ActionType(StrEnum):
    REVERT_COMMIT = "revert_commit"
    DISABLE_FEATURE_FLAG = "disable_feature_flag"
    REVERT_CONFIG = "revert_config"
    ADJUST_POOL_LIMIT = "adjust_pool_limit"
    RESTART_SERVICE = "restart_service"


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class PolicyDecision(DomainModel):
    allowed: bool
    violations: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _no_contradiction(self) -> Self:
        if self.allowed and self.violations:
            raise ValueError("an allowed decision cannot carry violations")
        return self


class RemediationProposal(DomainModel):
    proposal_id: UUID
    incident_id: UUID
    action_type: ActionType
    target_service: str
    environment: str
    rollback_plan: str = Field(min_length=1)
    diff_payload: dict[str, JsonValue]
    opa_decision: PolicyDecision | None = None
    approval_status: ApprovalStatus = ApprovalStatus.PENDING
    approver_id: str | None = None
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def _fail_closed(self) -> Self:
        if self.approval_status is ApprovalStatus.APPROVED:
            if self.opa_decision is None or not self.opa_decision.allowed:
                raise ValueError("cannot be APPROVED without a passing policy decision")
            if not self.approver_id:
                raise ValueError("cannot be APPROVED without an approver")
        return self
