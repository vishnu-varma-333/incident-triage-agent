"""One behaviour suite for both ledgers, then what only Postgres can get wrong.

The integration tests need `make up && make migrate`. They share the database with other runs,
so every test uses its own service name."""

import multiprocessing
import os
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from triage_control.contracts import InvestigationRecord, ProposalRecord, StatusRecord
from triage_control.memory import InMemoryIncidentRepository
from triage_control.postgres import PostgresIncidentRepository
from triage_control.repository import IncidentRepository, UnknownIncidentError
from triage_domain import (
    AlertEvent,
    BudgetUsage,
    IllegalTransitionError,
    IncidentStatus,
    PolicyDecision,
    Severity,
    SnapshotRef,
    workflow_id,
)
from triage_reasoning.graph import InvestigationResult, ProposalDraft
from triage_reasoning.schemas import HypothesisDraft

PG_DSN = os.environ.get("TRIAGE_PG_DSN", "postgresql://triage:triage_local@localhost:5433/triage")
FIRED = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
WORKERS = 24
CLOSE = (IncidentStatus.NEEDS_HUMAN_INVESTIGATION,)


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.integration)])
def repo(request: pytest.FixtureRequest) -> IncidentRepository:
    if request.param == "memory":
        return InMemoryIncidentRepository()
    return PostgresIncidentRepository(PG_DSN)


@pytest.fixture
def service() -> str:
    return f"svc-{uuid4().hex[:20]}"


def alert(service: str, **changes: Any) -> AlertEvent:
    values: dict[str, Any] = {
        "alert_id": str(uuid4()),
        "service_name": service,
        "alert_type": "error_rate",
        "environment": "production",
        "severity": Severity.CRITICAL,
        "fired_at": FIRED,
        "summary": "errors",
    }
    return AlertEvent.model_validate(values | changes)


def move(repo: IncidentRepository, incident_id: str, *statuses: IncidentStatus) -> None:
    for status in statuses:
        repo.record_status(StatusRecord(incident_id=incident_id, status=status))


def ref(digit: str) -> SnapshotRef:
    return SnapshotRef(
        snapshot_id=digit * 64,
        tool_name="git.list_deploys",
        args_hash="f" * 64,
        uri=f"s3://bucket/{digit}",
    )


def draft(status: str, supporting: list[str], refuting: list[str], **changes: Any) -> Any:
    values: dict[str, Any] = {
        "label": "H1",
        "claim": "bad deploy",
        "status": status,
        "supporting": supporting,
        "refuting": refuting,
        "confidence": 0.7,
    }
    return HypothesisDraft.model_validate(values | changes)


def investigation(incident_id: str, *hypotheses: HypothesisDraft) -> InvestigationRecord:
    return InvestigationRecord(
        incident_id=incident_id,
        result=InvestigationResult(
            status=IncidentStatus.NEEDS_HUMAN_INVESTIGATION,
            reason="inconclusive \x00",
            hypotheses=hypotheses,
            conclusion=None,
            verification=None,
            proposal=None,
            usage=BudgetUsage(steps=2, tokens=100),
            cost_usd=0.01,
            revisions=0,
            tool_errors=(),
            agent_calls={"lead": 1},
            manifest=(ref("a"), ref("b")),
        ),
    )


def proposal(incident_id: str, proposal_id: str, **changes: Any) -> ProposalRecord:
    values: dict[str, Any] = {
        "incident_id": incident_id,
        "proposal_id": proposal_id,
        "draft": ProposalDraft(
            action_type="revert_commit",
            target_service="checkout-api",
            environment="production",
            rollback_plan="redeploy",
            diff_payload={"sha": "abc1234", "flag": None},
        ),
        "opa_decision": PolicyDecision(allowed=True),
        "approval_status": "PENDING",
        "expires_at": FIRED + timedelta(minutes=30),
    }
    return ProposalRecord.model_validate(values | changes)


def test_alerts_coalesce_and_redelivery_counts_once(repo: IncidentRepository, service: str) -> None:
    first = alert(service)
    created = repo.claim_incident(first)
    assert created.created
    assert created.workflow_id == workflow_id(first)
    later = repo.claim_incident(alert(service, fired_at=FIRED + timedelta(hours=1)))
    again = repo.claim_incident(first)
    assert later == again == created.model_copy(update={"created": False})
    detail = repo.get_incident(created.incident_id)
    assert detail.alert_count == 2
    assert detail.incident.status == IncidentStatus.COALESCING
    assert detail.incident.service_name == service
    assert detail.investigation is None and detail.proposal is None and detail.audit == ()


def test_closed_incidents_lead_to_recurrence_ids(repo: IncidentRepository, service: str) -> None:
    first = alert(service)
    claims = [repo.claim_incident(first)]
    for _ in range(2):
        move(repo, claims[-1].incident_id, *CLOSE)
        claims.append(repo.claim_incident(alert(service)))
    assert [c.created for c in claims] == [True, True, True]
    assert [c.workflow_id for c in claims] == [workflow_id(first, recurrence=n) for n in range(3)]
    # A redelivery still belongs to the incident that has since closed.
    assert repo.claim_incident(first) == claims[0].model_copy(update={"created": False})
    assert repo.get_incident(claims[0].incident_id).alert_count == 1


def test_status_changes_are_audited_once(repo: IncidentRepository, service: str) -> None:
    incident_id = repo.claim_incident(alert(service)).incident_id
    record = StatusRecord(
        incident_id=incident_id,
        status=IncidentStatus.COLLECTING_EVIDENCE,
        detail={"attempt": 1},
    )
    repo.record_status(record)
    repo.record_status(record)
    with pytest.raises(IllegalTransitionError):
        move(repo, incident_id, IncidentStatus.APPROVED)
    detail = repo.get_incident(incident_id)
    assert detail.incident.status == IncidentStatus.COLLECTING_EVIDENCE
    assert detail.incident.updated_at >= detail.incident.created_at
    assert [(e.event_type, e.detail) for e in detail.audit] == [
        ("status", {"status": "COLLECTING_EVIDENCE", "attempt": 1})
    ]


def test_investigation_is_upserted(repo: IncidentRepository, service: str) -> None:
    incident_id = repo.claim_incident(alert(service)).incident_id
    record = investigation(incident_id, draft("SUPPORTED", ["E1"], []))
    repo.record_investigation(record)
    repo.record_investigation(record)
    assert repo.get_incident(incident_id).investigation == record
    replacement = investigation(incident_id)
    repo.record_investigation(replacement)
    assert repo.get_incident(incident_id).investigation == replacement


def test_proposal_is_upserted_and_audited_on_status_change(
    repo: IncidentRepository, service: str
) -> None:
    incident_id = repo.claim_incident(alert(service)).incident_id
    proposal_id = str(uuid4())
    pending = proposal(incident_id, proposal_id)
    repo.record_proposal(pending)
    repo.record_proposal(pending)
    approved = proposal(
        incident_id,
        proposal_id,
        approval_status="APPROVED",
        approver_id="alice",
        rationale="checked",
    )
    repo.record_proposal(approved)
    repo.record_proposal(approved)
    detail = repo.get_incident(incident_id)
    assert detail.proposal == approved
    assert [e.detail["approval_status"] for e in detail.audit] == ["PENDING", "APPROVED"]
    assert detail.audit[-1].detail == {
        "proposal_id": proposal_id,
        "approval_status": "APPROVED",
        "approver_id": "alice",
        "rationale": "checked",
    }


@pytest.mark.parametrize("identifier", ["not-a-uuid", str(uuid4())])
def test_unknown_incidents(repo: IncidentRepository, identifier: str) -> None:
    with pytest.raises(UnknownIncidentError):
        repo.get_incident(identifier)
    with pytest.raises(UnknownIncidentError):
        move(repo, identifier, *CLOSE)
    with pytest.raises(UnknownIncidentError):
        repo.record_investigation(investigation(identifier))
    with pytest.raises(UnknownIncidentError):
        repo.record_proposal(proposal(identifier, str(uuid4())))


def test_list_is_newest_first_with_counts(repo: IncidentRepository, service: str) -> None:
    older = repo.claim_incident(alert(service)).incident_id
    repo.claim_incident(alert(service))
    newer = repo.claim_incident(alert(service, alert_type="latency")).incident_id
    mine = [
        (str(s.incident.incident_id), s.alert_count)
        for s in repo.list_incidents(limit=10_000)
        if s.incident.service_name == service
    ]
    assert mine == [(newer, 1), (older, 2)]
    assert len(repo.list_incidents(limit=1)) == 1


def test_concurrent_claims_make_one_incident(repo: IncidentRepository, service: str) -> None:
    alerts = [alert(service) for _ in range(WORKERS)]
    deliveries = alerts + alerts  # every alert is also redelivered while the first is in flight
    barrier = threading.Barrier(len(deliveries))

    def claim(item: AlertEvent) -> tuple[str, bool]:
        barrier.wait(timeout=30)
        result = repo.claim_incident(item)
        return result.incident_id, result.created

    with ThreadPoolExecutor(len(deliveries)) as pool:
        results = list(pool.map(claim, deliveries))
    assert len({incident_id for incident_id, _ in results}) == 1
    assert sum(created for _, created in results) == 1
    assert repo.get_incident(results[0][0]).alert_count == WORKERS


@pytest.mark.integration
def test_concurrent_processes_make_one_incident_after_a_recurrence(service: str) -> None:
    repo = PostgresIncidentRepository(PG_DSN)
    closed = repo.claim_incident(alert(service))
    move(repo, closed.incident_id, *CLOSE)
    alerts = [alert(service) for _ in range(WORKERS)]
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(WORKERS, mp_context=context) as pool:
        claims = list(pool.map(repo.claim_incident, alerts))
    assert len({c.incident_id for c in claims}) == 1
    assert sum(c.created for c in claims) == 1
    assert claims[0].workflow_id == workflow_id(alerts[0], recurrence=1)
    assert repo.get_incident(claims[0].incident_id).alert_count == WORKERS


@pytest.mark.integration
def test_one_alert_id_raced_across_fingerprints_leaves_no_empty_incident(service: str) -> None:
    repo = PostgresIncidentRepository(PG_DSN)
    alert_id = str(uuid4())
    alerts = [alert(service, alert_id=alert_id, alert_type=f"kind_{n}") for n in range(WORKERS)]
    with ThreadPoolExecutor(WORKERS) as pool:
        claims = list(pool.map(repo.claim_incident, alerts))
    assert len({c.incident_id for c in claims}) == 1
    mine = [s for s in repo.list_incidents(10_000) if s.incident.service_name == service]
    assert [s.alert_count for s in mine] == [1]


@pytest.mark.integration
def test_alert_arriving_while_the_incident_closes_opens_a_new_one(service: str) -> None:
    repo = PostgresIncidentRepository(PG_DSN)
    first = repo.claim_incident(alert(service))
    with ThreadPoolExecutor(1) as pool, psycopg.connect(PG_DSN) as closing:
        closing.execute(
            "UPDATE incidents SET status = 'NEEDS_HUMAN_INVESTIGATION' WHERE incident_id = %s",
            (first.incident_id,),
        )
        pending = pool.submit(repo.claim_incident, alert(service))
        with pytest.raises(TimeoutError):
            pending.result(timeout=0.5)  # blocked on the closing transaction
        closing.commit()
        second = pending.result(timeout=10)
    assert second.created and second.incident_id != first.incident_id
    assert repo.get_incident(first.incident_id).alert_count == 1


@pytest.mark.integration
def test_concurrent_status_writes_audit_once(service: str) -> None:
    repo = PostgresIncidentRepository(PG_DSN)
    incident_id = repo.claim_incident(alert(service)).incident_id
    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(lambda _: move(repo, incident_id, *CLOSE), range(WORKERS)))
    assert len(repo.get_incident(incident_id).audit) == 1


@pytest.mark.integration
def test_status_and_audit_are_one_transaction(service: str, monkeypatch: Any) -> None:
    repo = PostgresIncidentRepository(PG_DSN)
    incident_id = repo.claim_incident(alert(service)).incident_id

    def broken(*args: Any) -> None:
        raise RuntimeError("audit failed")

    monkeypatch.setattr("triage_control.postgres._audit", broken)
    with pytest.raises(RuntimeError):
        move(repo, incident_id, *CLOSE)
    assert repo.get_incident(incident_id).incident.status == IncidentStatus.COALESCING


@pytest.mark.integration
def test_audit_log_cannot_be_rewritten(service: str) -> None:
    repo = PostgresIncidentRepository(PG_DSN)
    incident_id = repo.claim_incident(alert(service)).incident_id
    move(repo, incident_id, *CLOSE)
    with (
        pytest.raises(psycopg.errors.RaiseException),
        psycopg.connect(PG_DSN) as connection,
    ):
        connection.execute("DELETE FROM audit_log WHERE incident_id = %s", (incident_id,))


@pytest.mark.integration
def test_investigation_fills_the_evidence_and_hypothesis_tables(service: str) -> None:
    repo = PostgresIncidentRepository(PG_DSN)
    incident_id = repo.claim_incident(alert(service)).incident_id
    record = investigation(
        incident_id,
        draft("SUPPORTED", ["E2", "E2", "E9"], ["E1"], confidence=1.7),
        draft("SUPPORTED", ["E0", "E3"], []),
        draft("REFUTED", ["E1"], ["nonsense"], claim="nul\x00claim"),
        draft("REFUTED", [], ["E1"]),
    )
    query = (
        "SELECT hypothesis_id, claim, status, supporting_snapshot_ids, refuting_snapshot_ids, "
        "confidence FROM hypotheses WHERE incident_id = %s ORDER BY hypothesis_id"
    )
    repo.record_investigation(record)
    with psycopg.connect(PG_DSN) as connection:
        before = connection.execute(query, (incident_id,)).fetchall()
    repo.record_investigation(record)
    with psycopg.connect(PG_DSN) as connection:
        after = connection.execute(query, (incident_id,)).fetchall()
        snapshots = connection.execute(
            "SELECT snapshot_id, args_hash, s3_uri, sha256 FROM evidence_snapshots "
            "WHERE incident_id = %s ORDER BY snapshot_id",
            (incident_id,),
        ).fetchall()
    assert before == after
    a, b = "a" * 64, "b" * 64
    assert sorted(row[1:] for row in after) == sorted(
        [
            ("bad deploy", "SUPPORTED", [b], [a], 1.0),
            ("bad deploy", "INCONCLUSIVE", [], [], 0.7),
            ("nulclaim", "INCONCLUSIVE", [a], [], 0.7),
            ("bad deploy", "REFUTED", [], [a], 0.7),
        ]
    )
    assert snapshots == [
        (a, "f" * 64, "s3://bucket/a", a),
        (b, "f" * 64, "s3://bucket/b", b),
    ]


@pytest.mark.integration
def test_database_refuses_what_policy_did_not_allow(service: str) -> None:
    repo = PostgresIncidentRepository(PG_DSN)
    incident_id = repo.claim_incident(alert(service)).incident_id
    blocked = proposal(
        incident_id,
        str(uuid4()),
        opa_decision=PolicyDecision(allowed=False, violations=("no",)),
        approval_status="APPROVED",
        approver_id="alice",
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        repo.record_proposal(blocked)
    assert repo.get_incident(incident_id).audit == ()


@pytest.mark.integration
def test_a_proposal_cannot_move_between_incidents(service: str) -> None:
    repo = PostgresIncidentRepository(PG_DSN)
    one = repo.claim_incident(alert(service)).incident_id
    two = repo.claim_incident(alert(service, alert_type="latency")).incident_id
    proposal_id = str(uuid4())
    repo.record_proposal(proposal(one, proposal_id))
    with pytest.raises(ValueError, match="another incident"):
        repo.record_proposal(proposal(two, proposal_id))
    assert repo.get_incident(two).proposal is None
