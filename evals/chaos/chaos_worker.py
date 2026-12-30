"""Launcher for a real triage worker that a test can SIGKILL at a chosen point.

Same activities, repository, S3 store, OPA and Temporal as production. Only the model is scripted.
CHAOS_HOLD names one point where this process stops forever, after writing CHAOS_MARKER, so the
kill lands exactly there instead of depending on timing.
"""

import asyncio
import json
import os
import threading
from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

import clickhouse_connect
import httpx
from activities.investigation import InvestigationActivities, mcp_gateways
from activities.policy import PolicyActivities
from activities.records import RecordActivities
from git_server.server import build_server as git_server
from pydantic import JsonValue
from runbook_server.server import build_server as runbook_server
from telemetry_server.server import build_server as telemetry_server
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker
from triage_control.contracts import InvestigationRecord, ProposalRecord, StatusRecord
from triage_control.postgres import PostgresIncidentRepository
from triage_domain import IncidentStatus
from triage_reasoning.llm import CachingClient, ModelRequest, ModelResponse
from triage_reasoning.multi import MultiAgentInvestigator, multi_agent_settings
from triage_reasoning.run import blob_store
from triage_snapshots import SnapshotStore
from triage_tools.gateway import ToolGateway, ToolResult
from workflows.incident import IncidentTriageWorkflow

PG_DSN = os.environ.get("TRIAGE_PG_DSN", "postgresql://triage:triage_local@localhost:5433/triage")
TEMPORAL = os.environ.get("TRIAGE_TEMPORAL_ADDRESS", "localhost:7233")
OPA_URL = os.environ.get("TRIAGE_OPA_URL", "http://localhost:8181")
FLAG = "fast_checkout_v2"
MODEL_SECONDS = 0.3


def _held(point: str) -> bool:
    """True, once the marker is written, if this is where the process must stop."""
    if os.environ.get("CHAOS_HOLD") != point:
        return False
    Path(os.environ["CHAOS_MARKER"]).write_text(point)
    return True


def _hold_thread(point: str) -> None:
    if _held(point):
        threading.Event().wait()


async def _hold_task(point: str) -> None:
    if _held(point):
        await asyncio.Event().wait()


def _answer(schema_name: str) -> dict[str, Any]:
    if schema_name == "SpecialistReport":
        return {"findings": [], "hypotheses": [], "queries": [], "ready_to_conclude": True}
    if schema_name == "Assessment":
        return {
            "hypotheses": [],
            "contradiction_check": "checked",
            "queries": [],
            "ready_to_conclude": True,
        }
    return {
        "outcome": "root_cause",
        "root_cause_service": "checkout-api",
        "culprit_sha": None,
        "culprit_flag": FLAG,
        "summary": f"The rollout of {FLAG} preceded the errors.",
        "observed_facts": [{"statement": f"{FLAG} was changed.", "evidence": ["E4"]}],
        "ruled_out": [],
        "gaps": [],
        "proposed_action": "disable_feature_flag",
        "rollback_plan": "Restore the previous rollout percentage.",
        "confidence": 0.9,
    }


class LoggedModel:
    """Slow scripted model. Each call that would have been paid for is logged across processes."""

    def __init__(self, log: Path) -> None:
        self.log = log

    def _write(self, event: str, request: ModelRequest) -> None:
        line = {"event": event, "key": request.key(), "schema": request.schema_name}
        with self.log.open("a") as handle:  # one short append: atomic enough, survives SIGKILL
            handle.write(json.dumps(line | {"pid": os.getpid()}) + "\n")

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self._write("start", request)
        await _hold_task(f"model:{request.schema_name}")
        await asyncio.sleep(MODEL_SECONDS)
        response = ModelResponse(
            content=json.dumps(_answer(request.schema_name)),
            input_tokens=100,
            cached_input_tokens=0,
            output_tokens=10,
        )
        self._write("done", request)
        return response


class _HoldingGateway:
    def __init__(self, inner: ToolGateway) -> None:
        self.inner = inner
        self.calls = 0

    async def call(self, tool_name: str, args: dict[str, JsonValue]) -> ToolResult:
        result = await self.inner.call(tool_name, args)
        self.calls += 1
        if self.calls == 3:  # some snapshots are in S3, the activity has not returned
            await _hold_task("collect")
        return result


class _HoldingRepository(PostgresIncidentRepository):
    """Stops just before or just after a commit, with the activity still unacknowledged."""

    def record_status(self, record: StatusRecord) -> None:
        super().record_status(record)
        if record.status is IncidentStatus.AWAITING_APPROVAL:
            _hold_thread("after_awaiting_status")

    def record_investigation(self, record: InvestigationRecord) -> None:
        super().record_investigation(record)
        _hold_thread("after_investigation")

    def record_proposal(self, record: ProposalRecord) -> None:
        if record.approval_status == "PENDING":
            _hold_thread("before_proposal")
        super().record_proposal(record)
        _hold_thread("after_proposal" if record.approval_status == "PENDING" else "after_decision")


async def serve() -> None:
    queue = os.environ["CHAOS_QUEUE"]
    ledger = Path(os.environ["CHAOS_LEDGER"])
    database = os.environ["CHAOS_DATABASE"]
    model_name = os.environ["CHAOS_MODEL_NAME"]  # unique per test, so is every cache key
    blobs = blob_store()
    snapshots = SnapshotStore(blobs)
    model = CachingClient(blobs, LoggedModel(Path(os.environ["CHAOS_MODEL_LOG"])))
    clickhouse = clickhouse_connect.get_client(
        host="localhost",
        port=8123,
        username="triage_ro",
        password=os.environ.get("TRIAGE_CLICKHOUSE_RO_PASSWORD", "triage_ro_local"),
        autogenerate_session_id=False,
    )

    def servers() -> Mapping[str, Any]:
        return {
            "telemetry": telemetry_server(clickhouse, database),
            "git": git_server(ledger),
            "runbooks": runbook_server(),
        }

    real_gateways = mcp_gateways(servers, snapshots)

    @asynccontextmanager
    async def open_gateway() -> AsyncIterator[ToolGateway]:
        async with real_gateways() as gateway:
            yield _HoldingGateway(gateway)

    def gateways() -> AbstractAsyncContextManager[ToolGateway]:
        return open_gateway()

    def investigator(gateway: ToolGateway) -> MultiAgentInvestigator:
        return MultiAgentInvestigator(gateway, model, multi_agent_settings(model_name))

    investigation = InvestigationActivities(gateways, investigator, snapshots)
    records = RecordActivities(_HoldingRepository(PG_DSN))
    client = await Client.connect(TEMPORAL, data_converter=pydantic_data_converter)
    async with httpx.AsyncClient() as http:
        policy = PolicyActivities(OPA_URL, http)
        await Worker(
            client,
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
            max_concurrent_activities=8,
        ).run()


if __name__ == "__main__":
    asyncio.run(serve())
