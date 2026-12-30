"""The loop's bounds and verdicts, driven by a scripted model and a fake gateway."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import JsonValue
from triage_domain import AlertEvent, Budget, IncidentStatus, Severity
from triage_reasoning.graph import InvestigationResult, Investigator, Settings, query_args
from triage_reasoning.llm import CacheMissError, CachingClient, ModelRequest, ModelResponse
from triage_reasoning.schemas import Query
from triage_snapshots import InMemoryBlobStore, SnapshotStore
from triage_tools.gateway import ToolCallError, ToolResult

pytestmark = pytest.mark.anyio

SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
ALERT = AlertEvent(
    alert_id="a",
    service_name="checkout-api",
    alert_type="error_rate",
    environment="prod",
    severity=Severity.CRITICAL,
    fired_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeGateway:
    def __init__(self) -> None:
        self.store = SnapshotStore(InMemoryBlobStore())

    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        if tool_name == "git.get_commit_diff" and args.get("sha") == "bad":
            raise ToolCallError("no commit with that SHA")
        payloads: dict[str, JsonValue] = {
            "telemetry.log_error_summary": {
                "groups": [
                    {
                        "service_name": "checkout-api",
                        "severity": "ERROR",
                        "first_seen": "2026-06-01T11:53:00Z",
                    }
                ]
            },
            "git.list_deploys": {
                "deploys": [
                    {
                        "sha": SHA,
                        "service": "checkout-api",
                        "deployed_at": "2026-06-01T11:52:00Z",
                    }
                ]
            },
        }
        payload = payloads.get(tool_name, {"tool": tool_name, "args": args})
        return ToolResult(payload, self.store.write(tool_name, args, payload))


def query(tool: str = "telemetry.get_trace", **values: Any) -> dict[str, Any]:
    blank: dict[str, Any] = dict.fromkeys(Query.model_fields)
    return blank | {"tool": tool} | values


def assessment(*queries: dict[str, Any], ready: bool = False) -> dict[str, Any]:
    return {
        "hypotheses": [],
        "contradiction_check": "checked",
        "queries": list(queries),
        "ready_to_conclude": ready,
    }


def conclusion(**changes: Any) -> dict[str, Any]:
    return {
        "outcome": "root_cause",
        "root_cause_service": "checkout-api",
        "culprit_sha": SHA,
        "culprit_flag": None,
        "summary": "A deploy of checkout-api preceded the errors.",
        "observed_facts": [{"statement": f"{SHA} was deployed.", "evidence": ["E3"]}],
        "ruled_out": [],
        "gaps": [],
        "proposed_action": "revert_commit",
        "rollback_plan": "Re-apply it.",
        "confidence": 0.9,
    } | changes


class Scripted:
    """Answers in order; the last answer repeats."""

    def __init__(self, *answers: dict[str, Any] | str) -> None:
        self.answers = list(answers)
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        answer = self.answers[min(len(self.requests), len(self.answers) - 1)]
        self.requests.append(request)
        content = answer if isinstance(answer, str) else json.dumps(answer)
        return ModelResponse(
            content=content, input_tokens=1000, cached_input_tokens=0, output_tokens=100
        )


async def run(model: Scripted, **settings: Any) -> InvestigationResult:
    return await Investigator(FakeGateway(), model, Settings(**settings)).investigate(ALERT)


def verdict(result: InvestigationResult) -> tuple[IncidentStatus, str]:
    return result.status, result.reason


HUMAN = IncidentStatus.NEEDS_HUMAN_INVESTIGATION


async def test_verified_root_cause_goes_to_policy_check() -> None:
    result = await run(Scripted(assessment(ready=True), conclusion()))
    assert verdict(result) == (IncidentStatus.POLICY_CHECK, "verified_root_cause")
    assert result.proposal is not None and result.proposal.diff_payload["sha"] == SHA
    assert result.usage.tool_calls == 6 and result.usage.steps == 2
    assert result.cost_usd == pytest.approx(2 * (1000 * 0.10 + 100 * 0.50) / 1e6)


async def test_fabricated_sha_gets_one_revision_then_a_human() -> None:
    fake = conclusion(culprit_sha="f" * 39 + "1")
    model = Scripted(assessment(ready=True), fake)
    result = await run(model)
    assert verdict(result) == (HUMAN, "verification_failed")
    assert result.revisions == 1 and result.proposal is None
    assert "failed verification" in model.requests[-1].user


async def test_revision_can_repair_a_bad_citation() -> None:
    bad = conclusion(summary="billing-svc broke.")
    result = await run(Scripted(assessment(ready=True), bad, conclusion()))
    assert verdict(result) == (IncidentStatus.POLICY_CHECK, "verified_root_cause")
    assert result.revisions == 1


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"confidence": 0.3}, "low_confidence"),
        (
            {
                "outcome": "inconclusive",
                "culprit_sha": None,
                "proposed_action": "none",
            },
            "inconclusive",
        ),
        ({"proposed_action": "none"}, "no_safe_automated_action"),
    ],
)
async def test_anything_uncertain_goes_to_a_human(changes: dict[str, Any], reason: str) -> None:
    result = await run(Scripted(assessment(ready=True), conclusion(**changes)))
    assert verdict(result) == (HUMAN, reason)


async def test_repeating_the_same_query_stops_with_no_new_evidence() -> None:
    same = assessment(query(trace_id="x"))
    result = await run(Scripted(same))
    assert verdict(result) == (HUMAN, "no_new_evidence")


async def test_query_rounds_are_capped() -> None:
    answers = [assessment(query(trace_id=str(n))) for n in range(4)]
    result = await run(Scripted(*answers, conclusion()))
    assert result.usage.steps == 5 and result.status == IncidentStatus.POLICY_CHECK


@pytest.mark.parametrize(
    ("budget", "reason"),
    [
        (Budget(max_steps=1), "max_steps"),
        (Budget(max_tool_calls=7), "max_tool_calls"),
        (Budget(token_budget=1000), "token_budget"),
    ],
)
async def test_hard_budgets_stop_the_run(budget: Budget, reason: str) -> None:
    ask = assessment(query(trace_id="1"), query(trace_id="2"), query(trace_id="3"))
    result = await run(Scripted(ask, conclusion()), budget=budget)
    assert verdict(result) == (HUMAN, reason)
    assert result.usage.tool_calls <= budget.max_tool_calls


@pytest.mark.parametrize("reply", ["not json", "", '{"outcome": "root_cause"}'])
async def test_unusable_model_output_goes_to_a_human(reply: str) -> None:
    result = await run(Scripted(reply))
    assert verdict(result) == (HUMAN, "model_output_invalid")


async def test_failed_tool_call_is_reported_not_fatal() -> None:
    bad = assessment(query("git.get_commit_diff", sha="bad"))
    result = await run(Scripted(bad, assessment(ready=True), conclusion()))
    assert result.tool_errors and result.usage.tool_calls == 7


async def test_cached_run_replays_without_a_model() -> None:
    blobs = InMemoryBlobStore()
    script = Scripted(assessment(ready=True), conclusion())
    live = await Investigator(FakeGateway(), CachingClient(blobs, script)).investigate(ALERT)
    offline = CachingClient(blobs, None)
    replayed = await Investigator(FakeGateway(), offline).investigate(ALERT)
    assert replayed.conclusion == live.conclusion and replayed.status == live.status
    assert (offline.hits, offline.misses, len(script.requests)) == (2, 0, 2)
    with pytest.raises(CacheMissError):
        await Investigator(FakeGateway(), offline, Settings(model="openai/other")).investigate(
            ALERT
        )


def test_breakdown_query_keeps_its_attribute() -> None:
    q = query("telemetry.error_rate_by_attribute", service="s", attribute="a", start="1", end="2")
    assert query_args(Query.model_validate(q)) == {
        "service": "s",
        "attribute": "a",
        "start": "1",
        "end": "2",
    }


def test_query_args_drop_parameters_the_tool_does_not_take() -> None:
    q = Query.model_validate(query("git.get_commit_diff", sha=SHA, service="x", start="y"))
    assert query_args(q) == {"sha": SHA}
