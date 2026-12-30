"""OTLP -> Collector -> materialized view -> the schema the telemetry server reads."""

import json
import time
import urllib.request
from uuid import uuid4

import clickhouse_connect
import pytest

pytestmark = pytest.mark.integration

COLLECTOR = "http://localhost:4318"


def _post(path: str, body: dict[str, object]) -> None:
    request = urllib.request.Request(  # noqa: S310
        f"{COLLECTOR}{path}", json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    deadline = time.monotonic() + 20
    while True:  # the collector image has no shell for a healthcheck, so it may still be starting
        try:
            with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
                assert response.status == 200
                return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def _resource() -> dict[str, object]:
    values = {"service.name": "checkout-api", "vcs.ref.head.revision": "abc123"}
    return {"attributes": [{"key": k, "value": {"stringValue": v}} for k, v in values.items()]}


def _one_row(sql: str, trace_id: str) -> tuple[object, ...]:
    client = clickhouse_connect.get_client(
        host="localhost", port=8123, username="triage_ro", password="triage_ro_local",
        autogenerate_session_id=False,
    )  # fmt: skip
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        rows = client.query(sql, parameters={"id": trace_id}).result_rows
        if rows:
            return tuple(rows[0])
        time.sleep(0.5)
    raise AssertionError("row did not arrive within 20 s")


def test_span_arrives_in_the_telemetry_schema() -> None:
    trace_id, now = uuid4().hex, time.time_ns()
    span = {
        "traceId": trace_id, "spanId": "00f067aa0ba902b7", "name": "place_order",
        "startTimeUnixNano": str(now), "endTimeUnixNano": str(now + 5_000_000),
        "status": {"code": 2},
    }  # fmt: skip
    scope = {"scopeSpans": [{"spans": [span]}], "resource": _resource()}
    _post("/v1/traces", {"resourceSpans": [scope]})
    row = _one_row(
        "SELECT service_name, span_name, duration_ns, status_code, deploy_sha "
        "FROM scn_live.otel_traces WHERE trace_id = {id:String}",
        trace_id,
    )
    assert row == ("checkout-api", "place_order", 5_000_000, "ERROR", "abc123")


def test_log_arrives_in_the_telemetry_schema() -> None:
    trace_id = uuid4().hex
    record = {
        "traceId": trace_id, "timeUnixNano": str(time.time_ns()), "severityText": "error",
        "body": {"stringValue": "db query timed out"},
    }  # fmt: skip
    scope = {"scopeLogs": [{"logRecords": [record]}], "resource": _resource()}
    _post("/v1/logs", {"resourceLogs": [scope]})
    row = _one_row(
        "SELECT service_name, severity_text, body, deploy_sha "
        "FROM scn_live.otel_logs WHERE trace_id = {id:String}",
        trace_id,
    )
    assert row == ("checkout-api", "ERROR", "db query timed out", "abc123")
