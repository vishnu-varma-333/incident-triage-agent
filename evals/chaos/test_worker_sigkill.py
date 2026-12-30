"""Proof point 2: SIGKILL the worker mid-run, restart it, and nothing is duplicated.

The worker is a separate OS process (chaos_worker.py). Each case stops it at one exact point,
kills it with signal 9, starts a new one and drives the incident to APPROVED. Recovery waits for
Temporal's real activity timeouts, so the whole module takes several minutes.

Run against `make up && make migrate`. Ledger rows stay (audit_log is append-only).
"""

import asyncio
import json
import os
import random
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import psycopg
import pytest
from temporalio.api.enums.v1 import EventType
from temporalio.client import Client, WorkflowExecutionStatus
from triage_reasoning.run import blob_store
from triage_world.archetypes import Archetype
from triage_world.scenario import Scenario, generate
from triage_world.seed import admin_client, database_name, load

from chaos.chaos_worker import PG_DSN, TEMPORAL
from chaos.harness import AUTH, serving_api, signed_request, unique_alert

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

WORKER = Path(__file__).with_name("chaos_worker.py")
MODEL_CALLS = 5  # three specialists, the critic and the lead
# Longer than the slowest recovery: collection has no heartbeat and waits its 2 minute timeout.
RECOVERY_SECONDS = 240


@dataclass(frozen=True)
class KillPoint:
    hold: str | None
    """Where the first worker stops. None: kill once the incident awaits approval."""
    retried: str | None
    """The activity Temporal must have had to run a second time."""
    approve_while_down: bool = False


KILL_POINTS = {
    "collecting-evidence": KillPoint("collect", "collect_initial_evidence"),
    "reasoning-at-critic": KillPoint("model:Assessment", "run_reasoning_graph"),
    "reasoning-at-lead": KillPoint("model:Conclusion", "run_reasoning_graph"),
    "investigation-committed": KillPoint("after_investigation", "record_investigation"),
    "before-proposal-commit": KillPoint("before_proposal", "record_proposal"),
    "after-proposal-commit": KillPoint("after_proposal", "record_proposal"),
    "after-awaiting-commit": KillPoint("after_awaiting_status", "record_status"),
    "awaiting-approval": KillPoint(None, None),
    "approved-while-down": KillPoint(None, None, approve_while_down=True),
    "after-decision-commit": KillPoint("after_decision", "record_proposal"),
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Scenario, Path]]:
    """A private scenario database, so dropping it cannot affect anyone else."""
    data = tmp_path_factory.mktemp("chaos")
    seed = random.SystemRandom().randrange(10**6, 10**9)
    scenario = generate(Archetype.BAD_FEATURE_FLAG, seed, datetime.now(UTC))
    admin = admin_client()
    try:
        load(scenario, admin, data)
        yield scenario, data / "scenarios" / scenario.scenario_id / "ledger.json"
    finally:
        admin.command(f"DROP DATABASE IF EXISTS {database_name(scenario.scenario_id)}")


class Workers:
    """Starts worker processes and kills only those, by their own PID."""

    def __init__(self, env: dict[str, str], directory: Path) -> None:
        self.env = env
        self.directory = directory
        self.processes: list[subprocess.Popen[bytes]] = []

    def start(self, hold: str | None = None) -> subprocess.Popen[bytes]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("CHAOS_")} | self.env
        if hold:
            env |= {"CHAOS_HOLD": hold, "CHAOS_MARKER": str(self.directory / "held")}
        log = self.directory / f"worker{len(self.processes)}.log"
        with log.open("wb") as output:
            process = subprocess.Popen(  # noqa: S603
                [sys.executable, str(WORKER)], env=env, stdout=output, stderr=subprocess.STDOUT
            )
        self.processes.append(process)
        return process

    def logs(self) -> str:
        return "\n".join(p.read_text()[-3000:] for p in sorted(self.directory.glob("worker*.log")))

    def kill(self, process: subprocess.Popen[bytes]) -> None:
        assert process.poll() is None, f"worker died on its own:\n{self.logs()}"
        os.kill(process.pid, signal.SIGKILL)
        assert process.wait(10) == -signal.SIGKILL

    def stop_all(self) -> None:
        for process in self.processes:
            if process.poll() is None:
                process.kill()
                process.wait(10)


def rows(sql: str, incident: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(PG_DSN) as connection:
        return connection.execute(sql.encode(), (incident,)).fetchall()


@pytest.mark.parametrize("name", KILL_POINTS)
async def test_sigkill_and_restart(
    name: str, seeded: tuple[Scenario, Path], tmp_path: Path
) -> None:
    point = KILL_POINTS[name]
    scenario, ledger = seeded
    queue = f"chaos-kill-{uuid4()}"
    model_log = tmp_path / "model.jsonl"
    workers = Workers(
        {
            "CHAOS_QUEUE": queue,
            "CHAOS_LEDGER": str(ledger),
            "CHAOS_DATABASE": database_name(scenario.scenario_id),
            "CHAOS_MODEL_NAME": f"scripted/{queue}",
            "CHAOS_MODEL_LOG": str(model_log),
        },
        tmp_path,
    )
    temporal = await Client.connect(TEMPORAL)
    workflow_id = ""
    try:
        with serving_api(queue) as url:
            async with httpx.AsyncClient(base_url=url, timeout=15) as api:
                first = workers.start(point.hold)
                body, headers = signed_request(unique_alert(scenario.alert))
                reply = await api.post("/webhooks/alerts", content=body, headers=headers)
                assert reply.status_code == 202, reply.text
                incident = reply.json()["incident_id"]
                workflow_id = reply.json()["workflow_id"]

                async def detail() -> dict[str, Any]:
                    found: dict[str, Any] = (
                        await api.get(f"/incidents/{incident}", headers=AUTH)
                    ).json()
                    return found

                async def wait_for(status: str, worker: subprocess.Popen[bytes]) -> dict[str, Any]:
                    deadline = time.monotonic() + RECOVERY_SECONDS
                    while (found := await detail())["incident"]["status"] != status:
                        assert worker.poll() is None, workers.logs()
                        assert time.monotonic() < deadline, (found["audit"], workers.logs())
                        await asyncio.sleep(0.5)
                    return found

                async def wait_until_held() -> None:
                    deadline = time.monotonic() + 90
                    while not (tmp_path / "held").exists():
                        assert first.poll() is None, workers.logs()
                        assert time.monotonic() < deadline, workers.logs()
                        await asyncio.sleep(0.1)

                async def approve() -> None:
                    proposal = (await detail())["proposal"]["proposal_id"]
                    sent = await api.post(
                        f"/incidents/{incident}/approve",
                        json={"proposal_id": proposal, "rationale": "chaos"},
                        headers=AUTH,
                    )
                    assert sent.status_code == 202, sent.text

                if point.hold == "after_decision":
                    await wait_for("AWAITING_APPROVAL", first)
                    await approve()
                    await wait_until_held()
                elif point.hold:
                    await wait_until_held()
                else:
                    await wait_for("AWAITING_APPROVAL", first)
                    await asyncio.sleep(1)  # let the workflow settle on its timer
                workers.kill(first)
                if point.approve_while_down:
                    await approve()

                second = workers.start()
                if point.hold != "after_decision" and not point.approve_while_down:
                    await wait_for("AWAITING_APPROVAL", second)
                    await approve()
                final = await wait_for("APPROVED", second)
                handle = temporal.get_workflow_handle(workflow_id)
                await asyncio.wait_for(handle.result(), RECOVERY_SECONDS)

        # The workflow finished once, and the kill really did force the expected retry.
        assert (await handle.describe()).status == WorkflowExecutionStatus.COMPLETED
        scheduled: dict[int, str] = {}
        retried: set[str] = set()
        for event in (await handle.fetch_history()).events:
            if event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED:
                attributes = event.activity_task_scheduled_event_attributes
                scheduled[event.event_id] = attributes.activity_type.name
            elif event.event_type == EventType.EVENT_TYPE_ACTIVITY_TASK_STARTED:
                started = event.activity_task_started_event_attributes
                if started.attempt > 1:
                    retried.add(scheduled[started.scheduled_event_id])
        assert retried == ({point.retried} if point.retried else set())

        statuses = [a["detail"]["status"] for a in final["audit"] if a["event_type"] == "status"]
        assert statuses == [
            "COLLECTING_EVIDENCE",
            "INVESTIGATING",
            "POLICY_CHECK",
            "AWAITING_APPROVAL",
            "APPROVED",
        ]
        decisions = [
            a["detail"]["approval_status"] for a in final["audit"] if a["event_type"] == "proposal"
        ]
        assert decisions == ["PENDING", "APPROVED"]
        assert rows(
            "SELECT proposal_id::text, approval_status FROM remediation_proposals "
            "WHERE incident_id = %s",
            incident,
        ) == [(final["proposal"]["proposal_id"], "APPROVED")]

        snapshots = rows(
            "SELECT snapshot_id, tool_name, args_hash FROM evidence_snapshots "
            "WHERE incident_id = %s",
            incident,
        )
        manifest = [ref["snapshot_id"] for ref in final["investigation"]["result"]["manifest"]]
        assert sorted(row[0] for row in snapshots) == sorted(manifest)
        # One row per question asked: a retry that got a different answer would show up here.
        assert len({(tool, args) for _, tool, args in snapshots}) == len(snapshots) == len(manifest)

        calls = [json.loads(line) for line in model_log.read_text().splitlines()]
        starts = Counter(c["key"] for c in calls if c["event"] == "start")
        done = Counter(c["key"] for c in calls if c["event"] == "done")
        assert len(starts) == MODEL_CALLS
        assert done == Counter(dict.fromkeys(starts, 1))  # every answer was paid for only once
        # Only the request in flight at the kill, never answered, was sent again.
        in_flight = {
            c["key"]
            for c in calls
            if c["pid"] == first.pid
            and not any(
                d["event"] == "done" and d["pid"] == first.pid and d["key"] == c["key"]
                for d in calls
            )
        }
        assert len(in_flight) == (1 if (point.hold or "").startswith("model:") else 0)
        assert {key for key, count in starts.items() if count > 1} == in_flight
    finally:
        workers.stop_all()
        if workflow_id:
            handle = temporal.get_workflow_handle(workflow_id)
            if (await handle.describe()).status == WorkflowExecutionStatus.RUNNING:
                await handle.terminate("chaos test finished")
        _delete_cached_responses(model_log)


def _delete_cached_responses(model_log: Path) -> None:
    """The cached answers are keyed by this test's unique model name, so only it uses them."""
    if not model_log.exists():
        return
    blobs = blob_store()
    for key in {json.loads(line)["key"] for line in model_log.read_text().splitlines()}:
        blobs.client.delete_object(Bucket=blobs.bucket, Key=f"llm/{key}.json")
