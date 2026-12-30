"""Run over stdio: TRIAGE_CH_DATABASE=scn_... python -m telemetry_server"""

import os
from urllib.parse import urlparse

import clickhouse_connect

from telemetry_server.server import build_server


def main() -> None:
    url = urlparse(os.environ.get("TRIAGE_CLICKHOUSE_URL", "http://localhost:8123"))
    client = clickhouse_connect.get_client(
        host=url.hostname or "localhost",
        port=url.port or 8123,
        username=os.environ.get("TRIAGE_CLICKHOUSE_RO_USER", "triage_ro"),
        password=os.environ.get("TRIAGE_CLICKHOUSE_RO_PASSWORD", "triage_ro_local"),
        autogenerate_session_id=False,
    )
    build_server(client, os.environ["TRIAGE_CH_DATABASE"]).run()


if __name__ == "__main__":
    main()
