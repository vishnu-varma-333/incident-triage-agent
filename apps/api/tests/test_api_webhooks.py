import asyncio
import json
from typing import Any

import httpx
import pytest
from api_server.app import create_app
from api_server.fakes import InMemoryTemporalGateway
from api_server.security import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign
from api_server.settings import Settings, SettingsError, load_settings
from fastapi.testclient import TestClient
from triage_control.contracts import StatusRecord
from triage_control.memory import InMemoryIncidentRepository
from triage_domain import IncidentStatus

SECRET = "test-secret"
NOW = 1_800_000_000.0
URL = "/webhooks/alerts"


class Harness:
    def __init__(self) -> None:
        self.repository = InMemoryIncidentRepository()
        self.temporal = InMemoryTemporalGateway()
        settings = Settings(webhook_secret=SECRET, approver_tokens={"alice": "a"})
        self.app = create_app(settings, self.repository, self.temporal, clock=lambda: NOW)
        self.client = TestClient(self.app)

    def send(self, body: bytes, **signing: Any) -> Any:  # TestClient response type varies
        return self.client.post(URL, content=body, headers=headers(body, **signing))


def alert(alert_id: str = "a-1", **changes: Any) -> bytes:
    fields = {
        "alert_id": alert_id,
        "service_name": "checkout",
        "alert_type": "high_error_rate",
        "environment": "production",
        "severity": "critical",
        "fired_at": "2027-01-15T08:00:00Z",
    }
    return json.dumps(fields | changes).encode()


def headers(body: bytes, secret: str = SECRET, at: float = NOW) -> dict[str, str]:
    timestamp = str(int(at))
    return {TIMESTAMP_HEADER: timestamp, SIGNATURE_HEADER: sign(secret, timestamp, body)}


def test_signed_alert_starts_one_workflow() -> None:
    h = Harness()
    response = h.send(alert())
    assert response.status_code == 202
    accepted = response.json()
    assert accepted["created"] is True
    started = h.temporal.started[accepted["workflow_id"]]
    assert started.incident_id == accepted["incident_id"]
    assert started.first_alert.alert_id == "a-1"
    assert [a.alert_id for a in h.temporal.alerts[accepted["workflow_id"]]] == ["a-1"]


@pytest.mark.parametrize("offset", [-300, 300])
def test_edge_of_replay_window_is_accepted(offset: int) -> None:
    assert Harness().send(alert(), at=NOW + offset).status_code == 202


@pytest.mark.parametrize("signing", [{"secret": "wrong"}, {"at": NOW - 301}, {"at": NOW + 301}])
def test_bad_or_stale_signature_is_rejected(signing: dict[str, Any]) -> None:
    h = Harness()
    assert h.send(alert(), **signing).status_code == 401
    assert h.repository.list_incidents() == ()
    assert h.temporal.started == {}


@pytest.mark.parametrize(
    "change",
    [
        {TIMESTAMP_HEADER: None},
        {SIGNATURE_HEADER: None},
        {TIMESTAMP_HEADER: "soon"},
        {TIMESTAMP_HEADER: str(int(NOW) - 1)},  # not the timestamp that was signed
        {SIGNATURE_HEADER: "é".encode("latin-1")},
    ],
)
def test_missing_or_tampered_headers_are_rejected(change: dict[str, Any]) -> None:
    h = Harness()
    body = alert()
    merged: dict[str, Any] = headers(body) | change
    sent = {name: value for name, value in merged.items() if value is not None}
    assert h.client.post(URL, content=body, headers=sent).status_code == 401
    assert h.repository.list_incidents() == ()


def test_tampered_body_is_rejected() -> None:
    h = Harness()
    response = h.client.post(URL, content=alert("a-2"), headers=headers(alert("a-1")))
    assert response.status_code == 401


def test_authentication_precedes_parsing() -> None:
    h = Harness()
    assert h.send(b"not json", secret="wrong").status_code == 401
    assert h.send(b"not json").status_code == 422
    assert h.send(alert(approver_id="mallory")).status_code == 422
    assert h.repository.list_incidents() == ()


def test_oversized_body_is_rejected_with_or_without_content_length() -> None:
    h = Harness()
    body = alert(summary="x" * 70_000)
    assert h.send(body).status_code == 413
    chunked = h.client.post(
        URL, content=iter([body[:40_000], body[40_000:]]), headers=headers(body)
    )
    assert chunked.status_code == 413
    assert h.repository.list_incidents() == ()


@pytest.mark.parametrize("same_alert_id", [True, False])
def test_twenty_concurrent_duplicates_make_one_incident(same_alert_id: bool) -> None:
    h = Harness()
    bodies = [alert("a-1" if same_alert_id else f"a-{n}") for n in range(20)]

    async def storm() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=h.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return list(
                await asyncio.gather(
                    *(client.post(URL, content=b, headers=headers(b)) for b in bodies)
                )
            )

    responses = asyncio.run(storm())
    assert {r.status_code for r in responses} == {202}
    assert len({r.json()["incident_id"] for r in responses}) == 1
    assert len({r.json()["workflow_id"] for r in responses}) == 1
    assert sum(r.json()["created"] for r in responses) == 1
    assert len(h.temporal.started) == 1
    (summary,) = h.repository.list_incidents()
    assert summary.alert_count == (1 if same_alert_id else 20)


def test_outage_returns_503_and_the_retry_starts_the_workflow() -> None:
    h = Harness()
    h.temporal.available = False
    failed = h.send(alert())
    assert failed.status_code == 503
    assert failed.headers["Retry-After"] == "5"
    assert h.temporal.started == {}

    h.temporal.available = True
    retry = h.send(alert())
    assert retry.status_code == 202
    assert retry.json()["created"] is False
    assert list(h.temporal.started) == [retry.json()["workflow_id"]]
    assert len(h.repository.list_incidents()) == 1


def test_redelivery_after_close_signals_nothing() -> None:
    h = Harness()
    first = h.send(alert()).json()
    h.repository.record_status(
        StatusRecord(
            incident_id=first["incident_id"], status=IncidentStatus.NEEDS_HUMAN_INVESTIGATION
        )
    )
    h.temporal.closed.add(first["workflow_id"])
    again = h.send(alert())
    assert again.status_code == 202
    assert again.json() == first | {"created": False}
    assert len(h.temporal.alerts[first["workflow_id"]]) == 1


def test_closed_workflow_with_open_incident_escalates_and_is_not_restarted() -> None:
    h = Harness()
    first = h.send(alert()).json()
    h.temporal.closed.add(first["workflow_id"])

    absorbed = h.send(alert("a-2"))
    assert absorbed.status_code == 202
    assert absorbed.json()["incident_id"] == first["incident_id"]
    detail = h.repository.get_incident(first["incident_id"])
    assert detail.incident.status == IncidentStatus.NEEDS_HUMAN_INVESTIGATION
    assert len(h.temporal.alerts[first["workflow_id"]]) == 1

    recurrence = h.send(alert("a-3")).json()
    assert recurrence["created"] is True
    assert recurrence["workflow_id"] != first["workflow_id"]


ENV = {
    "TRIAGE_PG_DSN": "postgresql://localhost/x",
    "TRIAGE_WEBHOOK_SECRET": "s",
    "TRIAGE_APPROVER_TOKENS": "alice:one, bob:two",
}


def test_settings_from_environment() -> None:
    settings = load_settings(ENV)
    assert settings.approver_tokens == {"alice": "one", "bob": "two"}
    assert settings.temporal_address == "localhost:7233"
    assert "one" not in repr(settings)


@pytest.mark.parametrize(
    "override",
    [
        {"TRIAGE_WEBHOOK_SECRET": ""},
        {"TRIAGE_WEBHOOK_SECRET": "  "},
        {"TRIAGE_PG_DSN": ""},
        {"TRIAGE_APPROVER_TOKENS": ""},
        {"TRIAGE_APPROVER_TOKENS": " , "},
        {"TRIAGE_APPROVER_TOKENS": "alice:"},
        {"TRIAGE_APPROVER_TOKENS": "just-a-token"},
        {"TRIAGE_APPROVER_TOKENS": "alice:one,bob:one"},
        {"TRIAGE_APPROVER_TOKENS": "alice:one,alice:two"},
    ],
)
def test_unsafe_settings_refuse_to_start(override: dict[str, str]) -> None:
    with pytest.raises(SettingsError):
        load_settings(ENV | override)
