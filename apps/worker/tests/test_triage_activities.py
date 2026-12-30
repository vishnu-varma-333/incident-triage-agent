"""The real activities: OPA gate, evidence rebuild, reasoning and the stub model."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from activities.investigation import InvestigationActivities, mcp_gateways
from activities.models import InconclusiveStubModel, build_model
from activities.policy import PolicyActivities, PolicyReplyError
from pydantic import JsonValue
from runbook_server.server import build_server as runbook_server
from temporalio.testing import ActivityEnvironment
from triage_control.contracts import CollectInput, PolicyInput, ReasoningInput
from triage_domain import AlertEvent, IncidentStatus, PolicyDecision, Severity, SnapshotRef
from triage_reasoning.collect import collect_initial_evidence, load_evidence_book
from triage_reasoning.graph import ProposalDraft
from triage_reasoning.llm import CacheMissError
from triage_reasoning.multi import MultiAgentInvestigator
from triage_snapshots import InMemoryBlobStore, SnapshotIntegrityError, SnapshotStore
from triage_tools.gateway import ToolGateway, ToolResult

pytestmark = pytest.mark.anyio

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


def draft(**changes: object) -> PolicyInput:
    values: dict[str, object] = {
        "action_type": "revert_commit",
        "target_service": "checkout-api",
        "environment": "prod",
        "rollback_plan": "Re-apply it.",
        "diff_payload": {"sha": "a" * 40, "flag": None},
    }
    return PolicyInput(draft=ProposalDraft.model_validate(values | changes))


async def evaluate(handler: httpx.MockTransport) -> PolicyDecision:
    async with httpx.AsyncClient(transport=handler) as http:
        activities = PolicyActivities("http://opa:8181/", http)
        return await ActivityEnvironment().run(activities.evaluate_opa_policy, draft())


async def test_opa_request_and_verdict() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"result": {"allowed": False, "violations": ["x"]}})

    verdict = await evaluate(httpx.MockTransport(answer))
    assert verdict == PolicyDecision(allowed=False, violations=("x",))
    assert str(seen[0].url) == "http://opa:8181/v1/data/triage/remediation/decision"
    assert set(json.loads(seen[0].content)["input"]) == {
        "action_type",
        "target_service",
        "environment",
        "rollback_plan",
        "diff_payload",
    }


@pytest.mark.parametrize(
    "body",
    [
        "{}",
        '{"result": null}',
        '{"result": true}',
        '{"result": {"allowed": true}}',
        '{"result": {"allowed": "yes", "violations": []}}',
        '{"result": {"allowed": true, "violations": ["x"]}}',
        "not json",
    ],
)
async def test_unusable_opa_reply_is_never_an_allow(body: str) -> None:
    with pytest.raises(PolicyReplyError):
        await evaluate(httpx.MockTransport(lambda _: httpx.Response(200, text=body)))


async def test_opa_http_error_raises() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await evaluate(httpx.MockTransport(lambda _: httpx.Response(500)))


@pytest.mark.integration
async def test_real_opa_allows_and_denies() -> None:
    async with httpx.AsyncClient() as http:
        activities = PolicyActivities("http://localhost:8181", http)
        env = ActivityEnvironment()
        allowed = await env.run(activities.evaluate_opa_policy, draft())
        denied = await env.run(activities.evaluate_opa_policy, draft(target_service="orders-db"))
    assert allowed.allowed
    assert denied.violations == ("unknown_target",)


class FakeGateway:
    def __init__(self, store: SnapshotStore) -> None:
        self.store = store
        self.calls: list[str] = []

    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        self.calls.append(tool_name)
        payload: JsonValue = {"tool": tool_name, "note": "naive café <x>", "rate": 1.0}
        return ToolResult(payload, self.store.write(tool_name, args, payload))


async def test_rebuilt_book_renders_exactly_like_the_original() -> None:
    store = SnapshotStore(InMemoryBlobStore())
    gateway = FakeGateway(store)
    original = await collect_initial_evidence(gateway, ALERT)
    rebuilt = load_evidence_book(store, [item.ref for item in original.items])
    assert rebuilt.render() == original.render()
    assert rebuilt.items == original.items


async def test_rebuild_rejects_tampering_and_wrong_descriptions() -> None:
    blobs = InMemoryBlobStore()
    store = SnapshotStore(blobs)
    ref = store.write("git.list_deploys", {}, {"deploys": []})
    with pytest.raises(SnapshotIntegrityError):
        load_evidence_book(store, [ref.model_copy(update={"tool_name": "git.list_commits"})])
    blobs.blobs = {key: b"{}" for key in blobs.blobs}
    with pytest.raises(SnapshotIntegrityError):
        load_evidence_book(store, [ref])


async def test_collect_then_reason_without_recollecting() -> None:
    store = SnapshotStore(InMemoryBlobStore())
    gateways: list[FakeGateway] = []

    @asynccontextmanager
    async def open_gateway() -> AsyncIterator[ToolGateway]:
        gateways.append(FakeGateway(store))
        yield gateways[-1]

    activities = InvestigationActivities(
        open_gateway,
        lambda g: MultiAgentInvestigator(g, InconclusiveStubModel()),
        store,
        heartbeat_seconds=0.001,
    )
    beats: list[object] = []
    env = ActivityEnvironment()
    env.on_heartbeat = lambda *details: beats.append(details)
    manifest: tuple[SnapshotRef, ...] = await env.run(
        activities.collect_initial_evidence, CollectInput(incident_id="i", alert=ALERT)
    )
    result = await env.run(
        activities.run_reasoning_graph,
        ReasoningInput(incident_id="i", alert=ALERT, manifest=manifest),
    )
    assert len(manifest) == 6
    assert gateways[1].calls == []  # read from snapshots, not collected again
    assert result.usage.tool_calls == 6 and result.manifest == manifest
    assert result.status is IncidentStatus.NEEDS_HUMAN_INVESTIGATION
    assert result.proposal is None and beats


async def test_reasoning_refuses_an_empty_manifest() -> None:
    activities = InvestigationActivities(
        mcp_gateways(dict, SnapshotStore(InMemoryBlobStore())),
        lambda g: MultiAgentInvestigator(g, InconclusiveStubModel()),
        SnapshotStore(InMemoryBlobStore()),
    )
    with pytest.raises(ValueError, match="empty evidence"):
        await ActivityEnvironment().run(
            activities.run_reasoning_graph,
            ReasoningInput(incident_id="i", alert=ALERT, manifest=()),
        )


async def test_mcp_task_group_errors_keep_their_type(tmp_path: Path) -> None:
    """A wrapped ExceptionGroup would slip past the workflow's non-retryable list."""
    gateways = mcp_gateways(
        lambda: dict.fromkeys(("telemetry", "git", "runbooks"), runbook_server()),
        SnapshotStore(InMemoryBlobStore()),
    )
    with pytest.raises(KeyError):
        async with gateways():
            raise KeyError("boom")


async def test_replay_mode_never_calls_a_provider() -> None:
    store = SnapshotStore(InMemoryBlobStore())
    investigator = MultiAgentInvestigator(
        FakeGateway(store), build_model("replay", InMemoryBlobStore())
    )
    with pytest.raises(CacheMissError):
        await investigator.investigate(ALERT)


def test_unknown_model_mode_is_refused() -> None:
    with pytest.raises(ValueError, match="TRIAGE_MODEL_MODE"):
        build_model("fake", InMemoryBlobStore())
