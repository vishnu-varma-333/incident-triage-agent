"""Git and runbook servers, exercised through the MCP client. No Docker needed."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from git_server.server import build_server as git_server
from mcp import Client
from runbook_server.server import build_server as runbook_server
from triage_world.archetypes import Archetype
from triage_world.scenario import Scenario, generate
from triage_world.topology import SERVICES

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
WEEK = {"start": (NOW - timedelta(days=7)).isoformat(), "end": NOW.isoformat()}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def write_ledger(tmp_path: Path, archetype: Archetype) -> tuple[Scenario, Path]:
    scenario = generate(archetype, 1, NOW)
    path = tmp_path / "ledger.json"
    path.write_text(scenario.ledger.model_dump_json())
    return scenario, path


async def test_every_tool_is_declared_read_only(tmp_path: Path) -> None:
    _, path = write_ledger(tmp_path, Archetype.BAD_MIGRATION)
    for server in (git_server(path), runbook_server()):
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
        assert tools
        for tool in tools:
            assert tool.annotations is not None and tool.annotations.read_only_hint
            assert tool.output_schema is not None


async def test_culprit_diff_is_reachable_from_the_deploy_ledger(tmp_path: Path) -> None:
    scenario, path = write_ledger(tmp_path, Archetype.BAD_MIGRATION)
    async with Client(git_server(path)) as client:
        deploys = (await client.call_tool("list_deploys", WEEK)).structured_content
        assert deploys is not None
        shas = [d["sha"] for d in deploys["deploys"]]
        assert scenario.truth.culprit_sha in shas
        diff = await client.call_tool("get_commit_diff", {"sha": scenario.truth.culprit_sha})
    assert diff.structured_content is not None
    assert "DROP INDEX" in diff.structured_content["diff"]


async def test_flag_change_is_not_a_deploy(tmp_path: Path) -> None:
    _, path = write_ledger(tmp_path, Archetype.BAD_FEATURE_FLAG)
    async with Client(git_server(path)) as client:
        changes = (await client.call_tool("list_flag_changes", WEEK)).structured_content
    assert changes is not None
    assert [(c["from_percent"], c["to_percent"]) for c in changes["flag_changes"]] == [
        (0, 10),
        (10, 100),
    ]


async def test_unknown_sha_is_an_error_not_an_empty_answer(tmp_path: Path) -> None:
    _, path = write_ledger(tmp_path, Archetype.BAD_MIGRATION)
    async with Client(git_server(path)) as client:
        assert (await client.call_tool("get_commit_diff", {"sha": "0" * 40})).is_error


async def test_infrastructure_has_dependencies_but_no_runbook() -> None:
    async with Client(runbook_server()) as client:
        result = await client.call_tool("get_dependencies", {"service": "psp-gateway"})
    assert result.structured_content is not None
    assert result.structured_content["called_by"] == ["payments-svc"]
    assert result.structured_content["calls"] == []


@pytest.mark.parametrize("name", ["../../etc/passwd", "orders-db", ""])
async def test_runbook_lookup_is_limited_to_known_services(name: str) -> None:
    async with Client(runbook_server()) as client:
        assert (await client.call_tool("get_runbook", {"service": name})).is_error


async def test_every_service_has_a_runbook_and_dependencies() -> None:
    async with Client(runbook_server()) as client:
        for service in SERVICES:
            assert not (await client.call_tool("get_runbook", {"service": service})).is_error
        result = await client.call_tool("get_dependencies", {"service": "checkout-api"})
    assert result.structured_content is not None
    assert result.structured_content["called_by"] == ["edge-gateway"]
