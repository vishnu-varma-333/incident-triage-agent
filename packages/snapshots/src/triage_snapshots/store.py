"""Content-addressed snapshots of tool calls."""

import json

from pydantic import JsonValue
from triage_domain import SnapshotRef

from triage_snapshots.blobs import BlobStore
from triage_snapshots.canonical import canonical_json, sha256_hex


class SnapshotIntegrityError(RuntimeError):
    """Stored bytes no longer match their address. Never use such evidence."""


class Snapshot:
    def __init__(self, tool_name: str, args: dict[str, JsonValue], payload: JsonValue) -> None:
        self.tool_name = tool_name
        self.args = args
        self.payload = payload


def args_hash(args: dict[str, JsonValue]) -> str:
    return sha256_hex(canonical_json(args))


def blob_key(snapshot_id: str) -> str:
    return f"snapshots/sha256/{snapshot_id[:2]}/{snapshot_id}.json"


class SnapshotStore:
    def __init__(self, blobs: BlobStore) -> None:
        self.blobs = blobs

    def write(self, tool_name: str, args: dict[str, JsonValue], payload: JsonValue) -> SnapshotRef:
        """Idempotent: a retried activity that gets the same response creates nothing new.

        No capture time is hashed in; when it happened belongs to the Postgres ledger."""
        body = canonical_json({"tool_name": tool_name, "args": args, "payload": payload})
        snapshot_id = sha256_hex(body)
        key = blob_key(snapshot_id)
        self.blobs.put_if_absent(key, body)
        return SnapshotRef(
            snapshot_id=snapshot_id,
            tool_name=tool_name,
            args_hash=args_hash(args),
            uri=self.blobs.uri(key),
        )

    def read_bytes(self, snapshot_id: str) -> bytes:
        body = self.blobs.get(blob_key(snapshot_id))
        if sha256_hex(body) != snapshot_id:
            raise SnapshotIntegrityError(snapshot_id)
        return body

    def read(self, snapshot_id: str) -> Snapshot:
        document = json.loads(self.read_bytes(snapshot_id))
        return Snapshot(document["tool_name"], document["args"], document["payload"])
