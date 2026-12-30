"""Run the triage worker.

uv run --env-file .env python -m activities.main
"""

import asyncio
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import clickhouse_connect
import httpx
from git_server.server import build_server as git_server
from runbook_server.server import build_server as runbook_server
from telemetry_server.server import build_server as telemetry_server
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker
from triage_control.contracts import TASK_QUEUE
from triage_control.postgres import PostgresIncidentRepository
from triage_reasoning.multi import MultiAgentInvestigator, multi_agent_settings
from triage_reasoning.run import blob_store
from triage_snapshots import SnapshotStore
from triage_tools.gateway import ToolGateway
from workflows.incident import IncidentTriageWorkflow

from activities.investigation import InvestigationActivities, mcp_gateways
from activities.models import STUB_MODEL_NAME, STUB_NOTICE, build_model
from activities.policy import PolicyActivities
from activities.records import RecordActivities

logger = logging.getLogger("triage.worker")


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"{name} is not set")
    return value


async def serve() -> None:
    scenario = _required("TRIAGE_SCENARIO")
    if not re.fullmatch(r"[0-9a-zA-Z_]+", scenario):
        raise SystemExit("TRIAGE_SCENARIO must be a scenario ID")
    ledger = Path(os.environ.get("TRIAGE_DATA_DIR", "data")) / "scenarios" / scenario
    ledger /= "ledger.json"
    if not ledger.is_file():
        raise SystemExit(f"no git ledger at {ledger}")

    mode = os.environ.get("TRIAGE_MODEL_MODE", "live")
    model_name = os.environ.get("TRIAGE_MODEL", "openai/gpt-6-luna")
    if mode == "stub":
        model_name = STUB_MODEL_NAME
        logger.warning("%s Every incident will need a human.", STUB_NOTICE)
    elif mode == "live":
        if model_name.startswith("openai/") and not os.environ.get("OPENAI_API_KEY"):
            raise SystemExit("OPENAI_API_KEY is not set (or use TRIAGE_MODEL_MODE=replay or stub)")
        logger.warning("live model %s: investigations cost money", model_name)

    blobs = blob_store()
    snapshots = SnapshotStore(blobs)
    model = build_model(mode, blobs)
    url = urlsplit(os.environ.get("TRIAGE_CLICKHOUSE_URL", "http://localhost:8123"))
    clickhouse = clickhouse_connect.get_client(
        host=url.hostname or "localhost",
        port=url.port or 8123,
        secure=url.scheme == "https",
        username=os.environ.get("TRIAGE_CLICKHOUSE_RO_USER", "triage_ro"),
        password=os.environ.get("TRIAGE_CLICKHOUSE_RO_PASSWORD", "triage_ro_local"),
        autogenerate_session_id=False,
    )

    def servers() -> Mapping[str, Any]:
        return {
            "telemetry": telemetry_server(clickhouse, f"scn_{scenario}"),
            "git": git_server(ledger),
            "runbooks": runbook_server(),
        }

    def investigator(gateway: ToolGateway) -> MultiAgentInvestigator:
        return MultiAgentInvestigator(gateway, model, multi_agent_settings(model_name))

    repository = PostgresIncidentRepository(_required("TRIAGE_PG_DSN"))
    client = await Client.connect(
        os.environ.get("TRIAGE_TEMPORAL_ADDRESS", "localhost:7233"),
        data_converter=pydantic_data_converter,
    )
    async with httpx.AsyncClient() as http:
        investigation = InvestigationActivities(
            mcp_gateways(servers, snapshots), investigator, snapshots
        )
        records = RecordActivities(repository)
        policy = PolicyActivities(os.environ.get("TRIAGE_OPA_URL", "http://localhost:8181"), http)
        worker = Worker(
            client,
            task_queue=TASK_QUEUE,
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
        )
        logger.info(
            "worker on task queue %s, scenario %s, model mode %s", TASK_QUEUE, scenario, mode
        )
        await worker.run()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(serve())


if __name__ == "__main__":
    main()
