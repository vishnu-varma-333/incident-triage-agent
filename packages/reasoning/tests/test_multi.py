"""Multi-agent design: tool scopes, isolation, shared budget and reproducibility."""

import json
from typing import Any

import pytest
from test_graph import ALERT, FakeGateway, assessment, conclusion, query
from triage_domain import Budget, IncidentStatus
from triage_reasoning.llm import CachingClient, ModelRequest, ModelResponse
from triage_reasoning.multi import SPECIALISTS, MultiAgentInvestigator, multi_agent_settings
from triage_snapshots import InMemoryBlobStore

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def report(*queries: dict[str, Any]) -> dict[str, Any]:
    return {"findings": [], "hypotheses": [], "queries": list(queries), "ready_to_conclude": False}


class ByRole:
    """Answers according to which kind of output was asked for."""

    def __init__(self, specialist: dict[str, Any], critic: dict[str, Any]) -> None:
        self.answers = {
            "SpecialistReport": specialist,
            "Assessment": critic,
            "Conclusion": conclusion(),
        }
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            content=json.dumps(self.answers[request.schema_name]),
            input_tokens=1000,
            cached_input_tokens=0,
            output_tokens=100,
        )


async def test_three_specialists_a_critic_and_a_lead() -> None:
    model = ByRole(report(), assessment(ready=True))
    result = await MultiAgentInvestigator(FakeGateway(), model).investigate(ALERT)
    assert result.status == IncidentStatus.POLICY_CHECK
    assert result.agent_calls == {
        "telemetry": 1,
        "changes": 1,
        "dependencies": 1,
        "critic": 1,
        "lead": 1,
    }
    assert len({r.system for r in model.requests}) == 5


async def test_each_specialist_sees_only_its_own_evidence() -> None:
    model = ByRole(report(), assessment(ready=True))
    await MultiAgentInvestigator(FakeGateway(), model).investigate(ALERT)
    seen = {r.system.rsplit("You are the ", 1)[1].split(".")[0]: r.user for r in model.requests[:3]}
    assert 'tool="git.list_deploys"' not in seen["telemetry specialist"]
    assert 'tool="git.list_deploys"' in seen["change specialist"]
    assert 'tool="runbooks.get_runbook"' not in seen["change specialist"]
    assert 'tool="git.list_deploys"' in model.requests[3].user  # the critic sees everything


async def test_tool_scope_is_enforced_in_code() -> None:
    model = ByRole(report(query("git.get_commit_diff", sha="a")), assessment(ready=True))
    result = await MultiAgentInvestigator(FakeGateway(), model).investigate(ALERT)
    refused = sorted(e.split()[0] for e in result.tool_errors)
    assert refused == ["dependencies", "telemetry"]
    assert result.usage.tool_calls == 7  # six initial, plus the change specialist's one


@pytest.mark.parametrize(
    ("budget", "reason"),
    [
        (Budget(max_steps=2), "max_steps"),
        (Budget(max_tool_calls=7), "max_tool_calls"),
        (Budget(token_budget=1000), "token_budget"),
    ],
)
async def test_one_budget_binds_all_agents(budget: Budget, reason: str) -> None:
    model = ByRole(report(query(trace_id="1"), query(trace_id="2")), assessment(ready=False))
    settings = multi_agent_settings("openai/gpt-6-luna").model_copy(update={"budget": budget})
    result = await MultiAgentInvestigator(FakeGateway(), model, settings).investigate(ALERT)
    assert result.reason == reason
    assert result.usage.steps <= budget.max_steps
    assert result.usage.tool_calls <= budget.max_tool_calls


async def test_rounds_with_nothing_new_escalate() -> None:
    model = ByRole(report(), assessment(ready=False))
    result = await MultiAgentInvestigator(FakeGateway(), model).investigate(ALERT)
    assert result.reason == "no_new_evidence"
    assert result.agent_calls["critic"] == 2


async def test_a_stronger_model_can_be_given_to_one_agent() -> None:
    model = ByRole(report(), assessment(ready=True))
    settings = multi_agent_settings("openai/gpt-6-luna").model_copy(
        update={"agent_models": {"critic": "openai/gpt-6.1-terra"}}
    )
    await MultiAgentInvestigator(FakeGateway(), model, settings).investigate(ALERT)
    assert [r.model for r in model.requests].count("openai/gpt-6.1-terra") == 1


async def test_parallel_run_replays_offline() -> None:
    blobs = InMemoryBlobStore()
    script = ByRole(report(query(trace_id="1")), assessment(ready=True))
    first = await MultiAgentInvestigator(FakeGateway(), CachingClient(blobs, script)).investigate(
        ALERT
    )
    again = await MultiAgentInvestigator(FakeGateway(), CachingClient(blobs, None)).investigate(
        ALERT
    )
    assert again == first
    assert {a.name for a in SPECIALISTS} <= set(again.agent_calls)


def test_every_specialist_sees_what_it_may_ask_for() -> None:
    """Except the change agent's attribute comparison, every permitted tool's output is visible."""
    for agent in SPECIALISTS:
        hidden = [t for t in agent.tools if not t.startswith(agent.sees)]
        assert hidden == [], (agent.name, hidden)


async def test_the_lead_receives_the_specialists_findings() -> None:
    found = report() | {"findings": [{"statement": "UNIQUE-FINDING", "evidence": ["E1"]}]}
    model = ByRole(found, assessment(ready=True))
    await MultiAgentInvestigator(FakeGateway(), model).investigate(ALERT)
    lead = next(r for r in model.requests if r.schema_name == "Conclusion")
    assert "UNIQUE-FINDING" in lead.user
