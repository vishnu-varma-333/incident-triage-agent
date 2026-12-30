"""Hard stop conditions for the reasoning loop."""

from enum import StrEnum

from pydantic import Field

from triage_domain.base import DomainModel


class StopReason(StrEnum):
    MAX_STEPS = "max_steps"
    MAX_TOOL_CALLS = "max_tool_calls"
    TOKEN_BUDGET = "token_budget"  # noqa: S105
    MAX_COST = "max_cost"
    NO_NEW_EVIDENCE = "no_new_evidence"


class Budget(DomainModel):
    max_steps: int = Field(default=12, gt=0)
    max_tool_calls: int = Field(default=20, gt=0)
    token_budget: int = Field(default=60_000, gt=0)
    max_stale_rounds: int = Field(default=2, gt=0)
    max_cost_usd: float = Field(default=0.10, gt=0)
    """Per investigation attempt. A typical run on the default model costs about 0.02."""


class BudgetUsage(DomainModel):
    steps: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    tokens: int = Field(default=0, ge=0)
    stale_rounds: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0)

    def stop_reason(self, budget: Budget) -> StopReason | None:
        """Checked before doing more work, so reaching a limit stops the run."""
        if self.steps >= budget.max_steps:
            return StopReason.MAX_STEPS
        if self.tool_calls >= budget.max_tool_calls:
            return StopReason.MAX_TOOL_CALLS
        if self.tokens >= budget.token_budget:
            return StopReason.TOKEN_BUDGET
        if self.cost_usd >= budget.max_cost_usd:
            return StopReason.MAX_COST
        if self.stale_rounds >= budget.max_stale_rounds:
            return StopReason.NO_NEW_EVIDENCE
        return None
