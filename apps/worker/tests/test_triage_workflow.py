"""The workflow's decisions, with fake activities around the in-memory ledger.

Runs against the compose Temporal server (timeouts are short enough for real time). Temporal's
time-skipping test server is not used: it downloads a binary at test time.
"""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from activities.records import RecordActivities
from temporalio import activity
from temporalio.client import Client, WorkflowHandle
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker
from triage_control.contracts import (
    COLLECT_EVIDENCE,
    EVALUATE_POLICY,
    QUERY_STATE,
    RUN_REASONING,
    SIGNAL_ADD_ALERT,
    SIGNAL_APPROVE,
    SIGNAL_REJECT,
    WORKFLOW_NAME,
    CollectInput,
    Decision,
    PolicyInput,
    ReasoningInput,
    WorkflowInput,
    WorkflowState,
)
from triage_control.memory import InMemoryIncidentRepository
from triage_control.repository import IncidentDetail
from triage_domain import (
    AlertEvent,
    BudgetUsage,
    IncidentStatus,
    PolicyDecision,
    Severity,
    SnapshotRef,
)
from triage_reasoning.graph import InvestigationResult, ProposalDraft
from workflows.incident import IncidentTriageWorkflow

pytestmark = [pytest.mark.anyio, pytest.mark.integration]

_S = IncidentStatus


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def environment() -> AsyncIterator[WorkflowEnvironment]:
    address = os.environ.get("TRIAGE_TEST_TEMPORAL_ADDRESS", "localhost:7233")
    client = await Client.connect(address, data_converter=pydantic_data_converter)
    yield WorkflowEnvironment.from_client(client)


def alert(alert_id: str = "a1") -> AlertEvent:
    return AlertEvent(
        alert_id=alert_id,
        service_name="checkout-api",
        alert_type="error_rate",
        environment="prod",
        severity=Severity.CRITICAL,
        fired_at=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
    )


DRAFT = ProposalDraft(
    action_type="revert_commit",
    target_service="checkout-api",
    environment="prod",
    rollback_plan="Re-apply it.",
    diff_payload={"sha": "a" * 40, "flag": None},
)
REF = SnapshotRef(snapshot_id="0" * 64, tool_name="t", args_hash="1" * 64, uri="memory://x")


class Fakes:
    def __init__(
        self,
        status: IncidentStatus = _S.POLICY_CHECK,
        allowed: bool = True,
        broken: str = "",
    ) -> None:
        self.status, self.allowed, self.broken = status, allowed, broken
        self.calls: list[str] = []

    def _enter(self, name: str) -> None:
        self.calls.append(name)
        if name == self.broken:
            raise ApplicationError(f"{name} is down", non_retryable=True)

    @activity.defn(name=COLLECT_EVIDENCE)
    async def collect(self, request: CollectInput) -> tuple[SnapshotRef, ...]:
        self._enter(COLLECT_EVIDENCE)
        return (REF,)

    @activity.defn(name=RUN_REASONING)
    async def reason(self, request: ReasoningInput) -> InvestigationResult:
        self._enter(RUN_REASONING)
        return InvestigationResult(
            status=self.status,
            reason="because",
            hypotheses=(),
            conclusion=None,
            verification=None,
            proposal=DRAFT if self.status is _S.POLICY_CHECK else None,
            usage=BudgetUsage(),
            cost_usd=None,
            revisions=0,
            tool_errors=(),
            agent_calls={},
            manifest=request.manifest,
        )

    @activity.defn(name=EVALUATE_POLICY)
    async def policy(self, request: PolicyInput) -> PolicyDecision:
        self._enter(EVALUATE_POLICY)
        return PolicyDecision(
            allowed=self.allowed, violations=() if self.allowed else ("protected_flag",)
        )


class Harness:
    def __init__(self, env: WorkflowEnvironment, fakes: Fakes) -> None:
        self.env, self.fakes = env, fakes
        self.ledger = InMemoryIncidentRepository()
        self.incident_id = self.ledger.claim_incident(alert()).incident_id
        self.queue = f"test-{uuid4()}"

    @asynccontextmanager
    async def worker(self) -> AsyncIterator[None]:
        records = RecordActivities(self.ledger)
        async with Worker(
            self.env.client,
            task_queue=self.queue,
            workflows=[IncidentTriageWorkflow],
            activities=[
                self.fakes.collect,
                self.fakes.reason,
                self.fakes.policy,
                records.record_status,
                records.record_investigation,
                records.record_proposal,
            ],
            max_cached_workflows=0,  # every task replays history: nondeterminism shows at once
        ):
            yield

    async def start(
        self, coalesce: int = 0, ttl: int = 60, signal: bool = True
    ) -> WorkflowHandle[Any, WorkflowState]:
        return await self.env.client.start_workflow(
            WORKFLOW_NAME,
            WorkflowInput(
                incident_id=self.incident_id,
                first_alert=alert(),
                coalesce_seconds=coalesce,
                approval_ttl_seconds=ttl,
            ),
            id=f"test-{uuid4()}",
            task_queue=self.queue,
            result_type=WorkflowState,
            start_signal=SIGNAL_ADD_ALERT if signal else None,
            start_signal_args=[alert()] if signal else [],
        )

    def detail(self) -> IncidentDetail:
        return self.ledger.get_incident(self.incident_id)

    @property
    def status(self) -> IncidentStatus:
        return self.detail().incident.status

    async def awaiting(self) -> str:
        """Wait until a human could act, then return the proposal ID."""
        async with asyncio.timeout(20):
            while self.status is not _S.AWAITING_APPROVAL:
                await asyncio.sleep(0.02)
        proposal = self.detail().proposal
        assert proposal is not None
        return proposal.proposal_id


def decision(proposal_id: str, approver: str = "alice") -> Decision:
    return Decision(proposal_id=proposal_id, approver_id=approver, rationale="seen it")


async def finish(handle: WorkflowHandle[Any, WorkflowState]) -> WorkflowState:
    async with asyncio.timeout(30):
        return await handle.result()


@pytest.mark.parametrize(
    ("signal", "status"), [(SIGNAL_APPROVE, _S.APPROVED), (SIGNAL_REJECT, _S.REJECTED)]
)
async def test_human_decision_is_recorded(
    environment: WorkflowEnvironment, signal: str, status: IncidentStatus
) -> None:
    h = Harness(environment, Fakes())
    async with h.worker():
        handle = await h.start()
        await handle.signal(signal, decision(await h.awaiting()))
        state = await finish(handle)
    assert state.status is status and h.status is status
    proposal = h.detail().proposal
    assert proposal is not None
    assert (proposal.approval_status, proposal.approver_id) == (status.value, "alice")
    assert proposal.rationale == "seen it"


async def test_silence_expires(environment: WorkflowEnvironment) -> None:
    h = Harness(environment, Fakes())
    async with h.worker():
        state = await finish(await h.start(ttl=2))
    assert state.status is _S.EXPIRED and h.status is _S.EXPIRED
    proposal = h.detail().proposal
    assert proposal is not None and proposal.approval_status == "EXPIRED"
    assert proposal.approver_id is None


async def test_approval_after_expiry_does_not_approve(environment: WorkflowEnvironment) -> None:
    """The worker is away past the deadline, so it sees the timer and the signal together."""
    h = Harness(environment, Fakes())
    async with h.worker():
        handle = await h.start(ttl=3)
        proposal_id = await h.awaiting()
    await environment.sleep(5)
    await handle.signal(SIGNAL_APPROVE, decision(proposal_id))
    async with h.worker():
        state = await finish(handle)
    assert state.status is _S.EXPIRED and h.status is _S.EXPIRED


async def test_early_and_mismatched_signals_never_approve(
    environment: WorkflowEnvironment,
) -> None:
    h = Harness(environment, Fakes())
    async with h.worker():
        handle = await h.start(coalesce=2, ttl=3)
        await handle.signal(SIGNAL_APPROVE, decision("guessed"))
        await handle.signal(SIGNAL_APPROVE, decision(""))
        proposal_id = await h.awaiting()
        await handle.signal(SIGNAL_APPROVE, decision("stale-" + proposal_id))
        state = await finish(handle)
    assert state.status is _S.EXPIRED


async def test_first_valid_decision_wins(environment: WorkflowEnvironment) -> None:
    h = Harness(environment, Fakes())
    async with h.worker():
        handle = await h.start()
        proposal_id = await h.awaiting()
    # Both are queued while no worker runs, so one task delivers both.
    await handle.signal(SIGNAL_REJECT, decision(proposal_id, "bob"))
    await handle.signal(SIGNAL_APPROVE, decision(proposal_id, "alice"))
    async with h.worker():
        state = await finish(handle)
    assert state.status is _S.REJECTED
    proposal = h.detail().proposal
    assert proposal is not None and proposal.approver_id == "bob"


async def test_policy_block_never_reaches_the_queue(environment: WorkflowEnvironment) -> None:
    h = Harness(environment, Fakes(allowed=False))
    async with h.worker():
        state = await finish(await h.start())
    assert state.status is _S.POLICY_BLOCKED and h.status is _S.POLICY_BLOCKED
    statuses = [e.detail.get("status") for e in h.detail().audit]
    assert "AWAITING_APPROVAL" not in statuses
    proposal = h.detail().proposal
    assert proposal is not None and not proposal.opa_decision.allowed


@pytest.mark.parametrize("status", [_S.CLOSED_NO_ACTION, _S.NEEDS_HUMAN_INVESTIGATION])
async def test_verdicts_without_a_proposal(
    environment: WorkflowEnvironment, status: IncidentStatus
) -> None:
    h = Harness(environment, Fakes(status=status))
    async with h.worker():
        state = await finish(await h.start())
    assert state.status is status and h.status is status
    assert h.detail().proposal is None and EVALUATE_POLICY not in h.fakes.calls
    assert h.detail().investigation is not None


@pytest.mark.parametrize("broken", [COLLECT_EVIDENCE, RUN_REASONING, EVALUATE_POLICY])
async def test_activity_failure_fails_closed(environment: WorkflowEnvironment, broken: str) -> None:
    h = Harness(environment, Fakes(broken=broken))
    async with h.worker():
        state = await finish(await h.start())
    assert state.status is _S.NEEDS_HUMAN_INVESTIGATION
    assert h.status is _S.NEEDS_HUMAN_INVESTIGATION
    assert h.detail().audit[-1].detail["activity"] == broken
    assert h.detail().proposal is None


@pytest.mark.parametrize("with_start_signal", [True, False])
async def test_duplicate_alerts_count_once_per_id(
    environment: WorkflowEnvironment, with_start_signal: bool
) -> None:
    h = Harness(environment, Fakes(status=_S.CLOSED_NO_ACTION))
    async with h.worker():
        handle = await h.start(coalesce=3, signal=with_start_signal)
        for i in range(20):  # four distinct IDs; a1 is also the first alert
            await handle.signal(SIGNAL_ADD_ALERT, alert(f"a{i % 4 + 1}"))
        queried = await handle.query(QUERY_STATE, result_type=WorkflowState)
        state = await finish(handle)
    assert queried.alert_count == state.alert_count == 4
    assert h.fakes.calls.count(RUN_REASONING) == 1


async def test_history_replays_deterministically(environment: WorkflowEnvironment) -> None:
    h = Harness(environment, Fakes())
    async with h.worker():
        handle = await h.start(coalesce=1)
        await handle.signal(SIGNAL_APPROVE, decision(await h.awaiting()))
        await finish(handle)
    replayer = Replayer(workflows=[IncidentTriageWorkflow], data_converter=pydantic_data_converter)
    await replayer.replay_workflow(await handle.fetch_history())
