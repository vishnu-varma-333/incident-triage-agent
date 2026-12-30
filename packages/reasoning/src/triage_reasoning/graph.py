"""The bounded reasoning loop. No retries, timers or database writes belong in here."""

from dataclasses import dataclass, field
from typing import Any, TypedDict, TypeVar

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field, JsonValue, ValidationError
from triage_domain import (
    AlertEvent,
    Budget,
    BudgetUsage,
    IncidentStatus,
    SnapshotRef,
    StopReason,
)
from triage_domain.base import DomainModel
from triage_tools.gateway import ToolCallError, ToolGateway

from triage_reasoning import prompts
from triage_reasoning.collect import collect_initial_evidence
from triage_reasoning.evidence import EvidenceBook
from triage_reasoning.llm import ModelClient, ModelRequest, ModelResponse
from triage_reasoning.schemas import Assessment, Conclusion, HypothesisDraft, Query
from triage_reasoning.tracing import llm_span
from triage_reasoning.verifier import VerificationReport, verify

Output = TypeVar("Output", bound=BaseModel)

MAX_QUERIES_PER_ROUND = 4


class Settings(DomainModel):
    model: str = "openai/gpt-6-luna"
    reasoning_effort: str = "medium"
    max_output_tokens: int = 6000
    max_rounds: int = 3
    max_revisions: int = 1
    min_confidence: float = 0.6
    budget: Budget = Budget()
    agent_models: dict[str, str] = Field(default_factory=dict)
    """Per-agent overrides, for example a stronger model for the critic only."""

    def model_for(self, agent: str) -> str:
        return self.agent_models.get(agent, self.model)


class ProposalDraft(DomainModel):
    action_type: str
    target_service: str
    environment: str
    rollback_plan: str
    diff_payload: dict[str, JsonValue]


class InvestigationResult(DomainModel):
    status: IncidentStatus
    reason: str
    hypotheses: tuple[HypothesisDraft, ...]
    conclusion: Conclusion | None
    verification: VerificationReport | None
    proposal: ProposalDraft | None
    usage: BudgetUsage
    cost_usd: float | None
    revisions: int
    tool_errors: tuple[str, ...]
    agent_calls: dict[str, int]
    manifest: tuple[SnapshotRef, ...]


@dataclass
class _Run:
    """Mutable bookkeeping for one investigation."""

    alert: AlertEvent
    book: EvidenceBook
    usage: BudgetUsage
    cost: float | None = 0.0
    assessment: Assessment | None = None
    conclusion: Conclusion | None = None
    report: VerificationReport | None = None
    rounds: int = 0
    revisions: int = 0
    halted: str = ""
    tool_errors: list[str] = field(default_factory=list)
    reports: str = ""
    learned: bool = False
    agent_calls: dict[str, int] = field(default_factory=dict)

    def bump(self, **added: int) -> None:
        current = self.usage.model_dump()
        self.usage = BudgetUsage(**{k: v + added.get(k, 0) for k, v in current.items()})


class _State(TypedDict):
    run: _Run


def query_args(query: Query) -> dict[str, JsonValue]:
    """Only the parameters the chosen tool accepts; the rest of the flat schema is ignored."""
    accepted = {
        "telemetry.query_logs": ("start", "end", "service", "severity", "contains"),
        "telemetry.log_error_summary": ("start", "end"),
        "telemetry.service_metrics": ("service", "start", "end"),
        "telemetry.error_rate_by_attribute": ("service", "attribute", "start", "end"),
        "telemetry.find_traces": ("service", "start", "end", "errors_only"),
        "telemetry.get_trace": ("trace_id",),
        "git.list_deploys": ("start", "end", "service"),
        "git.list_commits": ("service", "start", "end"),
        "git.get_commit_diff": ("sha",),
        "git.list_flag_changes": ("start", "end"),
        "runbooks.get_dependencies": ("service",),
        "runbooks.get_runbook": ("service",),
    }[query.tool]
    values = query.model_dump()
    return {name: values[name] for name in accepted if values[name] is not None}


_PLANS = {
    "revert_commit": "Revert commit {sha} on {service}. To undo, re-apply that commit.",
    "disable_feature_flag": (
        "Turn feature flag {flag} off for {service}. To undo, restore the previous percentage."
    ),
    "revert_config": (
        "Restore the previous configuration of {service}. To undo, re-apply the change."
    ),
    "adjust_pool_limit": (
        "Raise the connection pool limit of {service}. To undo, restore the limit."
    ),
    "restart_service": "Restart {service} one instance at a time. No state change needs undoing.",
}


def action_plan(c: Conclusion) -> str:
    """What the approver is asked to do, written by code from verified fields.

    The model's own wording is never an instruction: free text could carry an order smuggled in
    through telemetry, phrased so that no rule recognises it."""
    return _PLANS[c.proposed_action].format(
        service=c.root_cause_service, sha=c.culprit_sha, flag=c.culprit_flag
    )


class Investigator:
    conclusion_agent = "investigator"

    def __init__(
        self, gateway: ToolGateway, model: ModelClient, settings: Settings | None = None
    ) -> None:
        self.gateway = gateway
        self.model = model
        self.settings = settings or Settings()
        self.graph = self._build()

    def _build(self) -> Any:
        graph = StateGraph(_State)
        graph.add_node("form_hypotheses", self._assess)
        graph.add_node("fetch_targeted_evidence", self._fetch)
        graph.add_node("critic_contradiction_check", self._assess)
        graph.add_node("draft_conclusion", self._conclude)
        graph.add_node("verify_claims_deterministically", self._verify)
        graph.add_edge(START, "form_hypotheses")
        for node in ("form_hypotheses", "critic_contradiction_check"):
            graph.add_conditional_edges(
                node,
                self._after_assessment,
                ["fetch_targeted_evidence", "draft_conclusion", END],
            )
        graph.add_conditional_edges(
            "fetch_targeted_evidence",
            lambda s: END if s["run"].halted else "critic_contradiction_check",
            ["critic_contradiction_check", END],
        )
        graph.add_conditional_edges(
            "draft_conclusion",
            lambda s: END if s["run"].halted else "verify_claims_deterministically",
            ["verify_claims_deterministically", END],
        )
        graph.add_conditional_edges(
            "verify_claims_deterministically", self._after_verify, ["draft_conclusion", END]
        )
        return graph.compile()

    async def _ask(
        self, run: _Run, user: str, output: type[Output], agent: str = "investigator"
    ) -> Output | None:
        """One budgeted model call. Returns None, with run.halted set, if it may not proceed."""
        if reason := run.usage.stop_reason(self.settings.budget):
            run.halted = reason.value
            return None
        request = self._request(user, output, agent)
        return self._account(run, request, await self._call(request, agent), output, agent)

    def _request(self, user: str, output: type[BaseModel], agent: str) -> ModelRequest:
        return ModelRequest(
            model=self.settings.model_for(agent),
            system=prompts.system_for(agent),
            user=user,
            schema_name=output.__name__,
            json_schema=output.model_json_schema(),
            reasoning_effort=self.settings.reasoning_effort,
            max_output_tokens=self.settings.max_output_tokens,
        )

    async def _call(self, request: ModelRequest, agent: str) -> ModelResponse:
        with llm_span(request, agent) as record:
            response = await self.model.complete(request)
            record(response)
        return response

    def _account(
        self,
        run: _Run,
        request: ModelRequest,
        response: ModelResponse,
        output: type[Output],
        agent: str,
    ) -> Output | None:
        run.bump(steps=1, tokens=response.input_tokens + response.output_tokens)
        run.agent_calls[agent] = run.agent_calls.get(agent, 0) + 1
        cost = response.cost_usd(request.model)
        run.cost = None if cost is None or run.cost is None else run.cost + cost
        spent = run.usage.cost_usd + (cost or 0.0)  # unpriced models are refused before calling
        run.usage = run.usage.model_copy(update={"cost_usd": spent})
        try:
            return output.model_validate_json(response.content)
        except ValidationError:
            run.halted = "model_output_invalid"  # includes refusals and cut-off replies
            return None

    async def _assess(self, state: _State) -> _State:
        run = state["run"]
        previous = run.assessment.model_dump_json() if run.assessment else ""
        user = prompts.assess(
            run.alert, run.book.render(), previous, self.settings.max_rounds - run.rounds
        )
        if answer := await self._ask(run, user, Assessment):
            run.assessment = answer
        return state

    def _after_assessment(self, state: _State) -> str:
        run = state["run"]
        if run.halted:
            return str(END)
        assert run.assessment is not None  # noqa: S101
        done = run.assessment.ready_to_conclude or not run.assessment.queries
        if done or run.rounds >= self.settings.max_rounds:
            return "draft_conclusion"
        return "fetch_targeted_evidence"

    async def _execute(self, run: _Run, queries: list[Query]) -> bool:
        """Run queries in order. Returns whether anything new was learned."""
        learned = False
        for query in queries:
            if run.usage.tool_calls >= self.settings.budget.max_tool_calls:
                run.halted = StopReason.MAX_TOOL_CALLS.value
                break
            args = query_args(query)
            run.bump(tool_calls=1)
            try:
                result = await self.gateway.call(query.tool, args)
            except ToolCallError as error:
                run.tool_errors.append(str(error)[:300])
                continue
            learned |= run.book.add(query.tool, args, result)
        return learned

    def _end_round(self, run: _Run, learned: bool) -> None:
        run.rounds += 1
        stale = 0 if learned else run.usage.stale_rounds + 1
        run.usage = run.usage.model_copy(update={"stale_rounds": stale})
        if stale >= self.settings.budget.max_stale_rounds and not run.halted:
            run.halted = StopReason.NO_NEW_EVIDENCE.value

    async def _fetch(self, state: _State) -> _State:
        run = state["run"]
        assert run.assessment is not None  # noqa: S101
        learned = await self._execute(run, run.assessment.queries[:MAX_QUERIES_PER_ROUND])
        if not run.halted:
            self._end_round(run, learned)
        return state

    async def _conclude(self, state: _State) -> _State:
        run = state["run"]
        assert run.assessment is not None  # noqa: S101
        problems = ""
        if run.report and not run.report.ok:
            problems = "\n".join(f"- {v.detail}" for v in run.report.violations[:10])
            run.revisions += 1
        user = prompts.conclude(
            run.alert, run.book.render(), run.assessment.model_dump_json(), problems, run.reports
        )
        if answer := await self._ask(run, user, Conclusion, self.conclusion_agent):
            run.conclusion = answer
        return state

    async def _verify(self, state: _State) -> _State:
        run = state["run"]
        assert run.conclusion is not None  # noqa: S101
        run.report = verify(run.conclusion, run.book, run.alert.service_name, run.alert.fired_at)
        return state

    def _after_verify(self, state: _State) -> str:
        run = state["run"]
        assert run.report is not None  # noqa: S101
        if not run.report.ok and run.revisions < self.settings.max_revisions:
            return "draft_conclusion"
        return str(END)

    def _finish(self, run: _Run) -> InvestigationResult:
        """Deterministic verdict. Anything short of a verified answer goes to a human."""
        conclusion, report, proposal = run.conclusion, run.report, None
        status = IncidentStatus.NEEDS_HUMAN_INVESTIGATION
        if run.halted:
            reason = run.halted
        elif conclusion is None or report is None or not report.ok:
            reason = "verification_failed"
        elif conclusion.outcome == "inconclusive":
            reason = "inconclusive"
        elif conclusion.confidence < self.settings.min_confidence:
            reason = "low_confidence"
        elif conclusion.outcome == "benign":
            status, reason = IncidentStatus.CLOSED_NO_ACTION, "verified_recovery"
        elif conclusion.proposed_action == "none":
            reason = "no_safe_automated_action"
        else:
            status, reason = IncidentStatus.POLICY_CHECK, "verified_root_cause"
            assert conclusion.root_cause_service  # noqa: S101
            proposal = ProposalDraft(
                action_type=conclusion.proposed_action,
                target_service=conclusion.root_cause_service,
                environment=run.alert.environment,
                rollback_plan=action_plan(conclusion),
                diff_payload={"sha": conclusion.culprit_sha, "flag": conclusion.culprit_flag},
            )
        return InvestigationResult(
            status=status,
            reason=reason,
            hypotheses=tuple(run.assessment.hypotheses) if run.assessment else (),
            conclusion=conclusion,
            verification=report,
            proposal=proposal,
            usage=run.usage,
            cost_usd=run.cost,
            revisions=run.revisions,
            tool_errors=tuple(run.tool_errors),
            agent_calls=dict(run.agent_calls),
            manifest=tuple(item.ref for item in run.book.items),
        )

    async def investigate(
        self, alert: AlertEvent, book: EvidenceBook | None = None
    ) -> InvestigationResult:
        """book is the first sweep if it was already collected; its queries count as used."""
        if book is None:
            book = await collect_initial_evidence(self.gateway, alert)
        run = _Run(alert=alert, book=book, usage=BudgetUsage(tool_calls=len(book.items)))
        await self.graph.ainvoke({"run": run}, {"recursion_limit": 25})
        return self._finish(run)
