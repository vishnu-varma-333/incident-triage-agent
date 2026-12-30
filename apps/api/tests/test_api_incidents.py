import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from api_server.app import create_app
from api_server.fakes import InMemoryTemporalGateway
from api_server.gateway import (
    TemporalClientGateway,
    TemporalUnavailableError,
    WorkflowClosedError,
)
from api_server.settings import Settings
from fastapi.testclient import TestClient
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode
from triage_control.contracts import (
    SIGNAL_APPROVE,
    SIGNAL_REJECT,
    TASK_QUEUE,
    WORKFLOW_NAME,
    Decision,
    ProposalRecord,
    StatusRecord,
    WorkflowInput,
)
from triage_control.memory import InMemoryIncidentRepository
from triage_domain import ActionType, AlertEvent, IncidentStatus, PolicyDecision, Severity
from triage_reasoning.graph import ProposalDraft

ALICE = {"Authorization": "Bearer alice-token"}
BOB = {"Authorization": "Bearer bob-token"}
NOW = datetime(2027, 1, 15, 8, 0, tzinfo=UTC)
ALERT = AlertEvent(
    alert_id="a-1",
    service_name="checkout",
    alert_type="high_error_rate",
    environment="production",
    severity=Severity.CRITICAL,
    fired_at=NOW,
)


def proposal(incident_id: str, **changes: Any) -> ProposalRecord:
    draft = ProposalDraft(
        action_type=ActionType.REVERT_COMMIT,
        target_service="checkout",
        environment="production",
        rollback_plan="re-apply the commit",
        diff_payload={},
    )
    record = ProposalRecord(
        incident_id=incident_id,
        proposal_id="p-1",
        draft=draft,
        opa_decision=PolicyDecision(allowed=True),
        approval_status="PENDING",
        expires_at=NOW + timedelta(minutes=30),
    )
    return record.model_copy(update=changes)


class Harness:
    def __init__(self, *, awaiting: bool = True) -> None:
        self.repository = InMemoryIncidentRepository()
        self.temporal = InMemoryTemporalGateway()
        settings = Settings(
            webhook_secret="s", approver_tokens={"alice": "alice-token", "bob": "bob-token"}
        )
        app = create_app(settings, self.repository, self.temporal, clock=NOW.timestamp)
        self.client = TestClient(app)
        claim = self.repository.claim_incident(ALERT)
        self.incident_id, self.workflow_id = claim.incident_id, claim.workflow_id
        workflow_input = WorkflowInput(incident_id=self.incident_id, first_alert=ALERT)
        asyncio.run(self.temporal.signal_with_start_alert(self.workflow_id, workflow_input, ALERT))
        if awaiting:
            for status in (
                IncidentStatus.COLLECTING_EVIDENCE,
                IncidentStatus.INVESTIGATING,
                IncidentStatus.POLICY_CHECK,
                IncidentStatus.AWAITING_APPROVAL,
            ):
                self.status(status)
            self.repository.record_proposal(proposal(self.incident_id))

    def status(self, status: IncidentStatus) -> None:
        self.repository.record_status(StatusRecord(incident_id=self.incident_id, status=status))

    def path(self, action: str) -> str:
        return f"/incidents/{self.incident_id}/{action}"


def test_healthz_needs_no_token() -> None:
    assert Harness().client.get("/healthz").json() == {"status": "ok"}


@pytest.mark.parametrize(
    "auth", [{}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic alice-token"}]
)
def test_reads_and_decisions_require_a_token(auth: dict[str, str]) -> None:
    h = Harness()
    body = {"proposal_id": "p-1"}
    for response in (
        h.client.get("/incidents", headers=auth),
        h.client.get(f"/incidents/{h.incident_id}", headers=auth),
        h.client.get("/incidents/unknown", headers=auth),
        h.client.post(h.path("approve"), json=body, headers=auth),
        h.client.post(h.path("reject"), json=body, headers=auth),
        h.client.post(h.path("approve"), json={}, headers=auth),
    ):
        assert response.status_code == 401
    assert h.temporal.decisions == []


def test_list_and_detail() -> None:
    h = Harness()
    (summary,) = h.client.get("/incidents", headers=ALICE).json()
    assert summary["incident"]["incident_id"] == h.incident_id
    detail = h.client.get(f"/incidents/{h.incident_id}", headers=ALICE).json()
    assert detail["proposal"]["proposal_id"] == "p-1"
    assert h.client.get("/incidents?limit=0", headers=ALICE).status_code == 422


@pytest.mark.parametrize("incident_id", [str(uuid4()), "not-a-uuid"])
def test_unknown_incident_is_404(incident_id: str) -> None:
    h = Harness()
    assert h.client.get(f"/incidents/{incident_id}", headers=ALICE).status_code == 404
    response = h.client.post(
        f"/incidents/{incident_id}/approve", json={"proposal_id": "p-1"}, headers=ALICE
    )
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("action", "signal"), [("approve", SIGNAL_APPROVE), ("reject", SIGNAL_REJECT)]
)
def test_decision_is_signalled_and_not_written(action: str, signal: str) -> None:
    h = Harness()
    before = h.repository.get_incident(h.incident_id)
    response = h.client.post(
        h.path(action), json={"proposal_id": "p-1", "rationale": "ok"}, headers=BOB
    )
    assert response.status_code == 202
    assert response.json()["status"] == "submitted"
    assert h.temporal.decisions == [
        (h.workflow_id, signal, Decision(proposal_id="p-1", approver_id="bob", rationale="ok"))
    ]
    assert h.repository.get_incident(h.incident_id) == before


def test_approver_identity_cannot_be_spoofed() -> None:
    h = Harness()
    spoofed = h.client.post(
        h.path("approve"), json={"proposal_id": "p-1", "approver_id": "bob"}, headers=ALICE
    )
    assert spoofed.status_code == 422
    assert h.temporal.decisions == []
    response = h.client.post(
        h.path("approve") + "?approver_id=bob",
        json={"proposal_id": "p-1"},
        headers=ALICE | {"X-Approver-Id": "bob"},
    )
    assert response.json()["approver_id"] == "alice"
    assert h.temporal.decisions[0][2].approver_id == "alice"


def conflict(h: Harness, proposal_id: str = "p-1") -> str:
    response = h.client.post(h.path("approve"), json={"proposal_id": proposal_id}, headers=ALICE)
    assert response.status_code == 409
    assert h.temporal.decisions == []
    return str(response.json()["detail"])


def test_not_awaiting_approval() -> None:
    assert "not awaiting" in conflict(Harness(awaiting=False))


def test_pending_proposal_outside_awaiting_approval() -> None:
    h = Harness(awaiting=False)
    h.repository.record_proposal(proposal(h.incident_id))
    assert "not awaiting" in conflict(h)


def test_wrong_proposal() -> None:
    assert "does not match" in conflict(Harness(), "p-2")


@pytest.mark.parametrize("decided", ["APPROVED", "REJECTED"])
def test_already_decided(decided: str) -> None:
    h = Harness()
    h.repository.record_proposal(proposal(h.incident_id, approval_status=decided))
    assert "already been decided" in conflict(h)


@pytest.mark.parametrize("changes", [{"expires_at": NOW}, {"approval_status": "EXPIRED"}])
def test_expired(changes: dict[str, Any]) -> None:
    h = Harness()
    h.repository.record_proposal(proposal(h.incident_id, **changes))
    assert "expired" in conflict(h)


def test_closed_workflow_is_a_conflict() -> None:
    h = Harness()
    h.temporal.closed.add(h.workflow_id)
    assert "no longer waiting" in conflict(h)


def test_decision_during_outage_is_503() -> None:
    h = Harness()
    h.temporal.available = False
    response = h.client.post(h.path("approve"), json={"proposal_id": "p-1"}, headers=ALICE)
    assert response.status_code == 503


class StubClient:
    """Records what the real gateway passes to temporalio, or raises what it would."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.started: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def start_workflow(self, *args: Any, **kwargs: Any) -> None:
        if self.error:
            raise self.error
        self.started.append((args, kwargs))

    def get_workflow_handle(self, workflow_id: str) -> "StubClient":
        return self

    async def signal(self, *args: Any, **kwargs: Any) -> None:
        if self.error:
            raise self.error


def real_gateway(stub: StubClient) -> TemporalClientGateway:
    gateway = TemporalClientGateway("unused:1")
    gateway._client = stub  # type: ignore[assignment]
    return gateway


def test_gateway_signal_with_start_arguments() -> None:
    stub = StubClient()
    workflow_input = WorkflowInput(incident_id="i", first_alert=ALERT)
    asyncio.run(real_gateway(stub).signal_with_start_alert("w", workflow_input, ALERT))
    ((args, kwargs),) = stub.started
    assert args == (WORKFLOW_NAME, workflow_input)
    assert kwargs["id"] == "w"
    assert kwargs["task_queue"] == TASK_QUEUE
    assert kwargs["start_signal"] == "add_alert"
    assert kwargs["start_signal_args"] == [ALERT]
    assert kwargs["id_reuse_policy"] == WorkflowIDReusePolicy.REJECT_DUPLICATE


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (WorkflowAlreadyStartedError("w", WORKFLOW_NAME), WorkflowClosedError),
        (RPCError("down", RPCStatusCode.UNAVAILABLE, b""), TemporalUnavailableError),
        (RuntimeError("connect failed"), TemporalUnavailableError),
    ],
)
def test_gateway_start_errors(raised: Exception, expected: type[Exception]) -> None:
    workflow_input = WorkflowInput(incident_id="i", first_alert=ALERT)
    gateway = real_gateway(StubClient(raised))
    with pytest.raises(expected):
        asyncio.run(gateway.signal_with_start_alert("w", workflow_input, ALERT))


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (RPCStatusCode.NOT_FOUND, WorkflowClosedError),
        (RPCStatusCode.UNAVAILABLE, TemporalUnavailableError),
    ],
)
def test_gateway_signal_errors(status: RPCStatusCode, expected: type[Exception]) -> None:
    gateway = real_gateway(StubClient(RPCError("x", status, b"")))
    decision = Decision(proposal_id="p", approver_id="alice")
    with pytest.raises(expected):
        asyncio.run(gateway.signal_decision("w", SIGNAL_APPROVE, decision))


def test_gateway_unreachable_server_is_unavailable() -> None:
    gateway = TemporalClientGateway("127.0.0.1:1", timeout=2)
    workflow_input = WorkflowInput(incident_id="i", first_alert=ALERT)
    with pytest.raises(TemporalUnavailableError):
        asyncio.run(gateway.signal_with_start_alert("w", workflow_input, ALERT))
