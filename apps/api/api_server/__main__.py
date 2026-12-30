"""python -m api_server: serve with the Postgres ledger and a real Temporal client."""

import argparse
import logging
import os
import sys

import uvicorn
from triage_control.postgres import PostgresIncidentRepository

from api_server.app import create_app
from api_server.gateway import TemporalClientGateway
from api_server.settings import SettingsError, load_settings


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
    )
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
