"""SCRIPTED DEMO of one incident, from signed alert to a proposal awaiting approval.

NO MODEL IS CONSULTED and nothing costs money: every "model" answer is written in advance in this
file. Everything else is real: the simulated telemetry, MCP tool calls, snapshots, claim
verification, OPA, Temporal, the Postgres ledger and the API.

Needs `make up && make migrate`. It seeds its own ClickHouse database (dropped on exit), uses its
own task queue and API port, and never reads .env.

    uv run python scripts/demo.py                  # decide in the console, then Ctrl-C
    uv run python scripts/demo.py --auto approve   # no console: decide, print, exit
"""

import argparse
import asyncio
import contextlib
import json
import os
import random
import secrets
import tempfile
import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import clickhouse_connect
import httpx
import uvicorn
from activities.investigation import InvestigationActivities, mcp_gateways
from activities.policy import PolicyActivities
from activities.records import RecordActivities
from api_server import security
from api_server.__main__ import snapshot_store
from api_server.app import create_app
from api_server.gateway import TemporalClientGateway
from api_server.settings import Settings
from git_server.server import build_server as git_server
from runbook_server.server import build_server as runbook_server
from telemetry_server.server import build_server as telemetry_server
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Worker
from triage_control.postgres import PostgresIncidentRepository
from triage_domain import TERMINAL_STATUSES, AlertEvent, IncidentStatus
from triage_reasoning.llm import ModelRequest, ModelResponse
from triage_reasoning.multi import MultiAgentInvestigator, multi_agent_settings
from triage_reasoning.run import blob_store
from triage_tools.gateway import ToolGateway
from triage_world.archetypes import FLAG, Archetype
from triage_world.scenario import generate
from triage_world.seed import admin_client, database_name, load
from workflows.incident import IncidentTriageWorkflow

MODEL_NAME = "scripted/demo-not-a-model"
NOTICE = "SCRIPTED DEMO: no model was consulted; this text was written in advance."


class ScriptedDemoModel:
    """Not a model. It knows the answer to the one scenario this script seeds."""

    def __init__(self, fired_at: datetime) -> None:
        self.start = (fired_at - timedelta(minutes=30)).isoformat()
        self.end = (fired_at + timedelta(minutes=1)).isoformat()

    def _answer(self, request: ModelRequest) -> dict[str, Any]:
        if request.schema_name == "SpecialistReport":
            # One real follow-up query (evidence E7), whichever specialist is allowed to run it.
            query = {
                "tool": "telemetry.error_rate_by_attribute",
                "service": "checkout-api",
                "attribute": f"feature_flag.{FLAG}",
                "start": self.start,
                "end": self.end,
                "trace_id": None,
                "sha": None,
                "contains": None,
                "severity": None,
                "errors_only": None,
            }
            return {
                "findings": [],
                "hypotheses": [],
                "queries": [query],
                "ready_to_conclude": True,
            }
        hypotheses = [
            {
                "label": "Feature flag rollout",
                "claim": f"The wider rollout of {FLAG} raised the error rate. {NOTICE}",
                "status": "SUPPORTED",
                "supporting": ["E4", "E7"],
                "refuting": [],
                "confidence": 0.9,
            },
            {
                "label": "Recent deploy",
                "claim": f"A code deploy caused the errors. {NOTICE}",
                "status": "REFUTED",
                "supporting": [],
                "refuting": ["E3"],
                "confidence": 0.1,
            },
        ]
        if request.schema_name == "Assessment":
            return {
                "hypotheses": hypotheses,
                "contradiction_check": NOTICE,
                "queries": [],
                "ready_to_conclude": True,
            }
        return {
            "outcome": "root_cause",
            "root_cause_service": "checkout-api",
            "culprit_sha": None,
            "culprit_flag": FLAG,
            "summary": f"{NOTICE} The rollout of {FLAG} is blamed for the errors.",
            "observed_facts": [
                {"statement": f"The flag {FLAG} was changed.", "evidence": ["E4"]},
                {"statement": "Requests were split by the flag value.", "evidence": ["E7"]},
            ],
            "ruled_out": [{"statement": "No deploy is blamed.", "evidence": ["E3"]}],
            "gaps": [NOTICE],
            "proposed_action": "disable_feature_flag",
            "rollback_plan": "Restore the previous rollout percentage.",
            "confidence": 0.9,
        }

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            content=json.dumps(self._answer(request)),
            input_tokens=0,
            cached_input_tokens=0,
            output_tokens=0,
        )


async def send_alert(url: str, secret: str, alert: AlertEvent) -> str:
    body = alert.model_dump_json().encode()
    timestamp = str(int(time.time()))
    headers = {
        security.TIMESTAMP_HEADER: timestamp,
        security.SIGNATURE_HEADER: security.sign(secret, timestamp, body),
    }
    async with httpx.AsyncClient(timeout=15) as http:
        response = await http.post(f"{url}/webhooks/alerts", content=body, headers=headers)
    response.raise_for_status()
    return str(response.json()["incident_id"])


async def wait_for(
    repository: PostgresIncidentRepository,
    incident_id: str,
    wanted: frozenset[IncidentStatus],
    worker: "asyncio.Task[None]",
    seconds: float | None,
) -> IncidentStatus:
    seen = None
    async with asyncio.timeout(seconds):
        while True:
            if worker.done():
                worker.result()
                raise RuntimeError("the worker stopped")
            detail = await asyncio.to_thread(repository.get_incident, incident_id)
            status = detail.incident.status
            if status != seen:
                print(f"status: {status}", flush=True)
                seen = status
            if status in wanted:
                return status
            await asyncio.sleep(0.5)


async def run(port: int, auto: str | None, data_dir: Path) -> int:
    dsn = os.environ.get("TRIAGE_PG_DSN", "postgresql://triage:triage_local@localhost:5433/triage")
    temporal_address = os.environ.get("TRIAGE_TEMPORAL_ADDRESS", "localhost:7233")
    queue = f"incident-triage-demo-{uuid.uuid4().hex[:8]}"
    token, secret = secrets.token_urlsafe(18), secrets.token_urlsafe(32)
    url = f"http://127.0.0.1:{port}"

    scenario = generate(
        Archetype.BAD_FEATURE_FLAG, random.SystemRandom().randrange(10**9), datetime.now(UTC)
    )
    # A fingerprint of its own, so it never coalesces with anyone else's incident.
    alert = scenario.alert.model_copy(
        update={"alert_type": f"error_rate_demo_{uuid.uuid4().hex[:8]}"}
    )
    admin = admin_client()
    database = database_name(scenario.scenario_id)
    repository = PostgresIncidentRepository(dsn)
    snapshots = snapshot_store(os.environ)
    blob_store()  # creates the bucket if this is a fresh stack

    client = await Client.connect(temporal_address, data_converter=pydantic_data_converter)
    api = uvicorn.Server(
        uvicorn.Config(
            create_app(
                Settings(webhook_secret=secret, approver_tokens={"demo-approver": token}),
                repository,
                TemporalClientGateway(temporal_address, task_queue=queue),
                snapshots=snapshots,
            ),
            host="127.0.0.1",
            port=port,
            log_level="warning",
        )
    )
    tasks: list[asyncio.Task[None]] = []
    incident_id = ""
    try:
        await asyncio.to_thread(load, scenario, admin, data_dir)
        ledger = data_dir / "scenarios" / scenario.scenario_id / "ledger.json"
        clickhouse = clickhouse_connect.get_client(
            host="localhost",
            port=8123,
            username=os.environ.get("TRIAGE_CLICKHOUSE_RO_USER", "triage_ro"),
            password=os.environ.get("TRIAGE_CLICKHOUSE_RO_PASSWORD", "triage_ro_local"),
            autogenerate_session_id=False,
        )

        def servers() -> Mapping[str, Any]:
            return {
                "telemetry": telemetry_server(clickhouse, database),
                "git": git_server(ledger),
                "runbooks": runbook_server(),
            }

        model = ScriptedDemoModel(alert.fired_at)

        def investigator(gateway: ToolGateway) -> MultiAgentInvestigator:
            return MultiAgentInvestigator(gateway, model, multi_agent_settings(MODEL_NAME))

        investigation = InvestigationActivities(
            mcp_gateways(servers, snapshots), investigator, snapshots
        )
        records = RecordActivities(repository)
        async with httpx.AsyncClient() as http:
            policy = PolicyActivities(
                os.environ.get("TRIAGE_OPA_URL", "http://localhost:8181"), http
            )
            worker = Worker(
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
            )
            tasks = [asyncio.create_task(api.serve()), asyncio.create_task(worker.run())]
            while not api.started:
                if tasks[0].done():
                    raise RuntimeError(f"the API did not start; is port {port} free?")
                await asyncio.sleep(0.05)

            print(f"\n*** {NOTICE} ***\n", flush=True)
            incident_id = await send_alert(url, secret, alert)
            print(f"incident {incident_id} on task queue {queue}", flush=True)
            status = await wait_for(
                repository,
                incident_id,
                TERMINAL_STATUSES | {IncidentStatus.AWAITING_APPROVAL},
                tasks[1],
                120,
            )
            if status is not IncidentStatus.AWAITING_APPROVAL:
                print("the run did not produce a proposal to approve")
                return 1

            if auto:
                detail = await asyncio.to_thread(repository.get_incident, incident_id)
                assert detail.proposal is not None  # noqa: S101
                async with httpx.AsyncClient(timeout=15) as caller:
                    reply = await caller.post(
                        f"{url}/incidents/{incident_id}/{auto}",
                        json={
                            "proposal_id": detail.proposal.proposal_id,
                            "rationale": "scripted demo --auto",
                        },
                        headers={"Authorization": f"Bearer {token}"},
                    )
                reply.raise_for_status()
                await wait_for(repository, incident_id, TERMINAL_STATUSES, tasks[1], 60)
                return 0

            print(
                f"\nAPI ready. In another terminal:\n    TRIAGE_API_URL={url} make ui\n"
                f"then open http://127.0.0.1:5173 and enter this one-off demo token:\n"
                f"    {token}\nCtrl-C stops the demo.\n",
                flush=True,
            )
            decided = asyncio.create_task(
                wait_for(repository, incident_id, TERMINAL_STATUSES, tasks[1], None)
            )
            # The API task ends on Ctrl-C (uvicorn handles the signal), decided or not.
            await asyncio.wait({decided, tasks[0]}, return_when=asyncio.FIRST_COMPLETED)
            if decided.done():
                decided.result()
                print("decision recorded. The API stays up for browsing; Ctrl-C to stop.")
                await tasks[0]
            else:
                decided.cancel()
            return 0
    finally:
        # A workflow left waiting on a queue nobody polls would never close: reject it instead.
        with contextlib.suppress(Exception):
            await reject_if_waiting(repository, client, incident_id, tasks)
        api.should_exit = True
        for task in tasks[1:]:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        admin.command(f"DROP DATABASE IF EXISTS {database}")


async def reject_if_waiting(
    repository: PostgresIncidentRepository,
    client: Client,
    incident_id: str,
    tasks: list["asyncio.Task[None]"],
) -> None:
    if not incident_id or len(tasks) < 2 or tasks[1].done():
        return
    detail = await asyncio.to_thread(repository.get_incident, incident_id)
    if detail.incident.status is not IncidentStatus.AWAITING_APPROVAL or not detail.proposal:
        return
    await client.get_workflow_handle(detail.incident.temporal_workflow_id).signal(
        "reject_remediation",
        {
            "proposal_id": detail.proposal.proposal_id,
            "approver_id": "demo-shutdown",
            "rationale": "the demo stopped before anyone decided",
        },
    )
    await wait_for(repository, incident_id, TERMINAL_STATUSES, tasks[1], 10)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--port", type=int, default=8010, help="API port (default 8010)")
    parser.add_argument("--auto", choices=["approve", "reject"], help="decide without the console")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="triage-demo-") as data_dir:
        try:
            return asyncio.run(run(args.port, args.auto, Path(data_dir)))
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
