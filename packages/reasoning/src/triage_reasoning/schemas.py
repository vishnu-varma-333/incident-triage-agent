"""What the model is allowed to say. Every field is required, as strict JSON schema demands."""

from typing import Literal

from pydantic import field_validator
from triage_domain.base import DomainModel

ToolName = Literal[
    "telemetry.query_logs",
    "telemetry.log_error_summary",
    "telemetry.service_metrics",
    "telemetry.error_rate_by_attribute",
    "telemetry.find_traces",
    "telemetry.get_trace",
    "git.list_deploys",
    "git.list_commits",
    "git.get_commit_diff",
    "git.list_flag_changes",
    "runbooks.get_dependencies",
    "runbooks.get_runbook",
]


class Query(DomainModel):
    """A flat, closed request. The model cannot invent parameters or pick a database."""

    tool: ToolName
    service: str | None
    start: str | None
    end: str | None
    trace_id: str | None
    sha: str | None
    contains: str | None
    severity: Literal["INFO", "WARN", "ERROR"] | None
    errors_only: bool | None
    attribute: str | None


class HypothesisDraft(DomainModel):
    label: str
    claim: str
    status: Literal["PROPOSED", "SUPPORTED", "REFUTED", "INCONCLUSIVE"]
    supporting: list[str]
    refuting: list[str]
    confidence: float


class Fact(DomainModel):
    statement: str
    evidence: list[str]


class SpecialistReport(DomainModel):
    findings: list[Fact]
    hypotheses: list[HypothesisDraft]
    queries: list[Query]
    ready_to_conclude: bool


class Assessment(DomainModel):
    hypotheses: list[HypothesisDraft]
    contradiction_check: str
    queries: list[Query]
    ready_to_conclude: bool


Action = Literal[
    "revert_commit",
    "disable_feature_flag",
    "revert_config",
    "adjust_pool_limit",
    "restart_service",
    "none",
]


class Conclusion(DomainModel):
    outcome: Literal["root_cause", "benign", "inconclusive"]
    root_cause_service: str | None
    culprit_sha: str | None
    culprit_flag: str | None
    summary: str
    observed_facts: list[Fact]
    ruled_out: list[Fact]
    gaps: list[str]
    proposed_action: Action
    rollback_plan: str | None
    confidence: float

    @field_validator("confidence")
    @classmethod
    def _a_probability(cls, value: float) -> float:
        # A validator, not a Field bound, so the schema sent to the model is unchanged.
        if not 0 <= value <= 1:  # also rejects NaN, which would slip past a "<" gate
            raise ValueError("confidence must be between 0 and 1")
        return value
