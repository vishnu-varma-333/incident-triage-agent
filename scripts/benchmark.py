"""Measure the numbers quoted in docs/METRICS.md. Needs `make up`. Usage: make benchmark"""

import asyncio
import json
import platform
import statistics
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import clickhouse_connect
from mcp import Client
from pydantic import JsonValue
from telemetry_server.server import build_server
from triage_snapshots import S3BlobStore, SnapshotStore, canonical_json
from triage_tools.gateway import RecordingGateway, ReplayGateway, ToolGateway
from triage_world.archetypes import Archetype
from triage_world.scenario import generate
from triage_world.seed import admin_client, database_name, load

RUNS = 100
SEED = 99
OUTPUT = Path("docs/benchmarks/latest.json")


def percentiles(samples: list[float]) -> dict[str, float]:
    cuts = statistics.quantiles(samples, n=100, method="inclusive")
    return {"p50_ms": round(cuts[49], 2), "p95_ms": round(cuts[94], 2)}


async def timed(action: Callable[[], Awaitable[object]], runs: int = RUNS) -> dict[str, float]:
    samples = []
    for _ in range(runs):
        started = time.perf_counter()
        await action()
        samples.append((time.perf_counter() - started) * 1000)
    return percentiles(samples)


async def main() -> None:
    admin = admin_client()
    now = datetime.now(UTC).replace(microsecond=0)
    window = {"start": (now - timedelta(minutes=10)).isoformat(), "end": now.isoformat()}
    investigation: list[tuple[str, dict[str, Any]]] = [
        ("telemetry.log_error_summary", dict(window)),
        ("telemetry.service_metrics", {"service": "edge-gateway", **window}),
        ("telemetry.service_metrics", {"service": "checkout-api", **window}),
        ("telemetry.find_traces", {"service": "checkout-api", "errors_only": True, **window}),
        ("telemetry.query_logs", {"severity": "ERROR", **window}),
    ]
    result: dict[str, Any] = {
        "measured_at": now.isoformat(),
        "machine": f"{platform.system()} {platform.machine()}, local Docker",
        "runs_per_latency": RUNS,
    }

    started = time.perf_counter()
    scenarios = [generate(a, SEED, now) for a in Archetype]
    result["generate_all_scenarios_s"] = round(time.perf_counter() - started, 2)
    with tempfile.TemporaryDirectory() as directory:
        started = time.perf_counter()
        for scenario in scenarios:
            load(scenario, admin, Path(directory))
        result["load_all_scenarios_s"] = round(time.perf_counter() - started, 2)
    result["spans_total"] = sum(len(s.spans) for s in scenarios)
    result["log_lines_total"] = sum(len(s.logs) for s in scenarios)

    scenario = scenarios[0]
    database = database_name(scenario.scenario_id)
    readonly = clickhouse_connect.get_client(
        host="localhost", port=8123, username="triage_ro", password="triage_ro_local",
        autogenerate_session_id=False,
    )  # fmt: skip
    s3 = boto3.client(
        "s3", endpoint_url="http://localhost:8333", aws_access_key_id="triage_local",
        aws_secret_access_key="triage_local_secret", region_name="us-east-1",
    )  # fmt: skip
    bucket = f"bench-{int(now.timestamp())}"
    s3.create_bucket(Bucket=bucket)
    store = SnapshotStore(S3BlobStore(s3, bucket))

    async with Client(build_server(readonly, database)) as client:
        tools = {}
        for name, args in investigation:
            tool = name.split(".")[1]

            async def one(t: str = tool, a: dict[str, Any] = args) -> None:
                await client.call_tool(t, a)

            tools[tool] = await timed(one)
        result["tool_latency"] = tools

        recorder = RecordingGateway({"telemetry": client}, store)

        async def run_all(gateway: ToolGateway) -> list[JsonValue]:
            return [(await gateway.call(name, args)).payload for name, args in investigation]

        payloads = await run_all(recorder)
        manifest = list(recorder.manifest)
        result["live_recorded_5_calls"] = await timed(lambda: run_all(recorder), 30)

        async def replay() -> None:
            await run_all(ReplayGateway(store, manifest))

        result["replay_5_calls"] = await timed(replay, 30)

    objects = s3.list_objects_v2(Bucket=bucket)["KeyCount"]
    result["dedupe"] = {"tool_calls_recorded": len(recorder.manifest), "objects_stored": objects}

    raw_bytes = 0
    for table in ("otel_logs", "otel_traces"):
        query = f"SELECT * FROM {database}.{table} FORMAT JSONEachRow"  # noqa: S608
        raw_bytes += len(admin.raw_query(query))
    evidence_bytes = sum(len(canonical_json(p)) for p in payloads)
    result["raw_telemetry_bytes"] = raw_bytes
    result["evidence_bundle_bytes"] = evidence_bytes
    result["evidence_reduction_pct"] = round(100 * (1 - evidence_bytes / raw_bytes), 1)

    for item in s3.list_objects_v2(Bucket=bucket).get("Contents", []):
        s3.delete_object(Bucket=bucket, Key=item["Key"])
    s3.delete_bucket(Bucket=bucket)
    for scenario in scenarios:
        admin.command(f"DROP DATABASE {database_name(scenario.scenario_id)}")

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(result, indent=2) + "\n")
    print(OUTPUT.read_text())


if __name__ == "__main__":
    asyncio.run(main())
