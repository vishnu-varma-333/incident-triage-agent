"""python -m api_server: serve with the Postgres ledger and a real Temporal client."""

import argparse
import logging
import os
import sys
from collections.abc import Mapping

import boto3
import uvicorn
from triage_control.postgres import PostgresIncidentRepository
from triage_snapshots import S3BlobStore, SnapshotStore

from api_server.app import create_app
from api_server.gateway import TemporalClientGateway
from api_server.settings import SettingsError, load_settings


def snapshot_store(env: Mapping[str, str]) -> SnapshotStore:
    """Read side of the worker's store, with the same variables and local defaults. Connects on
    first use, so the API starts without it. Empty values mean real S3 with the task role."""
    endpoint = env.get("TRIAGE_S3_ENDPOINT", "http://localhost:8333") or None
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=env.get("TRIAGE_S3_ACCESS_KEY", "triage_local") or None,
        aws_secret_access_key=env.get("TRIAGE_S3_SECRET_KEY", "triage_local_secret") or None,
        region_name="us-east-1" if endpoint else None,
    )
    return SnapshotStore(S3BlobStore(client, env.get("TRIAGE_S3_BUCKET", "triage-snapshots")))


def main() -> None:
    parser = argparse.ArgumentParser(prog="api_server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    try:
        settings = load_settings(os.environ)
    except SettingsError as error:
        sys.exit(f"api_server: {error}")
    app = create_app(
        settings,
        PostgresIncidentRepository(settings.pg_dsn),
        TemporalClientGateway(settings.temporal_address),
        snapshots=snapshot_store(os.environ),
    )
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
