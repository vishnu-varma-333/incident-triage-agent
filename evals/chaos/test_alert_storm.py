"""Proof point 1: 20 duplicate alerts within 5 seconds make exactly one workflow.

No worker runs: the workflow's history then holds exactly what the API sent to Temporal.
Run against `make up && make migrate`.
"""

import asyncio
import time
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client
from triage_control.contracts import SIGNAL_ADD_ALERT, StatusRecord
from triage_control.postgres import PostgresIncidentRepository
from triage_domain import IncidentStatus
from triage_world.archetypes import Archetype
from triage_world.scenario import generate

from chaos.chaos_worker import PG_DSN, TEMPORAL
from chaos.harness import AUTH, serving_api, signed_request, unique_alert

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

ALERTS = 20
WINDOW_SECONDS = 5.0


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize("gap", [0.0, 0.2], ids=["burst", "spread"])
@pytest.mark.parametrize("same_id", [False, True], ids=["new-ids", "redelivery"])
async def test_alert_storm_makes_one_workflow(gap: float, same_id: bool) -> None:
    # Only the alert is used, so nothing is seeded.
    base = unique_alert(generate(Archetype.BAD_FEATURE_FLAG, 1, datetime.now(UTC)).alert)
    alerts = [
        base if same_id else base.model_copy(update={"alert_id": f"{base.alert_id}-{n}"})
        for n in range(ALERTS)
    ]
    queue = f"chaos-storm-{uuid4()}"
    temporal = await Client.connect(TEMPORAL)
    workflow_ids: set[str] = set()
    incident_ids: set[str] = set()

    try:
        with serving_api(queue) as url:
            limits = httpx.Limits(max_connections=ALERTS)
            async with httpx.AsyncClient(base_url=url, limits=limits, timeout=15) as api:

                async def send(number: int) -> httpx.Response:
                    await asyncio.sleep(number * gap)
                    body, headers = signed_request(alerts[number])
                    return await api.post("/webhooks/alerts", content=body, headers=headers)

                started = time.monotonic()
                replies = await asyncio.gather(*(send(n) for n in range(ALERTS)))
                elapsed = time.monotonic() - started

                assert [r.status_code for r in replies] == [202] * ALERTS
                workflow_ids = {r.json()["workflow_id"] for r in replies}
                incident_ids = {r.json()["incident_id"] for r in replies}
                assert elapsed < WINDOW_SECONDS
                assert len(workflow_ids) == 1 and len(incident_ids) == 1
                assert sum(r.json()["created"] for r in replies) == 1

                detail = (
                    await api.get(f"/incidents/{next(iter(incident_ids))}", headers=AUTH)
                ).json()
                assert detail["alert_count"] == (1 if same_id else ALERTS)

        (workflow_id,) = workflow_ids
        history = await temporal.get_workflow_handle(workflow_id).fetch_history()
        kinds = [event.event_type for event in history.events]
        assert kinds.count(EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED) == 1
        signals = [
            event.workflow_execution_signaled_event_attributes.signal_name
            for event in history.events
            if event.event_type == EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED
        ]
        assert signals == [SIGNAL_ADD_ALERT] * ALERTS

        # Exactly one execution on this run's queue (visibility lags slightly behind).
        deadline = time.monotonic() + 30
        while not (
            found := [w.id async for w in temporal.list_workflows(f"TaskQueue = '{queue}'")]
        ):
            assert time.monotonic() < deadline, "workflow never became visible"
            await asyncio.sleep(0.5)
        assert found == [workflow_id]
    finally:
        for workflow_id in workflow_ids:
            await temporal.get_workflow_handle(workflow_id).terminate("chaos test finished")
        repository = PostgresIncidentRepository(PG_DSN)
        for incident_id in incident_ids:  # leave no active incident behind
            repository.record_status(
                StatusRecord(
                    incident_id=incident_id,
                    status=IncidentStatus.NEEDS_HUMAN_INVESTIGATION,
                    detail={"reason": "chaos test cleanup"},
                )
            )
