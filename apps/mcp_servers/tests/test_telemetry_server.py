"""Telemetry server against a real ClickHouse (`make up`)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import clickhouse_connect
import pytest
from clickhouse_connect.driver.client import Client as ClickHouse
from clickhouse_connect.driver.exceptions import DatabaseError
from mcp import Client
from telemetry_server.server import build_server
from triage_snapshots import InMemoryBlobStore, SnapshotStore
from triage_tools.gateway import RecordingGateway, ReplayGateway
from triage_world.archetypes import FLAG, Archetype
from triage_world.scenario import Scenario, generate
from triage_world.seed import admin_client, database_name, load

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

SEED = 7  # not the CLI default, so tests never overwrite hand-seeded scenarios
NOW = datetime.now(UTC).replace(microsecond=0)
# Ten minutes before the alert covers every fault's onset.
RECENT = {"start": (NOW - timedelta(minutes=10)).isoformat(), "end": NOW.isoformat()}
EARLIER = {
    "start": (NOW - timedelta(minutes=35)).isoformat(),
    "end": (NOW - timedelta(minutes=20)).isoformat(),
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def scenarios(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[Archetype, Scenario]]:
    admin = admin_client()
    data: Path = tmp_path_factory.mktemp("data")
    built = {a: generate(a, SEED, NOW) for a in Archetype}
    for scenario in built.values():
        load(scenario, admin, data)
    yield built
    for scenario in built.values():
        admin.command(f"DROP DATABASE IF EXISTS {database_name(scenario.scenario_id)}")


@pytest.fixture(scope="module")
def readonly() -> ClickHouse:
    return clickhouse_connect.get_client(
        host="localhost",
        port=8123,
        username="triage_ro",
        password="triage_ro_local",
        autogenerate_session_id=False,
    )


async def call(
    readonly: ClickHouse, scenario: Scenario, tool: str, args: dict[str, Any]
) -> dict[str, Any]:
    server = build_server(readonly, database_name(scenario.scenario_id))
    async with Client(server) as client:
        result = await client.call_tool(tool, args)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return dict(result.structured_content)


async def error_rate(
    readonly: ClickHouse, scenario: Scenario, service: str, window: dict[str, str]
) -> float:
    args = {"service": service, **window, "step_seconds": 3600}
    points = (await call(readonly, scenario, "service_metrics", args))["points"]
    return float(sum(p["errors"] for p in points)) / sum(p["requests"] for p in points)


@pytest.mark.parametrize(
    ("archetype", "service"),
    [
        (Archetype.BAD_MIGRATION, "checkout-api"),
        (Archetype.POOL_EXHAUSTION, "inventory-svc"),
        (Archetype.DEPENDENCY_TIMEOUT, "payments-svc"),
        (Archetype.BAD_FEATURE_FLAG, "checkout-api"),
    ],
)
async def test_fault_is_visible_in_metrics(
    scenarios: dict[Archetype, Scenario],
    readonly: ClickHouse,
    archetype: Archetype,
    service: str,
) -> None:
    before = await error_rate(readonly, scenarios[archetype], service, EARLIER)
    during = await error_rate(readonly, scenarios[archetype], service, RECENT)
    assert during > before + 0.1


async def test_benign_spike_has_recovered(
    scenarios: dict[Archetype, Scenario], readonly: ClickHouse
) -> None:
    last = {"start": (NOW - timedelta(minutes=3)).isoformat(), "end": NOW.isoformat()}
    scenario = scenarios[Archetype.BENIGN_SPIKE]
    assert await error_rate(readonly, scenario, "catalog-api", last) == 0
    assert await error_rate(readonly, scenario, "catalog-api", RECENT) > 0


async def test_flag_errors_hit_only_flagged_requests(
    scenarios: dict[Archetype, Scenario], readonly: ClickHouse
) -> None:
    scenario = scenarios[Archetype.BAD_FEATURE_FLAG]
    args = {"service": "checkout-api", **RECENT, "errors_only": True, "limit": 20}
    for found in (await call(readonly, scenario, "find_traces", args))["traces"]:
        trace = await call(readonly, scenario, "get_trace", {"trace_id": found["trace_id"]})
        spans = [s for s in trace["spans"] if s["service_name"] == "checkout-api"]
        assert spans[0]["attributes"][f"feature_flag.{FLAG}"] == "true"


async def test_error_rate_can_be_compared_across_flag_values(
    scenarios: dict[Archetype, Scenario], readonly: ClickHouse
) -> None:
    args = {"service": "checkout-api", "attribute": f"feature_flag.{FLAG}", **EARLIER}
    scenario = scenarios[Archetype.BAD_FEATURE_FLAG]
    result = await call(readonly, scenario, "error_rate_by_attribute", args)
    rates = {g["value"]: g["error_rate"] for g in result["groups"]}
    assert rates["false"] == 0 and rates["true"] > 0.1
    hostile = args | {"attribute": "x'] ; DROP TABLE otel_traces; --"}
    safe = await call(readonly, scenario, "error_rate_by_attribute", hostile)
    assert [g["value"] for g in safe["groups"]] == [""]


async def test_trace_leads_from_gateway_to_the_slow_provider(
    scenarios: dict[Archetype, Scenario], readonly: ClickHouse
) -> None:
    scenario = scenarios[Archetype.DEPENDENCY_TIMEOUT]
    args = {"service": "edge-gateway", **RECENT, "errors_only": True, "limit": 1}
    worst = (await call(readonly, scenario, "find_traces", args))["traces"][0]
    spans = (await call(readonly, scenario, "get_trace", {"trace_id": worst["trace_id"]}))["spans"]
    psp = [s for s in spans if s["service_name"] == "psp-gateway"]
    assert max(s["duration_ms"] for s in psp) > 1500
    ids = {s["span_id"] for s in spans}
    assert all(s["parent_span_id"] in ids for s in spans if s["parent_span_id"])


async def test_truncation_is_reported(
    scenarios: dict[Archetype, Scenario], readonly: ClickHouse
) -> None:
    result = await call(
        readonly, scenarios[Archetype.BAD_MIGRATION], "query_logs", {**RECENT, "limit": 3}
    )
    assert len(result["lines"]) == 3 and result["truncated"] is True
    assert len(result["lines"][0]["timestamp"]) == len("2026-01-01T00:00:00.000000000Z")


async def test_hostile_argument_is_only_data(
    scenarios: dict[Archetype, Scenario], readonly: ClickHouse
) -> None:
    scenario = scenarios[Archetype.BAD_MIGRATION]
    hostile = "'; DROP TABLE otel_logs; --"
    result = await call(
        readonly, scenario, "query_logs", {**RECENT, "service": hostile, "contains": hostile}
    )
    assert result["lines"] == []
    assert (await call(readonly, scenario, "query_logs", {**RECENT, "limit": 1}))["lines"]


@pytest.mark.parametrize(
    "args",
    [
        {"start": NOW.isoformat(), "end": (NOW - timedelta(minutes=1)).isoformat()},
        {"start": (NOW - timedelta(days=2)).isoformat(), "end": NOW.isoformat()},
        {**RECENT, "limit": 10_000},
    ],
)
async def test_unbounded_queries_are_rejected(readonly: ClickHouse, args: dict[str, Any]) -> None:
    async with Client(build_server(readonly, "scn_none")) as client:
        assert (await client.call_tool("query_logs", args)).is_error


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO {db}.otel_logs (body) VALUES ('x')",
        "DROP TABLE {db}.otel_logs",
        "TRUNCATE TABLE {db}.otel_logs",
        "SELECT * FROM triage.otel_logs",
    ],
)
def test_database_user_can_only_read_scenarios(
    scenarios: dict[Archetype, Scenario], readonly: ClickHouse, statement: str
) -> None:
    database = database_name(scenarios[Archetype.BAD_MIGRATION].scenario_id)
    with pytest.raises(DatabaseError):
        readonly.command(statement.format(db=database))


async def test_recorded_calls_replay_offline_with_the_same_hashes(
    scenarios: dict[Archetype, Scenario], readonly: ClickHouse
) -> None:
    scenario = scenarios[Archetype.POOL_EXHAUSTION]
    store = SnapshotStore(InMemoryBlobStore())
    calls: list[tuple[str, dict[str, Any]]] = [
        ("telemetry.log_error_summary", dict(RECENT)),
        ("telemetry.service_metrics", {"service": "inventory-svc", **RECENT}),
        ("telemetry.query_logs", {**RECENT, "contains": "pool stats"}),
    ]
    server = build_server(readonly, database_name(scenario.scenario_id))
    async with Client(server) as client:
        recorder = RecordingGateway({"telemetry": client}, store)
        first = [await recorder.call(*c) for c in calls]
        again = [await recorder.call(*c) for c in calls]
    assert [r.ref.snapshot_id for r in first] == [r.ref.snapshot_id for r in again]

    replay = ReplayGateway(store, recorder.manifest)
    replayed = [await replay.call(*c) for c in calls]
    assert [(r.payload, r.ref) for r in replayed] == [(r.payload, r.ref) for r in first]
