"""Run against `make up && make migrate`."""

import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from uuid import UUID, uuid4

import boto3
import clickhouse_connect
import psycopg
import pytest
from botocore.exceptions import ClientError
from triage_snapshots import S3BlobStore, SnapshotStore

pytestmark = pytest.mark.integration

PG_DSN = os.environ.get("TRIAGE_PG_DSN", "postgresql://triage:triage_local@localhost:5433/triage")


@pytest.fixture(scope="module")
def blobs() -> S3BlobStore:
    client = boto3.client(
        "s3",
        endpoint_url=os.environ.get("TRIAGE_S3_ENDPOINT", "http://localhost:8333"),
        aws_access_key_id=os.environ.get("TRIAGE_S3_ACCESS_KEY", "triage_local"),
        aws_secret_access_key=os.environ.get("TRIAGE_S3_SECRET_KEY", "triage_local_secret"),
        region_name="us-east-1",
    )
    bucket = os.environ.get("TRIAGE_S3_BUCKET", "triage-snapshots")
    try:
        client.create_bucket(Bucket=bucket)
    except ClientError as error:
        if error.response["Error"]["Code"] not in {
            "BucketAlreadyExists",
            "BucketAlreadyOwnedByYou",
        }:
            raise
    return S3BlobStore(client, bucket)


def test_s3_enforces_write_once(blobs: S3BlobStore) -> None:
    key = f"test/{uuid4()}"
    assert blobs.put_if_absent(key, b"one") is True
    assert blobs.put_if_absent(key, b"two") is False
    assert blobs.get(key) == b"one"


def test_concurrent_writers_produce_exactly_one_object(blobs: S3BlobStore) -> None:
    key = f"test/{uuid4()}"
    with ThreadPoolExecutor(max_workers=16) as pool:
        wins = list(pool.map(lambda i: blobs.put_if_absent(key, str(i).encode()), range(32)))
    assert sum(wins) == 1


def test_snapshot_round_trip_on_s3(blobs: S3BlobStore) -> None:
    store = SnapshotStore(blobs)
    ref = store.write("logs.search", {"run": str(uuid4())}, {"lines": ["timeout"]})
    assert store.read(ref.snapshot_id).payload == {"lines": ["timeout"]}


@pytest.fixture
def db() -> Iterator[psycopg.Connection]:
    """Everything a test writes is rolled back."""
    with psycopg.connect(PG_DSN) as connection:
        yield connection
        connection.rollback()


def insert_incident(db: psycopg.Connection, fp: str, status: str = "COALESCING") -> UUID:
    incident_id = uuid4()
    db.execute(
        "INSERT INTO incidents (incident_id, fingerprint, service_name, status,"
        " temporal_workflow_id) VALUES (%s, %s, 'checkout-api', %s, %s)",
        (incident_id, fp, status, f"incident-{incident_id}"),
    )
    return incident_id


def test_one_active_incident_per_fingerprint(db: psycopg.Connection) -> None:
    fp = uuid4().hex
    insert_incident(db, fp, "APPROVED")  # closed incidents do not block a recurrence
    insert_incident(db, fp)
    with pytest.raises(psycopg.errors.UniqueViolation):
        insert_incident(db, fp, "INVESTIGATING")


def test_database_rejects_unknown_status(db: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        insert_incident(db, uuid4().hex, "DONE")


@pytest.mark.parametrize(
    ("approver", "decision"),
    [(None, {"allowed": True}), ("sre", None), ("sre", {"allowed": False}), ("sre", {})],
)
def test_database_fails_closed_on_approval(
    db: psycopg.Connection, approver: str | None, decision: dict[str, bool] | None
) -> None:
    incident_id = insert_incident(db, uuid4().hex)
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "INSERT INTO remediation_proposals (proposal_id, incident_id, action_type,"
            " target_service, environment, rollback_plan, diff_payload, opa_decision,"
            " approval_status, approver_id, expires_at) VALUES (%s, %s, 'revert_commit',"
            " 'checkout-api', 'prod', 're-apply', '{}', %s, 'APPROVED', %s, now())",
            (uuid4(), incident_id, None if decision is None else json.dumps(decision), approver),
        )


@pytest.mark.parametrize(
    "statement",
    ["UPDATE audit_log SET event_type = 'x'", "DELETE FROM audit_log", "TRUNCATE audit_log"],
)
def test_audit_log_is_append_only(db: psycopg.Connection, statement: str) -> None:
    incident_id = insert_incident(db, uuid4().hex)
    db.execute(
        "INSERT INTO audit_log (incident_id, event_type, detail) VALUES (%s, 'created', '{}')",
        (incident_id,),
    )
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute(statement)


def test_clickhouse_keeps_nanoseconds() -> None:
    client = clickhouse_connect.get_client(
        host="localhost", port=8123, username="triage", password="triage_local", database="triage"
    )
    trace_id = uuid4().hex
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S") + ".123456789"
    client.command(
        "INSERT INTO otel_logs (timestamp, service_name, severity_text, trace_id, body)"
        " VALUES ({t:String}, 'checkout-api', 'ERROR', {id:String}, 'timeout')",
        parameters={"t": stamp, "id": trace_id},
    )
    result = client.query(
        "SELECT toString(timestamp) FROM otel_logs WHERE trace_id = {id:String}",
        parameters={"id": trace_id},
    )
    assert result.result_rows == [(stamp,)]
