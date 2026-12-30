"""Load scenarios: telemetry into ClickHouse, ledger and answer key onto disk."""

import argparse
import os
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import clickhouse_connect
from clickhouse_connect.driver.client import Client

from triage_world.archetypes import Archetype
from triage_world.scenario import Scenario, generate

LOG_COLUMNS = (
    "timestamp", "service_name", "severity_text", "trace_id", "span_id", "deploy_sha", "body",
    "attributes",
)  # fmt: skip
SPAN_COLUMNS = (
    "timestamp", "trace_id", "span_id", "parent_span_id", "service_name", "span_name",
    "duration_ns", "status_code", "deploy_sha", "attributes",
)  # fmt: skip


def database_name(scenario_id: str) -> str:
    return f"scn_{scenario_id}"


def admin_client() -> Client:
    url = urlparse(os.environ.get("TRIAGE_CLICKHOUSE_URL", "http://localhost:8123"))
    return clickhouse_connect.get_client(
        host=url.hostname or "localhost",
        port=url.port or 8123,
        username=os.environ.get("TRIAGE_CLICKHOUSE_USER", "triage"),
        password=os.environ.get("TRIAGE_CLICKHOUSE_PASSWORD", "triage_local"),
    )


def load(scenario: Scenario, client: Client, data_dir: Path) -> str:
    """Idempotent: reseeding replaces the scenario's database."""
    database = database_name(scenario.scenario_id)
    client.command(f"DROP DATABASE IF EXISTS {database}")
    client.command(f"CREATE DATABASE {database}")
    for table, columns, rows in (
        ("otel_logs", LOG_COLUMNS, scenario.logs),
        ("otel_traces", SPAN_COLUMNS, scenario.spans),
    ):
        client.command(f"CREATE TABLE {database}.{table} AS triage.{table}")
        client.insert(f"{database}.{table}", rows, column_names=columns)

    public = data_dir / "scenarios" / scenario.scenario_id
    public.mkdir(parents=True, exist_ok=True)
    (public / "ledger.json").write_text(scenario.ledger.model_dump_json(indent=2))
    (public / "alert.json").write_text(scenario.alert.model_dump_json(indent=2))
    truth = data_dir / "ground_truth"
    truth.mkdir(parents=True, exist_ok=True)
    (truth / f"{scenario.scenario_id}.json").write_text(scenario.truth.model_dump_json(indent=2))
    return database


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archetype", choices=[*Archetype, "all"], default="all")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    client = admin_client()
    chosen = list(Archetype) if args.archetype == "all" else [Archetype(args.archetype)]
    for archetype in chosen:
        scenario = generate(archetype, args.seed, datetime.now(UTC))
        database = load(scenario, client, args.data_dir)
        print(
            f"{archetype:20} {scenario.scenario_id} db={database} "
            f"spans={len(scenario.spans)} logs={len(scenario.logs)}"
        )


if __name__ == "__main__":
    main()
