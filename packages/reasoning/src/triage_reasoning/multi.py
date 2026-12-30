"""Multi-agent investigation: parallel specialists, an adversarial critic and a lead.

Agents differ in role, in the tools they may use and in the evidence they see. They share one
evidence book and one budget. Model calls run in parallel; tool calls and bookkeeping happen in a
fixed order afterwards, so a run stays reproducible and replayable.
"""

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from langgraph.graph import END, START, StateGraph
from triage_domain import Budget, StopReason
from triage_tools.gateway import ToolGateway

from triage_reasoning import prompts
from triage_reasoning.graph import Investigator, Settings, _Run, _State
from triage_reasoning.llm import ModelClient
from triage_reasoning.schemas import Assessment, Query, SpecialistReport

QUERIES_PER_SPECIALIST = 2
QUERIES_FOR_CRITIC = 3


@dataclass(frozen=True)
class Specialist:
    name: str
    tools: tuple[str, ...]
    sees: tuple[str, ...]
    """Prefixes of the evidence this agent is shown: a smaller, focused context."""


SPECIALISTS = (
    Specialist(
        "telemetry",
        (
            "telemetry.query_logs",
            "telemetry.log_error_summary",
            "telemetry.service_metrics",
            "telemetry.error_rate_by_attribute",
            "telemetry.find_traces",
            "telemetry.get_trace",
        ),
        ("telemetry.",),
    ),
    Specialist(
        "changes",
        (
            "git.list_deploys",
            "git.list_commits",
            "git.get_commit_diff",
            "git.list_flag_changes",
            "telemetry.error_rate_by_attribute",
        ),
        ("git.", "telemetry.log_error_summary", "telemetry.error_rate_by_attribute"),
    ),
    Specialist(
        "dependencies",
        (
            "runbooks.get_dependencies",
            "runbooks.get_runbook",
            "telemetry.find_traces",
            "telemetry.get_trace",
            "telemetry.service_metrics",
        ),
        ("runbooks.", "telemetry.log_error_summary", "telemetry.find_traces",
         "telemetry.get_trace", "telemetry.service_metrics"),
    ),
)  # fmt: skip


def multi_agent_settings(model: str) -> Settings:
    """More agents need more room; the limits are still hard ones."""
    budget = Budget(max_steps=14, max_tool_calls=30, token_budget=200_000)
    return Settings(model=model, max_rounds=2, budget=budget)


class MultiAgentInvestigator(Investigator):
    conclusion_agent = "lead"

    def __init__(
        self, gateway: ToolGateway, model: ModelClient, settings: Settings | None = None
    ) -> None:
        super().__init__(gateway, model, settings or multi_agent_settings(Settings().model))

    def _build(self) -> Any:
        graph = StateGraph(_State)
        graph.add_node("specialists", self._specialists)
        graph.add_node("critic", self._critic)
        graph.add_node("draft_conclusion", self._conclude)
        graph.add_node("verify_claims_deterministically", self._verify)
        graph.add_edge(START, "specialists")
        graph.add_conditional_edges(
            "specialists", lambda s: END if s["run"].halted else "critic", ["critic", END]
        )
        graph.add_conditional_edges(
            "critic", self._after_critic, ["specialists", "draft_conclusion", END]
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

    def _permitted(self, run: _Run, agent: Specialist, queries: list[Query]) -> list[Query]:
        """Tool scope is enforced here; the prompt only describes it."""
        allowed = []
        for query in queries[:QUERIES_PER_SPECIALIST]:
            if query.tool in agent.tools:
                allowed.append(query)
            else:
                run.tool_errors.append(f"{agent.name} agent may not call {query.tool}")
        return allowed

    async def _specialists(self, state: _State) -> _State:
        run = state["run"]
        budget = self.settings.budget
        if reason := run.usage.stop_reason(budget):
            run.halted = reason.value
            return state
        # Reserve the whole fan-out up front: parallel calls must not overshoot the step limit.
        if run.usage.steps + len(SPECIALISTS) > budget.max_steps:
            run.halted = StopReason.MAX_STEPS.value
            return state
        challenge = run.assessment.model_dump_json() if run.assessment else ""
        left = self.settings.max_rounds - run.rounds
        requests = [
            self._request(
                prompts.specialist(run.alert, run.book.render(a.sees), challenge, a.tools, left),
                SpecialistReport,
                a.name,
            )
            for a in SPECIALISTS
        ]
        responses = await asyncio.gather(
            *(self._call(r, a.name) for r, a in zip(requests, SPECIALISTS, strict=True))
        )
        reports: dict[str, SpecialistReport] = {}
        queries: list[Query] = []
        for agent, request, response in zip(SPECIALISTS, requests, responses, strict=True):
            report = self._account(run, request, response, SpecialistReport, agent.name)
            if report is None:
                continue  # already marked halted; still count the other agents' usage
            reports[agent.name] = report
            queries += self._permitted(run, agent, report.queries)
        run.reports = json.dumps(
            {name: r.model_dump(exclude={"queries"}) for name, r in reports.items()}
        )
        if not run.halted:
            run.learned = await self._execute(run, queries)
        return state

    async def _critic(self, state: _State) -> _State:
        run = state["run"]
        left = self.settings.max_rounds - run.rounds - 1
        user = prompts.critique(run.alert, run.book.render(), run.reports, left)
        answer = await self._ask(run, user, Assessment, "critic")
        if answer is None:
            return state
        run.assessment = answer
        learned = run.learned
        if not answer.ready_to_conclude:
            learned |= await self._execute(run, answer.queries[:QUERIES_FOR_CRITIC])
        if answer.ready_to_conclude:
            run.rounds += 1  # satisfied, so a quiet round is not a stall
        elif not run.halted:
            self._end_round(run, learned)
        return state

    def _after_critic(self, state: _State) -> str:
        run = state["run"]
        if run.halted:
            return str(END)
        assert run.assessment is not None  # noqa: S101
        if run.assessment.ready_to_conclude or run.rounds >= self.settings.max_rounds:
            return "draft_conclusion"
        return "specialists"
