"""The spend limit: investigations stop, and unpriced models are never called."""

import pytest
from test_graph import ALERT, FakeGateway, Scripted, assessment
from triage_domain import Budget
from triage_reasoning.graph import Investigator, Settings
from triage_reasoning.llm import LiteLLMClient, ModelRequest

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_spending_the_ceiling_stops_the_run() -> None:
    # One scripted call of 1000 input and 100 output tokens costs $0.00015 on this model.
    settings = Settings(model="openai/gpt-6-luna", budget=Budget(max_cost_usd=0.0001))
    model = Scripted(assessment(ready=False))
    result = await Investigator(FakeGateway(), model, settings).investigate(ALERT)
    assert result.reason == "max_cost"
    assert len(model.requests) == 1
    assert result.usage.cost_usd == pytest.approx(0.00015)


async def test_a_model_without_a_price_is_refused_before_any_call() -> None:
    request = ModelRequest(
        model="openai/unpriced",
        system="s",
        user="u",
        schema_name="S",
        json_schema={},
        reasoning_effort="low",
        max_output_tokens=10,
    )
    with pytest.raises(ValueError, match="no price"):
        await LiteLLMClient().complete(request)
