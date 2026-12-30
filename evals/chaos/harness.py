"""Shared pieces of the chaos tests: a real API on a free port and signed alert delivery."""

# ruff: noqa: S101, S105

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import uvicorn
from api_server import security
from api_server.app import create_app
from api_server.gateway import TemporalClientGateway
from api_server.settings import Settings
from triage_control.postgres import PostgresIncidentRepository
from triage_domain import AlertEvent

from chaos.chaos_worker import PG_DSN, TEMPORAL

SECRET = "chaos-webhook-secret"
TOKEN = "chaos-approver-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@contextmanager
def serving_api(queue: str) -> Iterator[str]:
    """The real app under uvicorn, in its own thread and event loop. Yields the base URL."""
    app = create_app(
        Settings(webhook_secret=SECRET, approver_tokens={"oncall": TOKEN}),
        PostgresIncidentRepository(PG_DSN),
        TemporalClientGateway(TEMPORAL, task_queue=queue),
    )
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "API did not start"
            time.sleep(0.05)
        yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(15)
        listener.close()


def unique_alert(template: AlertEvent) -> AlertEvent:
    """A fingerprint and alert_id no other run has used."""
    token = uuid4().hex[:12]
    return template.model_copy(
        update={"alert_type": f"chaos_{token}", "alert_id": f"chaos-{token}"}
    )


def signed_request(alert: AlertEvent) -> tuple[bytes, dict[str, str]]:
    body = alert.model_dump_json().encode()
    now = str(int(time.time()))
    return body, {
        security.TIMESTAMP_HEADER: now,
        security.SIGNATURE_HEADER: security.sign(SECRET, now, body),
    }
