"""Regenerate the checked-in workflow histories from real runs with fake activities.

uv run python evals/make_histories.py        # needs Temporal on localhost:7233

Regenerate only for an intended, versioned workflow change: the old histories are what prove
that running workflows survive a deploy.
"""

import asyncio
import base64
import json
import socket
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from activities.records import RecordActivities
from harness import HISTORIES
from temporalio import activity
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker
from triage_control.contracts import (
    COLLECT_EVIDENCE,
    EVALUATE_POLICY,
    RUN_REASONING,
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

IDENTITY = "eval-history"  # the default identity carries this machine's host name
ALERT = AlertEvent(
    alert_id="history",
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


class Fakes:
    def __init__(self, name: str) -> None:
        self.name = name

    @activity.defn(name=COLLECT_EVIDENCE)
    async def collect(self, request: CollectInput) -> tuple[SnapshotRef, ...]:
        if self.name == "activity_failure":
            raise ApplicationError("telemetry is down", non_retryable=True)
        ref = SnapshotRef(snapshot_id="0" * 64, tool_name="t", args_hash="1" * 64, uri="memory://x")
        return (ref,)

    @activity.defn(name=RUN_REASONING)
    async def reason(self, request: ReasoningInput) -> InvestigationResult:
        escalate = self.name == "escalation"
        return InvestigationResult(
            status=IncidentStatus.NEEDS_HUMAN_INVESTIGATION
            if escalate
            else IncidentStatus.POLICY_CHECK,
            reason="scripted",
            hypotheses=(),
            conclusion=None,
            verification=None,
            proposal=None if escalate else DRAFT,
            usage=BudgetUsage(),
            cost_usd=None,
            revisions=0,
            tool_errors=(),
            agent_calls={},
            manifest=request.manifest,
        )

    @activity.defn(name=EVALUATE_POLICY)
    async def policy(self, request: PolicyInput) -> PolicyDecision:
        allowed = self.name != "policy_blocked"
        return PolicyDecision(allowed=allowed, violations=() if allowed else ("protected_flag",))


def _without_stack_traces(value: Any) -> Any:
    """Failure events quote local source paths, which the replayer does not need."""
    if isinstance(value, dict):
        return {k: _without_stack_traces(v) for k, v in value.items() if k != "stackTrace"}
    if isinstance(value, list):
        return [_without_stack_traces(v) for v in value]
    return value


def _check_anonymous(text: str) -> None:
    decoded = [text]

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "data" and isinstance(item, str):
                    decoded.append(base64.b64decode(item).decode(errors="replace"))
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(json.loads(text))
    for part in decoded:
        for private in ("/Users/", "/home/", socket.gethostname()):
            if private in part:
                raise SystemExit(f"history would publish {private!r}")


async def generate(client: Client, name: str) -> None:
    ledger = InMemoryIncidentRepository()
    incident_id = ledger.claim_incident(ALERT).incident_id
    fakes, records = Fakes(name), RecordActivities(ledger)
    queue = f"eval-history-{uuid4()}"
    async with Worker(
        client,
        task_queue=queue,
        identity=IDENTITY,
        workflows=[IncidentTriageWorkflow],
        activities=[
            fakes.collect,
            fakes.reason,
            fakes.policy,
            records.record_status,
            records.record_investigation,
            records.record_proposal,
        ],
    ):
        handle = await client.start_workflow(
            WORKFLOW_NAME,
            WorkflowInput(
                incident_id=incident_id,
                first_alert=ALERT,
                coalesce_seconds=0,
                approval_ttl_seconds=3 if name == "expiry" else 120,
            ),
            id=f"eval-history-{name}-{uuid4()}",
            task_queue=queue,
            result_type=WorkflowState,
        )
        async with asyncio.timeout(60):
            if signal := {"approval": SIGNAL_APPROVE, "rejection": SIGNAL_REJECT}.get(name):
                while ledger.get_incident(incident_id).incident.status != "AWAITING_APPROVAL":
                    await asyncio.sleep(0.05)
                proposal = ledger.get_incident(incident_id).proposal
                assert proposal is not None  # noqa: S101
                decision = Decision(
                    proposal_id=proposal.proposal_id, approver_id="alice", rationale="seen it"
                )
                await handle.signal(signal, decision)
            await handle.result()
        history = await handle.fetch_history()
    text = json.dumps(_without_stack_traces(json.loads(history.to_json())), indent=1) + "\n"
    _check_anonymous(text)
    (HISTORIES / f"{name}.json").write_text(text)
    print(f"wrote {name}.json ({len(history.events)} events)")


async def main() -> None:
    client = await Client.connect(
        "localhost:7233", data_converter=pydantic_data_converter, identity=IDENTITY
    )
    HISTORIES.mkdir(parents=True, exist_ok=True)
    for name in (
        "approval",
        "rejection",
        "expiry",
        "escalation",
        "policy_blocked",
        "activity_failure",
    ):
        await generate(client, name)


if __name__ == "__main__":
    asyncio.run(main())
