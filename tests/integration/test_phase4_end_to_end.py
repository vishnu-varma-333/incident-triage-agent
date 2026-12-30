"""Phase 4 exit gate: 20 duplicate alerts -> 1 workflow -> human pause -> approve over HTTP.

Everything is real (API, Temporal, worker, MCP servers, ClickHouse, S3, Postgres, OPA, verifier)
except the model, which is scripted. This proves the plumbing, not the quality of the reasoning.

Run against `make up && make migrate`.
"""

import asyncio
import json
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from activities.investigation import InvestigationActivities, mcp_gateways
from activities.policy import PolicyActivities
from activities.records import RecordActivities
from api_server import security
from api_server.app import create_app
from api_server.gateway import TemporalClientGateway
from api_server.settings import Settings
from git_server.server import build_server as git_server
from runbook_server.server import build_server as runbook_server
from telemetry_server.server import build_server as telemetry_server
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker
from test_graph import assessment, conclusion
from triage_control.postgres import PostgresIncidentRepository
from triage_reasoning.llm import ModelRequest, ModelResponse
from triage_reasoning.multi import MultiAgentInvestigator, multi_agent_settings
from triage_reasoning.run import blob_store
from triage_snapshots import SnapshotStore
from triage_tools.gateway import ToolGateway
from triage_world.archetypes import Archetype
from triage_world.scenario import generate
from triage_world.seed import admin_client, database_name, load
from workflows.incident import IncidentTriageWorkflow

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

PG_DSN = "postgresql://triage:triage_local@localhost:5433/triage"
SECRET = "e2e-webhook-secret"
TOKEN = "e2e-approver-token"
FLAG = "fast_checkout_v2"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class ScriptedModel:
    """A test double that always blames the feature flag, citing the flag-change evidence."""

    async def complete(self, request: ModelRequest) -> ModelResponse:
        answers: dict[str, dict[str, Any]] = {
            "SpecialistReport": {
                "findings": [],
                "hypotheses": [],
                "queries": [],
                "ready_to_conclude": True,
            },
            "Assessment": assessment(ready=True),
            "Conclusion": conclusion(
                culprit_sha=None,
                culprit_flag=FLAG,
                summary=f"The rollout of {FLAG} preceded the errors.",
                observed_facts=[{"statement": f"{FLAG} was changed.", "evidence": ["E4"]}],
                proposed_action="disable_feature_flag",
                rollback_plan="Restore the previous rollout percentage.",
            ),
        }
        return ModelResponse(
            content=json.dumps(answers[request.schema_name]),
            input_tokens=100,
            cached_input_tokens=0,
            output_tokens=10,
        )


def signed(body: bytes) -> dict[str, str]:
    now = str(int(time.time()))
    return {
        security.TIMESTAMP_HEADER: now,
        security.SIGNATURE_HEADER: security.sign(SECRET, now, body),
    }


async def test_alert_storm_to_human_approval(tmp_path: Path) -> None:
    scenario = generate(Archetype.BAD_FEATURE_FLAG, 4004, datetime.now(UTC))
    admin = admin_client()
    load(scenario, admin, tmp_path)
    public = tmp_path / "scenarios" / scenario.scenario_id
    snapshots = SnapshotStore(blob_store())
    repository = PostgresIncidentRepository(PG_DSN)
    queue = f"e2e-{uuid4()}"
    temporal = await Client.connect("localhost:7233", data_converter=pydantic_data_converter)

    def servers() -> Mapping[str, Any]:
        return {
            "telemetry": telemetry_server(admin, database_name(scenario.scenario_id)),
            "git": git_server(public / "ledger.json"),
            "runbooks": runbook_server(),
        }

    def investigator(gateway: ToolGateway) -> MultiAgentInvestigator:
        model = ScriptedModel()
        return MultiAgentInvestigator(gateway, model, multi_agent_settings("scripted/e2e"))

    investigation = InvestigationActivities(
        mcp_gateways(servers, snapshots), investigator, snapshots
    )
    records = RecordActivities(repository)
    app = create_app(
        Settings(webhook_secret=SECRET, approver_tokens={"oncall": TOKEN}),
        repository,
        TemporalClientGateway("localhost:7233", task_queue=queue),
    )
    # A unique alert type gives this run its own fingerprint in the shared database.
    alert = scenario.alert.model_copy(update={"alert_type": f"e2e_{uuid4().hex[:12]}"})
    auth = {"Authorization": f"Bearer {TOKEN}"}

    try:
        async with httpx.AsyncClient() as opa:
            policy = PolicyActivities("http://localhost:8181", opa)
            async with (
                Worker(
                    temporal,
                    task_queue=queue,
                    workflows=[IncidentTriageWorkflow],
                    activities=[
                        investigation.collect_initial_evidence,
                        investigation.run_reasoning_graph,
                        policy.evaluate_opa_policy,
                        records.record_status,
                        records.record_investigation,
                        records.record_proposal,
                    ],
                ),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://api"
                ) as api,
            ):

                async def send(number: int) -> httpx.Response:
                    event = alert.model_copy(update={"alert_id": f"{queue}-{number}"})
                    body = event.model_dump_json().encode()
                    return await api.post("/webhooks/alerts", content=body, headers=signed(body))

                async def wait_for(status: str) -> dict[str, Any]:
                    deadline = time.monotonic() + 90
                    while True:
                        reply = await api.get(f"/incidents/{incident}", headers=auth)
                        detail: dict[str, Any] = reply.json()
                        if detail["incident"]["status"] == status:
                            return detail
                        assert time.monotonic() < deadline, detail["audit"]
                        await asyncio.sleep(0.5)

                replies = await asyncio.gather(*(send(n) for n in range(20)))
                assert [r.status_code for r in replies] == [202] * 20
                assert len({r.json()["incident_id"] for r in replies}) == 1
                assert len({r.json()["workflow_id"] for r in replies}) == 1
                assert sum(r.json()["created"] for r in replies) == 1
                incident = replies[0].json()["incident_id"]

                waiting = await wait_for("AWAITING_APPROVAL")
                proposal = waiting["proposal"]
                assert waiting["alert_count"] == 20
                assert proposal["opa_decision"] == {"allowed": True, "violations": []}
                assert proposal["draft"]["diff_payload"]["flag"] == FLAG
                assert proposal["approval_status"] == "PENDING"

                path = f"/incidents/{incident}/approve"
                choice = {"proposal_id": proposal["proposal_id"], "rationale": "e2e"}
                assert (await api.post(path, json=choice)).status_code == 401
                assert (await api.post(path, json=choice, headers=auth)).status_code == 202
                approved = await wait_for("APPROVED")
                assert approved["proposal"]["approver_id"] == "oncall"
                assert (await api.post(path, json=choice, headers=auth)).status_code == 409

                statuses = [
                    a["detail"]["status"] for a in approved["audit"] if a["event_type"] == "status"
                ]
                assert statuses == [
                    "COLLECTING_EVIDENCE",
                    "INVESTIGATING",
                    "POLICY_CHECK",
                    "AWAITING_APPROVAL",
                    "APPROVED",
                ]
    finally:
        admin.command(f"DROP DATABASE IF EXISTS {database_name(scenario.scenario_id)}")
