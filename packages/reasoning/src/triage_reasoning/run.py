"""Investigate seeded scenarios with a live model.

uv run --env-file .env python -m triage_reasoning.run --scenario <id>
"""

import argparse
import asyncio
import os
from pathlib import Path

import boto3
import clickhouse_connect
from botocore.exceptions import ClientError
from git_server.server import build_server as git_server
from mcp import Client
from runbook_server.server import build_server as runbook_server
from telemetry_server.server import build_server as telemetry_server
from triage_domain import AlertEvent
from triage_snapshots import S3BlobStore, SnapshotStore
from triage_tools.gateway import RecordingGateway

from triage_reasoning import tracing
from triage_reasoning.graph import InvestigationResult, Investigator, Settings
from triage_reasoning.llm import CachingClient, LiteLLMClient
from triage_reasoning.multi import MultiAgentInvestigator, multi_agent_settings


def blob_store() -> S3BlobStore:
    """SeaweedFS by default. TRIAGE_S3_ENDPOINT="" selects real AWS S3: the region and the
    credentials come from the runtime (the ECS task role) and the bucket must already exist."""
    endpoint = os.environ.get("TRIAGE_S3_ENDPOINT", "http://localhost:8333") or None
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ.get("TRIAGE_S3_ACCESS_KEY", "triage_local") or None,
        aws_secret_access_key=os.environ.get("TRIAGE_S3_SECRET_KEY", "triage_local_secret") or None,
        region_name="us-east-1" if endpoint else None,
    )
    bucket = os.environ.get("TRIAGE_S3_BUCKET", "triage-snapshots")
    if endpoint is None:
        return S3BlobStore(client, bucket)
    try:
        client.create_bucket(Bucket=bucket)
    except ClientError as error:
        exists = {"BucketAlreadyExists", "BucketAlreadyOwnedByYou"}
        if error.response["Error"]["Code"] not in exists:
            raise
    return S3BlobStore(client, bucket)


def settings_for(mode: str, model: str) -> Settings:
    return multi_agent_settings(model) if mode == "multi" else Settings(model=model)


async def investigate(
    scenario_id: str, data_dir: Path, settings: Settings, mode: str = "multi"
) -> InvestigationResult:
    public = data_dir / "scenarios" / scenario_id
    alert = AlertEvent.model_validate_json((public / "alert.json").read_text())
    clickhouse = clickhouse_connect.get_client(
        host="localhost",
        port=8123,
        username=os.environ.get("TRIAGE_CLICKHOUSE_RO_USER", "triage_ro"),
        password=os.environ.get("TRIAGE_CLICKHOUSE_RO_PASSWORD", "triage_ro_local"),
        autogenerate_session_id=False,
    )
    blobs = blob_store()
    model = CachingClient(blobs, LiteLLMClient())
    async with (
        Client(telemetry_server(clickhouse, f"scn_{scenario_id}")) as telemetry,
        Client(git_server(public / "ledger.json")) as git,
        Client(runbook_server()) as runbooks,
    ):
        gateway = RecordingGateway(
            {"telemetry": telemetry, "git": git, "runbooks": runbooks}, SnapshotStore(blobs)
        )
        design = MultiAgentInvestigator if mode == "multi" else Investigator
        result = await design(gateway, model, settings).investigate(alert)
    tracing.flush()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--model", default=os.environ.get("TRIAGE_MODEL", "openai/gpt-6-luna"))
    parser.add_argument("--mode", choices=["multi", "single"], default="multi")
    args = parser.parse_args()
    if not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY is not set. Add it to .env (git-ignored).")
    settings = settings_for(args.mode, args.model)
    result = asyncio.run(investigate(args.scenario, args.data_dir, settings, args.mode))
    print(result.model_dump_json(indent=2, exclude={"manifest"}))


if __name__ == "__main__":
    main()
