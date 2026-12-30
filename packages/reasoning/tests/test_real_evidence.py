"""Verifier against evidence from the real servers (`make up`), with no model."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import clickhouse_connect
import pytest
from git_server.server import build_server as git_server
from mcp import Client
from runbook_server.server import build_server as runbook_server
from telemetry_server.server import build_server as telemetry_server
from triage_reasoning.collect import collect_initial_evidence
from triage_reasoning.schemas import Conclusion
from triage_reasoning.verifier import verify
from triage_snapshots import InMemoryBlobStore, SnapshotStore
from triage_tools.gateway import RecordingGateway
from triage_world.archetypes import Archetype
from triage_world.scenario import Scenario, generate
from triage_world.seed import admin_client, database_name, load

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def seeded(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Scenario, Path]]:
    admin = admin_client()
    data: Path = tmp_path_factory.mktemp("data")
    scenario = generate(Archetype.BAD_MIGRATION, 11, datetime.now(UTC))
    load(scenario, admin, data)
    yield scenario, data / "scenarios" / scenario.scenario_id / "ledger.json"
    admin.command(f"DROP DATABASE IF EXISTS {database_name(scenario.scenario_id)}")


async def test_the_true_answer_verifies_and_a_fake_does_not(
    seeded: tuple[Scenario, Path],
) -> None:
    scenario, ledger = seeded
    readonly = clickhouse_connect.get_client(
        host="localhost",
        port=8123,
        username="triage_ro",
        password="triage_ro_local",
        autogenerate_session_id=False,
    )
    async with (
        Client(telemetry_server(readonly, database_name(scenario.scenario_id))) as telemetry,
        Client(git_server(ledger)) as git,
        Client(runbook_server()) as runbooks,
    ):
        gateway = RecordingGateway(
            {"telemetry": telemetry, "git": git, "runbooks": runbooks},
            SnapshotStore(InMemoryBlobStore()),
        )
        book = await collect_initial_evidence(gateway, scenario.alert)

    deploys = next(item for item in book.items if item.tool == "git.list_deploys")
    sha = scenario.truth.culprit_sha
    assert sha is not None
    truth = Conclusion(
        outcome="root_cause",
        root_cause_service="checkout-api",
        culprit_sha=sha,
        culprit_flag=None,
        summary=f"Commit {sha[:10]} on checkout-api preceded timeouts to orders-db.",
        observed_facts=[{"statement": f"{sha} was deployed.", "evidence": [deploys.alias]}],
        ruled_out=[],
        gaps=[],
        proposed_action="revert_commit",
        rollback_plan="Recreate the index with a forward migration.",
        confidence=0.9,
    )
    report = verify(truth, book, "checkout-api")
    assert report.ok, report.violations

    fake = truth.model_copy(update={"culprit_sha": "0" * 39 + "a"})
    assert not verify(fake, book, "checkout-api").ok
